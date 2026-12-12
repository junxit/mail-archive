"""The writable adapter on a real server's wire (#9): what it sends, and what it reads back.

The contract suite (``tests/contract/test_writes.py``) checks what the writes do, against the
fake server and against Dovecot in CI. These tests read the bytes themselves, through the
scripted server (``tests/scripted_imap.py``), so they show what goes on the wire: the commands,
their UID sets, the exact bytes of an ``APPEND``'s literal, and that no path sends a plain
``EXPUNGE`` (D9, invariant 2).
"""

import socket
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from imapclient.response_parser import parse_response

from mail_archive.core.db import CACHE, connect
from mail_archive.core.imap import NO_UIDPLUS, ImapCommandError
from mail_archive.core.imap_adapter import (
    GuardedIMAPClient,
    PasswordLogin,
    ReadOnlyImapSession,
    WritableImapSession,
    _labels,
    connect_writable,
)
from mail_archive.core.imap_guard import ReadOnlyViolation
from mail_archive.core.writes import MoveFolder, ServerCopy, move_messages, undo
from tests.messages import PLAIN
from tests.scripted_imap import AFTER_LOGIN, PASSWORD, ScriptedServer

HOST = "imap.example.test"

#: A read-write SELECT's reply, which the scripted server's own script doesn't cover.
_SELECTED = (
    b"* 2 EXISTS\r\n"
    b"* OK [UIDVALIDITY 7] UIDs valid\r\n"
    b"* OK [UIDNEXT 9] Predicted next UID\r\n"
    b"* OK [HIGHESTMODSEQ 40] Highest\r\n"
    b"%s OK [READ-WRITE] Select completed\r\n"
)


def _reply(data: bytes) -> Callable[[str, bytes], bytes]:
    """A scripted reply: some untagged data, then a plain OK."""

    def answer(tag: str, command: bytes) -> bytes:
        return data + b"%s OK done\r\n" % tag.encode()

    return answer


def _tagged(text: bytes) -> Callable[[str, bytes], bytes]:
    """A scripted reply that is only a tagged OK carrying a response code."""

    def answer(tag: str, command: bytes) -> bytes:
        return b"%s OK %s\r\n" % (tag.encode(), text)

    return answer


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> ScriptedServer:
    """A scripted server that answers the writes, which every connection in the test reaches."""
    scripted = ScriptedServer()
    scripted.replies["SELECT"] = lambda tag, command: _SELECTED % tag.encode()
    scripted.replies["UID STORE"] = _reply(b"* 1 FETCH (UID 3 MODSEQ (41))\r\n")
    scripted.replies["UID MOVE"] = _tagged(b"[COPYUID 9 3 17] Move completed")
    scripted.replies["UID COPY"] = _tagged(b"[COPYUID 9 3,5 17:18] Copy completed")
    scripted.replies["UID EXPUNGE"] = _reply(b"* 1 EXPUNGE\r\n")
    scripted.replies["APPEND"] = _tagged(b"[APPENDUID 9 23] Append completed")
    monkeypatch.setattr(socket, "create_connection", scripted.accept)
    return scripted


def _client(*, writable: bool = True) -> GuardedIMAPClient:
    """Open a guarded client in plain text, as only tests do, and log in."""
    client = GuardedIMAPClient(HOST, 143, ssl=False, writable=writable)
    client.login("ines", PASSWORD)
    return client


def _login() -> PasswordLogin:
    """A login for a factory call that never reaches a socket."""
    return PasswordLogin("ines", PASSWORD)


@pytest.fixture
def writer(server: ScriptedServer) -> Iterator[WritableImapSession]:
    """A writable session on the scripted server."""
    with WritableImapSession(_client()) as opened:
        yield opened


def test_a_writable_session_needs_a_writable_connection(server: ScriptedServer) -> None:
    """Built on a read-only client, it refuses rather than carry on unable to write."""
    with pytest.raises(TypeError, match="write allowlist"):
        WritableImapSession(_client(writable=False))
    with pytest.raises(TypeError, match="guarded connection"):
        WritableImapSession(object())  # type: ignore[arg-type]


def test_connect_writable_keeps_connects_tls_rules(server: ScriptedServer) -> None:
    """It shares connect()'s checks, so there is no plain-text or unverified writable session.

    ``tests/core/test_imap_tls.py`` covers those checks themselves; this shows the writable
    factory goes through them, by the one it can reach without a socket.
    """
    with pytest.raises(ValueError, match="'implicit' or 'starttls'"):
        connect_writable(HOST, 143, login=_login(), tls="plain")  # type: ignore[arg-type]
    assert not server.received


def test_select_opens_read_write_and_store_sends_a_uid_set(
    server: ScriptedServer, writer: WritableImapSession
) -> None:
    """A read-write SELECT, then one UID STORE with +FLAGS.SILENT and the UIDs as a set."""
    info = writer.select("INBOX")
    assert info.read_only is False
    result = writer.store_flags([3, 5, 4], ["\\Seen"], add=True)
    assert result.modseqs == {3: 41}
    assert server.commands == ["LOGIN", "ENABLE", "SELECT", "UID STORE"]
    assert b"UID STORE 3:5 +FLAGS.SILENT (\\Seen)\r\n" in bytes(server.received)


def test_a_store_its_reply_names_nothing_for_is_checked_by_a_uid_fetch_on_the_wire(
    server: ScriptedServer, writer: WritableImapSession
) -> None:
    """A server may send no untagged FETCH for a .SILENT store, even under CONDSTORE (RFC 7162
    section 3.1.3). What a flag change then reads is a UID FETCH of FLAGS and MODSEQ, which the
    write allowlist passes on the folder open read-write, and whose reply the session reads,
    with the MODSEQ it compares (#203)."""
    server.replies["UID STORE"] = _reply(b"")
    server.replies["UID FETCH"] = _reply(b"* 1 FETCH (UID 3 FLAGS (\\Seen) MODSEQ (41))\r\n")
    assert writer.select("INBOX").highest_modseq == 40
    assert writer.store_flags([3], ["\\Seen"], add=True).modseqs == {}
    (row,) = writer.fetch_flags([3])
    assert (row.uid, row.flags, row.modseq) == (3, {"\\Seen"}, 41)
    assert server.commands == ["LOGIN", "ENABLE", "SELECT", "UID STORE", "UID FETCH"]
    assert b"UID FETCH 3 (FLAGS MODSEQ)\r\n" in bytes(server.received)


def test_taking_flags_away_sends_the_minus_form(
    server: ScriptedServer, writer: WritableImapSession
) -> None:
    """Taking a flag away sends -FLAGS.SILENT, never a replacement of the whole list."""
    writer.select("INBOX")
    writer.store_flags([3], ["\\Flagged"], add=False)
    assert b"UID STORE 3 -FLAGS.SILENT (\\Flagged)\r\n" in bytes(server.received)


def test_gmail_labels_need_the_extension(
    server: ScriptedServer, writer: WritableImapSession
) -> None:
    """Without X-GM-EXT-1 a label store raises, and sends nothing."""
    writer.select("INBOX")
    sent = bytes(server.received)
    with pytest.raises(ImapCommandError, match="X-GM-EXT-1"):
        writer.store_labels([3], ["Receipts"], add=True)
    assert bytes(server.received) == sent


def test_gmail_labels_go_out_where_the_server_has_them(server: ScriptedServer) -> None:
    """On Gmail a label store sends ±X-GM-LABELS.SILENT, for a move between label views (D2)."""
    server.after_login = AFTER_LOGIN + " X-GM-EXT-1"
    with WritableImapSession(_client()) as writer:
        writer.select("INBOX")
        writer.store_labels([3], ["Receipts"], add=True)
        writer.store_labels([3], ["\\Inbox"], add=False)
    sent = bytes(server.received)
    assert b"UID STORE 3 +X-GM-LABELS.SILENT (Receipts)\r\n" in sent
    assert b"UID STORE 3 -X-GM-LABELS.SILENT (\\Inbox)\r\n" in sent


def test_a_gmail_label_move_its_stores_name_nothing_for_is_checked_by_a_uid_fetch_on_the_wire(
    server: ScriptedServer, tmp_path: Path
) -> None:
    """Gmail sends no untagged FETCH for a .SILENT store of labels (#311). A label move then
    sends a UID FETCH of FLAGS, MODSEQ and X-GM-LABELS for the message no store named, on All
    Mail open read-write, and reads Gmail's labels back as its stores spelled them, with a
    MODSEQ above the SELECT's: the move from INBOX to Receipts stands on that reply, and so does
    its undo, by a fetch of its own."""
    server.after_login = AFTER_LOGIN + " X-GM-EXT-1"
    server.replies["UID STORE"] = _reply(b"")
    shown = iter([(41, b"(Receipts)"), (42, b"(\\Inbox)")])

    def fetched(tag: str, command: bytes) -> bytes:
        modseq, labels = next(shown)
        line = b"* 1 FETCH (UID 3 FLAGS () MODSEQ (%d) X-GM-LABELS %s)\r\n" % (modseq, labels)
        return line + b"%s OK done\r\n" % tag.encode()

    server.replies["UID FETCH"] = fetched
    copy = ServerCopy(
        row=1,
        account="work",
        folder="[Gmail]/All Mail",
        delimiter="/",
        special_use="\\All",
        uidvalidity=7,
        uid=3,
        flags=frozenset(),
        labels=frozenset({"\\Inbox"}),
        message_id=None,
        identity=None,
        gm_msgid=None,
        size=None,
        internal_date=None,
        subject=None,
        from_name=None,
        from_address=None,
    )
    receipts, inbox = MoveFolder("Receipts", label="Receipts"), MoveFolder("INBOX", label="\\Inbox")
    with (
        closing(connect(tmp_path / "cache.db", CACHE)) as cache,
        WritableImapSession(_client()) as writer,
    ):
        done = move_messages(writer, cache, [copy], receipts, source=inbox)
        assert (done.uids, done.undo.words) == ((3,), "Moved it to Receipts")
        assert undo(writer, cache, done.undo) == "Moved it back to INBOX."
    writes = ["SELECT", "UID STORE", "UID STORE", "UID FETCH"]
    assert server.commands == ["LOGIN", "ENABLE", *writes, *writes, "LOGOUT"]
    assert bytes(server.received).count(b"UID FETCH 3 (FLAGS MODSEQ X-GM-LABELS)\r\n") == 2


@pytest.mark.parametrize(
    ("label", "wire"),
    [
        ("Receipts", b"Receipts"),
        ("\\Important", b"\\Important"),
        ("Follow up", b'"Follow up"'),
        ('Suivi "café"', b'"Suivi \\"caf&AOk-\\""'),
        ("Été", b"&AMk-t&AOk-"),
        ("Café & co", b'"Caf&AOk- &- co"'),
        ("back\\slash", b'"back\\\\slash"'),
        ("\\Follow up", b'"\\\\Follow up"'),
        ("50%", b'"50%"'),
        ("{5}", b'"{5}"'),
        ("x[y", b'"x[y"'),
        ("\\x[y", b'"\\\\x[y"'),
        ("NIL", b'"NIL"'),
        ("Work/Projects", b"Work/Projects"),
        ("RTL" + chr(0x202E), b"RTL&IC4-"),
    ],
    ids=[
        "an atom",
        "a system label",
        "a space",
        "a quote and an accent",
        "accents alone",
        "an ampersand",
        "a backslash",
        "a leading backslash that isn't a system label's",
        "a wildcard",
        "what looks like a literal",
        "a bracket",
        "a bracket after a backslash",
        "NIL",
        "a nested label",
        "a bidirectional control",
    ],
)
def test_a_gmail_label_goes_out_as_gmail_spells_it(
    server: ScriptedServer, label: str, wire: bytes
) -> None:
    """Gmail sends X-GM-LABELS as IMAP astrings, "encoded in UTF-7 as appropriate", and a label
    store sends each label the same way (#232): its name in modified UTF-7, as it is when that is
    an atom, else quoted, with \\ and " escaped; NIL and a [ quoted too, which a parser may read
    as nil or as opening a section; a system label as the atom it is. Read back as X-GM-LABELS
    is read, the label is the one the store was given, so the header cache, which keeps labels
    decoded, agrees with the next sync. The line is printable ASCII, so it needs no literal and
    the guard passes it."""
    server.after_login = AFTER_LOGIN + " X-GM-EXT-1"
    with WritableImapSession(_client()) as writer:
        writer.select("INBOX")
        writer.store_labels([3], [label], add=True)
    assert b"UID STORE 3 +X-GM-LABELS.SILENT (%s)\r\n" % wire in bytes(server.received)
    (sent,) = parse_response([b"(%s)" % wire])
    assert _labels(sent) == {label}


def test_a_label_goes_as_list_spelled_its_folder(server: ScriptedServer) -> None:
    """A name that isn't valid modified UTF-7 reads as it is written, so encoding it afresh
    spells another name. Once the session's LIST has named the label's folder, the label goes
    as LIST spelled it, as a folder's name does; before, it is encoded (#232)."""
    server.after_login = AFTER_LOGIN + " X-GM-EXT-1"
    server.replies["LIST"] = _reply(b'* LIST () "/" INBOX\r\n* LIST () "/" "Odd &!!-"\r\n')
    with WritableImapSession(_client()) as writer:
        writer.select("INBOX")
        writer.store_labels([3], ["Odd &!!-"], add=True)
        assert [folder.name for folder in writer.list_folders()] == ["INBOX", "Odd &!!-"]
        writer.store_labels([3], ["Odd &!!-"], add=False)
    sent = bytes(server.received)
    assert b'UID STORE 3 +X-GM-LABELS.SILENT ("Odd &-!!-")\r\n' in sent
    assert b'UID STORE 3 -X-GM-LABELS.SILENT ("Odd &!!-")\r\n' in sent


@pytest.mark.parametrize(
    "label",
    [
        "",
        "Follow" + chr(10) + "up",
        "Follow" + chr(13) + "up",
        "Follow" + chr(9) + "up",
        "Follow" + chr(0) + "up",
        "Follow" + chr(0x7F) + "up",
        "Follow" + chr(0x85) + "up",
        "Follow" + chr(0x2028) + "up",
        "Follow" + chr(0x2029) + "up",
        "Follow" + chr(0xD800) + "up",
    ],
    ids=["empty", "LF", "CR", "tab", "NUL", "DEL", "NEL", "U+2028", "U+2029", "a lone surrogate"],
)
def test_a_label_that_cant_be_sent_at_all_raises_and_sends_nothing(
    server: ScriptedServer, label: str
) -> None:
    """A label may hold a space, a quote or a character outside ASCII, but not what can't be
    sent at all: no name, a control character, a line break or an unpaired surrogate. Such a
    label raises before its store goes out, and so do the labels it was sent with (#232)."""
    server.after_login = AFTER_LOGIN + " X-GM-EXT-1"
    with WritableImapSession(_client()) as writer:
        writer.select("INBOX")
        sent = bytes(server.received)
        with pytest.raises(ValueError, match="not a label a session can send"):
            writer.store_labels([3], ["Receipts", label], add=True)
        assert bytes(server.received) == sent


def test_a_move_sends_uid_move_and_reads_the_copyuid(
    server: ScriptedServer, writer: WritableImapSession
) -> None:
    """With MOVE it sends one UID MOVE, and reads where the messages went."""
    writer.select("INBOX")
    result = writer.move([3], "Trash")
    assert result.how == "move"
    assert result.copied is not None
    assert result.copied.uidvalidity == 9
    assert result.copied.uids == {3: 17}
    assert server.commands == ["LOGIN", "ENABLE", "SELECT", "UID MOVE"]
    assert b'UID MOVE 3 "Trash"\r\n' in bytes(server.received)


def test_a_move_without_move_copies_flags_and_uid_expunges(server: ScriptedServer) -> None:
    """Without MOVE: UID COPY, UID STORE \\Deleted, then UID EXPUNGE of those UIDs alone."""
    server.after_login = AFTER_LOGIN.replace(" MOVE", "")
    with WritableImapSession(_client()) as writer:
        writer.select("INBOX")
        result = writer.move([3, 5], "Trash")
        assert result.how == "copy"
        assert result.copied is not None
        assert result.copied.uids == {3: 17, 5: 18}
        assert server.commands == [
            "LOGIN",
            "ENABLE",
            "SELECT",
            "UID COPY",
            "UID STORE",
            "UID EXPUNGE",
        ]
        sent = bytes(server.received)
    assert b'UID COPY 3,5 "Trash"\r\n' in sent
    assert b"UID STORE 3,5 +FLAGS.SILENT (\\Deleted)\r\n" in sent
    assert b"UID EXPUNGE 3,5\r\n" in sent
    assert b" EXPUNGE\r\n" not in sent  # Never a plain EXPUNGE (D9, invariant 2).


def test_an_expunge_stores_deleted_then_uid_expunges_those_uids_alone(
    server: ScriptedServer,
) -> None:
    """``expunge`` (#14): ``UID STORE +FLAGS.SILENT (\\Deleted)``, then ``UID EXPUNGE`` of the
    same UIDs, never a plain ``EXPUNGE`` (D9, invariant 2)."""
    with WritableImapSession(_client()) as writer:
        writer.select("INBOX")
        writer.expunge([5, 3, 3])
        assert server.commands == ["LOGIN", "ENABLE", "SELECT", "UID STORE", "UID EXPUNGE"]
        sent = bytes(server.received)
    assert b"UID STORE 3,5 +FLAGS.SILENT (\\Deleted)\r\n" in sent
    assert b"UID EXPUNGE 3,5\r\n" in sent
    assert b" EXPUNGE\r\n" not in sent


def test_an_expunge_without_uidplus_sends_nothing(server: ScriptedServer) -> None:
    """Without UIDPLUS there is no ``UID EXPUNGE``, so nothing is flagged or expunged."""
    server.after_login = AFTER_LOGIN.replace(" UIDPLUS", "")
    with WritableImapSession(_client()) as writer:
        writer.select("INBOX")
        with pytest.raises(ImapCommandError, match="UIDPLUS"):
            writer.expunge([3])
        assert server.commands == ["LOGIN", "ENABLE", "SELECT"]


def test_a_move_without_uidplus_is_refused_with_a_reason(server: ScriptedServer) -> None:
    """Without MOVE and without UIDPLUS, moves are disabled rather than done unsafely."""
    server.after_login = AFTER_LOGIN.replace(" MOVE", "").replace(" UIDPLUS", "")
    with WritableImapSession(_client()) as writer:
        assert writer.why_no_move() == NO_UIDPLUS
        writer.select("INBOX")
        sent = bytes(server.received)
        with pytest.raises(ImapCommandError, match="neither MOVE nor UIDPLUS"):
            writer.move([3], "Trash")
        assert bytes(server.received) == sent


def test_the_fallback_expunges_only_what_the_copy_named(server: ScriptedServer) -> None:
    """A UID the server's COPYUID leaves out is never flagged \\Deleted or expunged: it has no
    copy where it was going, so removing it would lose mail (D9, invariant 1)."""
    server.after_login = AFTER_LOGIN.replace(" MOVE", "")
    server.replies["UID COPY"] = _tagged(b"[COPYUID 9 3 17] Copy completed")
    with WritableImapSession(_client()) as writer:
        writer.select("INBOX")
        result = writer.move([3, 5], "Trash")
        assert result.uids == (3,)  # UID 5 wasn't copied, so it stays.
        sent = bytes(server.received)
    assert b"UID STORE 3 +FLAGS.SILENT (\\Deleted)\r\n" in sent
    assert b"UID EXPUNGE 3\r\n" in sent
    assert b"3,5 +FLAGS" not in sent
    assert b"EXPUNGE 3,5" not in sent


def test_the_fallback_expunges_nothing_without_a_copyuid(server: ScriptedServer) -> None:
    """With no COPYUID at all, the move raises and the mail is left where it was."""
    server.after_login = AFTER_LOGIN.replace(" MOVE", "")
    server.replies["UID COPY"] = _tagged(b"Copy completed")
    with WritableImapSession(_client()) as writer:
        writer.select("INBOX")
        with pytest.raises(ImapCommandError, match="nothing was expunged"):
            writer.move([3], "Trash")
        sent = bytes(server.received)
    assert b"UID STORE" not in sent
    assert b"EXPUNGE" not in sent


def test_a_copyuid_in_an_untagged_ok_is_read(server: ScriptedServer) -> None:
    """RFC 6851 asks a server to send ``UID MOVE``'s ``COPYUID`` in an untagged ``OK``, before
    the tagged one, which is what Dovecot does; the tagged reply alone isn't enough."""
    server.replies["UID MOVE"] = lambda tag, command: (
        b"* OK [COPYUID 9 3 17] Moved UIDs.\r\n%s OK Move completed\r\n" % tag.encode()
    )
    with WritableImapSession(_client()) as writer:
        writer.select("INBOX")
        result = writer.move([3], "Trash")
    assert result.copied is not None
    assert (result.copied.uidvalidity, result.copied.uids) == (9, {3: 17})


def test_an_appenduid_in_an_untagged_ok_is_read(server: ScriptedServer) -> None:
    """The same for ``APPEND``, whose ``APPENDUID`` RFC 4315 puts in the tagged ``OK``: a
    server that sends it untagged instead is read too."""
    server.replies["APPEND"] = lambda tag, command: (
        b"* OK [APPENDUID 9 23] Appended.\r\n%s OK Append completed\r\n" % tag.encode()
    )
    with WritableImapSession(_client()) as writer:
        result = writer.append("Sent", PLAIN)
    assert (result.uidvalidity, result.uid) == (9, 23)


def test_an_earlier_commands_code_isnt_taken_for_this_ones(server: ScriptedServer) -> None:
    """A response code imaplib filed for an earlier command is cleared before the next, so a
    move the server named no COPYUID for doesn't inherit the one before it."""
    server.replies["UID MOVE"] = lambda tag, command: (
        b"* OK [COPYUID 9 3 17] Moved UIDs.\r\n%s OK Move completed\r\n" % tag.encode()
    )
    with WritableImapSession(_client()) as writer:
        writer.select("INBOX")
        assert writer.move([3], "Trash").copied is not None
        server.replies["UID MOVE"] = _tagged(b"Move completed")
        assert writer.move([5], "Trash").copied is None


def test_a_move_without_a_copyuid_cant_be_undone(server: ScriptedServer) -> None:
    """A UID MOVE whose reply holds no COPYUID reports none: undo has nothing to go on."""
    server.replies["UID MOVE"] = _tagged(b"Move completed")
    with WritableImapSession(_client()) as writer:
        writer.select("INBOX")
        assert writer.move([3], "Trash").copied is None


def test_a_copyuid_whose_sets_dont_line_up_is_left_out(server: ScriptedServer) -> None:
    """A COPYUID naming a different number of UIDs each side is unreadable, so it is dropped."""
    server.replies["UID MOVE"] = _tagged(b"[COPYUID 9 3,5 17] Move completed")
    with WritableImapSession(_client()) as writer:
        writer.select("INBOX")
        assert writer.move([3, 5], "Trash").copied is None


def test_append_sends_the_exact_bytes_in_a_literal(
    server: ScriptedServer, writer: WritableImapSession
) -> None:
    """APPEND names the folder, the flags and the date, and its literal holds the bytes as they
    were given: imaplib's own append() would rewrite a bare CR or LF."""
    result = writer.append(
        "Sent", PLAIN, flags=["\\Seen"], internal_date=datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
    )
    assert (result.uidvalidity, result.uid) == (9, 23)
    sent = bytes(server.received)
    assert b'APPEND "Sent" (\\Seen) "02-Jan-2026 03:04:00 +0000" {%d}\r\n' % len(PLAIN) in sent
    assert PLAIN in sent


def test_append_without_uidplus_reports_no_uid(server: ScriptedServer) -> None:
    """Without UIDPLUS there is no APPENDUID, and the append still happened."""
    server.replies["APPEND"] = _tagged(b"Append completed")
    with WritableImapSession(_client()) as writer:
        result = writer.append("Sent", PLAIN)
    assert (result.uidvalidity, result.uid) == (None, None)


def test_a_write_the_server_refuses_leaves_the_session_usable(
    server: ScriptedServer, writer: WritableImapSession
) -> None:
    """A tagged NO is a command error, not a lost connection: the session goes on."""
    server.replies["UID STORE"] = lambda tag, command: b"%s NO no\r\n" % tag.encode()
    writer.select("INBOX")
    with pytest.raises(ImapCommandError):
        writer.store_flags([3], ["\\Seen"], add=True)
    assert writer.select("INBOX").uidvalidity == 7


def test_a_read_only_select_leaves_nothing_open_for_writing(server: ScriptedServer) -> None:
    """A server that answers [READ-ONLY] gets no write: the folder isn't taken as writable."""
    server.replies["SELECT"] = lambda tag, command: (
        b"* 2 EXISTS\r\n"
        b"* OK [UIDVALIDITY 7] UIDs valid\r\n"
        b"%s OK [READ-ONLY] Select completed\r\n" % tag.encode()
    )
    with WritableImapSession(_client()) as writer:
        with pytest.raises(ImapCommandError, match="read-only"):
            writer.select("INBOX")
        sent = bytes(server.received)
        with pytest.raises(ImapCommandError, match="open for writing"):
            writer.store_flags([3], ["\\Seen"], add=True)
        assert bytes(server.received) == sent


def test_examine_after_select_takes_writing_away(
    server: ScriptedServer, writer: WritableImapSession
) -> None:
    """A read-only EXAMINE replaces the folder open for writing, so no write follows it."""
    writer.select("INBOX")
    writer.examine("INBOX")
    sent = bytes(server.received)
    with pytest.raises(ImapCommandError, match="open for writing"):
        writer.store_flags([3], ["\\Seen"], add=True)
    assert bytes(server.received) == sent


@pytest.mark.parametrize(
    ("call", "said"),
    [
        (lambda client: client.expunge(), "UID EXPUNGE"),
        (lambda client: client.close_folder(), "expunges a folder it closes"),
        (lambda client: client.delete_folder("INBOX"), "changes the server"),
    ],
    ids=["expunge", "close_folder", "delete_folder"],
)
def test_the_client_still_refuses_imapclients_own_writes(
    server: ScriptedServer, call: Callable[[GuardedIMAPClient], object], said: str
) -> None:
    """The write allowlist adds the session's writes and nothing else: IMAPClient's expunge(),
    close_folder() and folder commands still can't reach the server (D9, invariant 2)."""
    writer = WritableImapSession(_client())
    writer.select("INBOX")  # EXPUNGE and CLOSE need a folder open, so imaplib would send them.
    sent = bytes(server.received)
    with pytest.raises(ReadOnlyViolation, match=said):
        call(writer._client)
    assert bytes(server.received) == sent
    assert b" EXPUNGE\r\n" not in sent


def test_a_read_only_session_has_no_write_methods(server: ScriptedServer) -> None:
    """Sync and archive, which take an ImapSession, find no write to call on one."""
    from mail_archive.core.imap import WritableSession

    with ReadOnlyImapSession(_client(writable=False)) as session:
        assert not isinstance(session, WritableSession)
        for name in ("select", "store_flags", "store_labels", "move", "append", "why_no_move"):
            assert not hasattr(session, name), name
