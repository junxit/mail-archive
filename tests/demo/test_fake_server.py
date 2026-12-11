"""The fake IMAP server's own features: plain-data loading, scripted scenarios, call counts and
failure injection.

What it shares with real servers is checked by the contract suite, in ``tests/contract/``.
Each test here sets up one scenario from #2 and checks what a session observes.
"""

from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Literal

import pytest

from mail_archive.core.imap import (
    ImapCommandError,
    ImapConnectionError,
    ImapSession,
    WritableSession,
)
from mail_archive.core.models import FolderStatus
from mail_archive.demo.fake_server import (
    COMMANDS,
    METHODS,
    FakeImapServer,
    FakeMessage,
)
from tests.messages import INVOICE, NEWSLETTER, PLAIN, crlf, note

WHEN = datetime(2026, 9, 24, 9, 30, tzinfo=UTC)

#: One call of each session method, on a session with INBOX open.
CALLS: dict[str, Callable[[ImapSession], object]] = {
    "capabilities": lambda session: session.capabilities(),
    "list_folders": lambda session: session.list_folders(),
    "status": lambda session: session.status("INBOX"),
    "examine": lambda session: session.examine("INBOX"),
    "search_all_uids": lambda session: session.search_all_uids(),
    "search_uids": lambda session: session.search_uids([1]),
    "fetch_headers": lambda session: session.fetch_headers([1]),
    "fetch_identities": lambda session: session.fetch_identities([1]),
    "fetch_flags": lambda session: session.fetch_flags([1]),
    "fetch_changed_since": lambda session: session.fetch_changed_since(0),
    "fetch_messages": lambda session: session.fetch_messages([1]),
    "idle": lambda session: session.idle(0),
    "abort": lambda session: session.abort(),
    "logout": lambda session: session.logout(),
}

#: One call of each writable session method (#9). ``tests/demo/test_fake_writes.py`` drives
#: them; here they only show that the scripting vocabulary covers every one.
WRITE_CALLS: dict[str, Callable[[WritableSession], object]] = {
    "select": lambda session: session.select("INBOX"),
    "store_flags": lambda session: session.store_flags([1], ["\\Seen"], add=True),
    "store_labels": lambda session: session.store_labels([1], ["Receipts"], add=True),
    "move": lambda session: session.move([1], "Trash"),
    "expunge": lambda session: session.expunge([1]),
    "append": lambda session: session.append("INBOX", note(9), internal_date=WHEN),
}


def with_notes(count: int, *, without: Iterable[str] = ()) -> FakeImapServer:
    """Build a plain server whose INBOX holds numbered notes, with UIDs 1 to ``count``.

    Args:
        count: How many notes.
        without: Capabilities the server leaves out.

    Returns:
        The server.
    """
    server = FakeImapServer(without=without)
    for number in range(1, count + 1):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    return server


def uids_in(session: ImapSession, folder: str) -> list[int]:
    """Open a folder and list its UIDs.

    Args:
        session: The session.
        folder: The folder.

    Returns:
        Its UIDs.
    """
    session.examine(folder)
    return session.search_all_uids()


# --- Loading plain data ----------------------------------------------------------------


def test_load_takes_messages_as_plain_data() -> None:
    """Raw bytes, folder, flags and INTERNALDATE go in; a session sees exactly those."""
    server = FakeImapServer()
    server.add_folder("Archive/2025", special_use="\\Archive")
    server.load(
        [
            FakeMessage(PLAIN, "INBOX", frozenset({"\\Seen"}), WHEN),
            FakeMessage(INVOICE, "Archive/2025", internal_date=WHEN - timedelta(days=400)),
        ]
    )
    with server.connect() as session:
        folders = {folder.name: folder for folder in session.list_folders()}
        assert folders["Archive"].has_attribute("\\HasChildren")
        assert folders["Archive/2025"].special_use == "\\Archive"
        session.examine("INBOX")
        (row,) = session.fetch_headers([1])
        assert (row.flags, row.internal_date) == ({"\\Seen"}, WHEN)
        session.examine("Archive/2025")
        (message,) = session.fetch_messages(session.search_all_uids())
        assert message.data == INVOICE


def test_add_message_checks_what_it_is_given() -> None:
    """Unknown folders, naive dates, text instead of bytes, and Gmail values are refused."""
    server = FakeImapServer()
    with pytest.raises(KeyError):
        server.add_message("Nowhere", PLAIN)
    with pytest.raises(ValueError, match="time zone"):
        server.add_message("INBOX", PLAIN, internal_date=datetime(2026, 9, 24, 9, 30))
    with pytest.raises(TypeError):
        server.add_message("INBOX", PLAIN.decode())
    with pytest.raises(ValueError, match="gmail=True"):
        server.add_message("INBOX", PLAIN, labels={"Receipts"})
    with pytest.raises(ValueError, match="gmail=True"):
        server.add_message("INBOX", PLAIN, gm_msgid=7)


def test_load_accepts_iterators() -> None:
    """Messages and labels can come from generators, as the mail generator yields them."""
    server = FakeImapServer()
    server.load(FakeMessage(note(n), "INBOX", internal_date=WHEN) for n in range(3))
    server.add_message("INBOX", PLAIN, labels=iter(()), internal_date=WHEN)
    with server.connect() as session:
        assert session.status("INBOX").messages == 4


def test_a_bad_label_creates_no_folders() -> None:
    """Every label is checked before any label's folder is created."""
    server = FakeImapServer(gmail=True)
    with pytest.raises(ValueError, match="Gmail"):
        server.add_message("INBOX", PLAIN, labels={"Good", "[Gmail]/Bad"}, internal_date=WHEN)
    with server.connect() as session:
        assert "Good" not in {folder.name for folder in session.list_folders()}


def test_folders_under_inbox_keep_one_inbox() -> None:
    """``inbox/Projects`` goes under INBOX, without making a second, lowercase INBOX."""
    server = FakeImapServer()
    server.add_folder("inbox/Projects")
    with server.connect() as session:
        folders = {folder.name: folder for folder in session.list_folders()}
    assert set(folders) == {"INBOX", "inbox/Projects"}


def test_internal_date_keeps_whole_seconds_and_defaults_to_now() -> None:
    """INTERNALDATE drops fractions of a second, as IMAP does; None means the time of delivery."""
    server = FakeImapServer()
    server.add_message("INBOX", PLAIN, internal_date=WHEN.replace(microsecond=999_999))
    before = datetime.now(UTC).replace(microsecond=0)
    server.add_message("INBOX", PLAIN)
    with server.connect() as session:
        session.examine("INBOX")
        exact, now = session.fetch_headers([1, 2])
    assert exact.internal_date == WHEN
    assert before <= now.internal_date <= datetime.now(UTC)


def test_folder_names_are_checked() -> None:
    """Empty levels, LIST wildcards, repeats and unknown attributes are refused."""
    server = FakeImapServer()
    for bad in ("", "a//b", "/a", "a/", "a*", "a%"):
        with pytest.raises(ValueError):
            server.add_folder(bad)
    server.add_folder("Sent", special_use="\\Sent")
    for name in ("Sent", "inbox"):
        with pytest.raises(ValueError, match="exists"):
            server.add_folder(name)
    with pytest.raises(ValueError, match="SPECIAL-USE"):
        server.add_folder("Other", special_use="\\Bogus")


def test_a_server_can_use_another_delimiter() -> None:
    """With ``.`` as the delimiter, ``Work.Clients`` is a child of ``Work``."""
    server = FakeImapServer(delimiter=".")
    server.add_folder("Work.Clients")
    with server.connect() as session:
        folders = {folder.name: folder for folder in session.list_folders()}
    assert folders["Work.Clients"].delimiter == "."
    assert folders["Work"].has_attribute("\\HasChildren")
    with pytest.raises(ValueError):
        FakeImapServer(delimiter="::")


def test_the_server_parses_headers_as_servers_do() -> None:
    """Groups, missing headers, default charsets, attached messages and inline images."""
    server = FakeImapServer()
    odd = crlf(
        """\
From: Ines Moreau <ines@example.com>
To: undisclosed-recipients:;
Subject:
Date: not a date
MIME-Version: 1.0
Content-Type: multipart/mixed; boundary="b"

--b
Content-Type: image/png; name="logo.png"
Content-Disposition: inline; filename="logo.png"

iVBORw0KGgo=
--b
Content-Type: message/rfc822

Subject: The forwarded one

Hello.
--b
Content-Type: application/octet-stream
Content-Disposition: attachment; filename*=utf-8''r%C3%A9sum%C3%A9.txt

x
--b--
"""
    )
    bare = b"Subject: Bare\r\n\r\nNo MIME headers at all.\r\n"
    server.add_message("INBOX", odd, internal_date=WHEN)
    server.add_message("INBOX", bare, internal_date=WHEN)
    with server.connect() as session:
        session.examine("INBOX")
        odd_row, bare_row = session.fetch_headers([1, 2])
    assert odd_row.envelope.to == ()
    assert odd_row.envelope.subject == ""
    assert odd_row.envelope.date is None
    assert odd_row.envelope.message_id is None
    logo, forwarded, resume = odd_row.body.parts
    assert not logo.is_attachment
    assert forwarded.content_type == "message/rfc822"
    assert forwarded.is_attachment
    assert resume.disposition_params["filename"] == "résumé.txt"
    assert bare_row.body.content_type == "text/plain"
    assert bare_row.body.params == {"charset": "us-ascii"}
    assert bare_row.envelope.from_ == ()
    assert bare_row.envelope.sender == ()


@pytest.mark.parametrize(
    ("parameter", "expected"),
    [
        # Before #5, the first two raised from the fetch, and the next two decoded the escape
        # into U+202E, a bidirectional control.
        ("name*=undefined''abc.txt", "abc.txt"),
        ("name*=idna''abc.txt", "abc.txt"),
        ("name*=unicode-escape''%5Cu202e.txt", "\\u202e.txt"),
        ("name*=raw-unicode-escape''%5Cu202e.txt", "\\u202e.txt"),
        ("name*0*=undefined''ab; name*1=c.txt", "abc.txt"),
        ("name*=utf-7''%2B2AA-.txt", chr(0xFFFD) + ".txt"),
        ("name*=x-unknown''caf%C3%A9.txt", "café.txt"),
        ("name*=''caf%C3%A9.txt", "café.txt"),
        ("name*=zlib''abc.txt", "abc.txt"),
        ("name*=iso-8859-1'fr'r%E9sum%E9.txt", "résumé.txt"),
        ('name="plain.txt"', "plain.txt"),
    ],
)
def test_parameters_in_hostile_charsets_decode_as_header_text_does(
    parameter: str, expected: str
) -> None:
    """An RFC 2231 parameter's charset falls back as decode_text's does, and never raises.

    A charset that can't decode, or that would turn escape sequences into the characters they
    stand for, is read as UTF-8, as in an encoded word (review of #42).
    """
    server = FakeImapServer()
    message = crlf(
        f"""\
Subject: Hostile parameters
MIME-Version: 1.0
Content-Type: multipart/mixed; boundary="b"

--b
Content-Type: text/plain; {parameter}
Content-Disposition: attachment; {parameter.replace("name", "filename")}

x
--b--
"""
    )
    server.add_message("INBOX", message, internal_date=WHEN)
    with server.connect() as session:
        session.examine("INBOX")
        (row,) = session.fetch_headers([1])
    (part,) = row.body.parts
    assert part.params["name"] == expected
    assert part.disposition_params["filename"] == expected


@pytest.mark.parametrize("reported", ["first", "last"])
def test_the_server_reads_a_message_id_as_servers_do(reported: Literal["first", "last"]) -> None:
    """Header rows and identity rows take the first Message-ID field, unfolded; empty is none.

    They read it from the header alone, as ``BODY.PEEK[HEADER.FIELDS (... MESSAGE-ID)]`` and
    ``BODY.PEEK[HEADER]`` do, without parsing the rest of the message. For a message with two
    Message-ID fields the envelope reports the first, or the last when the server is made to,
    as Dovecot's does, and the rows still take the first.
    """
    server = FakeImapServer(envelope_message_id=reported)
    folded = b"Message-ID:\r\n <folded@example.com>\r\n\r\nHi.\r\n"
    empty = b"Message-ID:\r\nSubject: Hi\r\n\r\nHi.\r\n"
    twice = b"Message-ID: <first@example.com>\r\nMessage-ID: <second@example.com>\r\n\r\nHi.\r\n"
    for raw in (folded, empty, twice):
        server.add_message("INBOX", raw, internal_date=WHEN)
    with server.connect() as session:
        session.examine("INBOX")
        identities = session.fetch_identities([1, 2, 3])
        headers = session.fetch_headers([1, 2, 3])
    first = ["<folded@example.com>", None, "<first@example.com>"]
    assert [(row.uid, row.size, row.message_id) for row in identities] == [
        (uid, len(raw), message_id)
        for uid, raw, message_id in zip((1, 2, 3), (folded, empty, twice), first, strict=True)
    ]
    assert [row.gm_msgid for row in identities] == [None, None, None]
    assert [row.message_id for row in headers] == first
    assert [row.envelope.message_id for row in headers] == [
        "<folded@example.com>",
        None,
        "<second@example.com>" if reported == "last" else "<first@example.com>",
    ]


def test_the_envelope_reports_the_first_or_the_last_message_id() -> None:
    """Only those two choices exist; the first is the default."""
    with pytest.raises(ValueError, match="envelope_message_id"):
        FakeImapServer(envelope_message_id="middle")  # type: ignore[arg-type]


def test_flags_are_put_in_canonical_form() -> None:
    """System flags get their canonical spelling, and ``\\Recent`` is dropped."""
    server = FakeImapServer()
    server.add_message("INBOX", PLAIN, flags={"\\seen", "\\RECENT", "$Label1"}, internal_date=WHEN)
    with server.connect() as session:
        session.examine("INBOX")
        (row,) = session.fetch_flags([1])
    assert row.flags == {"\\Seen", "$Label1"}


# --- New mail --------------------------------------------------------------------------


def test_new_mail_between_sweeps() -> None:
    """New mail takes the next UID, and raises UIDNEXT, the count and HIGHESTMODSEQ."""
    server = with_notes(2)
    with server.connect() as session:
        before = session.status("INBOX")
        uid = server.add_message("INBOX", PLAIN, internal_date=WHEN)
        after = session.status("INBOX")
        assert uid == before.uidnext
        assert (after.uidnext, after.messages) == (uid + 1, before.messages + 1)
        assert after.highest_modseq is not None
        assert before.highest_modseq is not None
        assert after.highest_modseq > before.highest_modseq
        assert uids_in(session, "INBOX") == [1, 2, uid]


def test_new_mail_during_a_sweep() -> None:
    """Mail arriving between SEARCH and FETCH isn't in that fetch; the next search has it."""
    server = with_notes(2)
    server.before("fetch_headers", lambda: server.add_message("INBOX", PLAIN, internal_date=WHEN))
    with server.connect() as session:
        found = uids_in(session, "INBOX")
        assert [row.uid for row in session.fetch_headers(found)] == [1, 2]
        assert session.search_all_uids() == [1, 2, 3]


# --- Expunges --------------------------------------------------------------------------


def test_expunge_between_sweeps() -> None:
    """An expunge drops the count and raises HIGHESTMODSEQ; UIDNEXT stays."""
    server = with_notes(3)
    with server.connect() as session:
        before = session.status("INBOX")
        server.expunge("INBOX", [2])
        after = session.status("INBOX")
        assert (after.messages, after.uidnext) == (2, before.uidnext)
        assert after.highest_modseq is not None
        assert before.highest_modseq is not None
        assert after.highest_modseq > before.highest_modseq
        assert uids_in(session, "INBOX") == [1, 3]
        assert [row.uid for row in session.fetch_flags([1, 2, 3])] == [1, 3]
    with pytest.raises(KeyError):
        server.expunge("INBOX", [2])


def test_expunge_during_a_sweep() -> None:
    """A message expunged between SEARCH and FETCH is left out of the fetch."""
    server = with_notes(3)
    server.before("fetch_headers", lambda: server.expunge("INBOX", [2]))
    with server.connect() as session:
        found = uids_in(session, "INBOX")
        assert found == [1, 2, 3]
        assert [row.uid for row in session.fetch_headers(found)] == [1, 3]
        assert session.search_all_uids() == [1, 3]


# --- Flag changes with MODSEQ ----------------------------------------------------------


def test_flag_changes_raise_modseq() -> None:
    """Each change raises the message's MODSEQ, and CHANGEDSINCE finds exactly the changes."""
    server = with_notes(3)
    with server.connect() as session:
        baseline = session.examine("INBOX").highest_modseq
        assert baseline is not None
        server.set_flags("INBOX", 1, {"\\Seen"})
        server.set_flags("INBOX", 3, {"\\Flagged"})
        status = session.status("INBOX")
        changed = session.fetch_changed_since(baseline)
        assert [(row.uid, row.flags) for row in changed] == [(1, {"\\Seen"}), (3, {"\\Flagged"})]
        first, second = (row.modseq for row in changed)
        assert first is not None
        assert second is not None
        assert status.highest_modseq is not None
        assert baseline < first < second <= status.highest_modseq
        assert session.fetch_changed_since(first) == [changed[1]]
        # Setting the flags a message already has changes nothing.
        server.set_flags("INBOX", 1, {"\\Seen"})
        assert session.status("INBOX") == status


# --- UIDVALIDITY resets ----------------------------------------------------------------


def test_uidvalidity_reset_between_sweeps() -> None:
    """A reset raises UIDVALIDITY and renumbers the messages from 1, keeping their bytes."""
    server = with_notes(3)
    server.expunge("INBOX", [1])
    with server.connect() as session:
        before = session.status("INBOX")
        uidvalidity = server.reset_uidvalidity("INBOX")
        after = session.status("INBOX")
        assert uidvalidity == after.uidvalidity
        assert after.uidvalidity > before.uidvalidity
        assert (after.messages, after.uidnext) == (2, 3)
        assert session.examine("INBOX").uidvalidity == uidvalidity
        assert session.search_all_uids() == [1, 2]
        assert [message.data for message in session.fetch_messages([1, 2])] == [note(2), note(3)]


def test_uidvalidity_reset_drops_sessions_with_the_folder_open() -> None:
    """As Dovecot does, the server disconnects sessions that have the folder open."""
    server = with_notes(2)
    server.add_folder("Sent", special_use="\\Sent")
    reader = server.connect()
    bystander = server.connect()
    reader.examine("INBOX")
    bystander.examine("Sent")
    server.reset_uidvalidity("INBOX")
    with pytest.raises(ImapConnectionError):
        reader.search_all_uids()
    with pytest.raises(ImapConnectionError):
        reader.status("Sent")
    assert bystander.status("INBOX").messages == 2
    with server.connect() as fresh:
        assert uids_in(fresh, "INBOX") == [1, 2]


def test_uidvalidity_reset_during_a_sweep() -> None:
    """A reset in the middle of a sweep fails the sweep's next call."""
    server = with_notes(2)
    server.before("fetch_headers", lambda: server.reset_uidvalidity("INBOX"))
    with server.connect() as session:
        found = uids_in(session, "INBOX")
        with pytest.raises(ImapConnectionError):
            session.fetch_headers(found)


# --- Gmail mode ------------------------------------------------------------------------


def test_gmail_mode_has_gmail_folders() -> None:
    """Gmail's folders carry their SPECIAL-USE flags, and ``[Gmail]`` can't be opened."""
    server = FakeImapServer(gmail=True)
    with server.connect() as session:
        assert "X-GM-EXT-1" in session.capabilities()
        folders = {folder.name: folder for folder in session.list_folders()}
        uses = {folder.special_use for folder in folders.values()}
        assert {"\\All", "\\Drafts", "\\Flagged", "\\Important", "\\Junk", "\\Sent", "\\Trash"} <= (
            uses
        )
        assert not folders["[Gmail]"].selectable
        with pytest.raises(ImapCommandError):
            session.examine("[Gmail]")
        with pytest.raises(ImapCommandError):
            session.status("[Gmail]")
    assert server.special_folder("\\All") == "[Gmail]/All Mail"


def test_gmail_labels_are_folders_over_one_message() -> None:
    """A message in INBOX with a label is in INBOX, the label and All Mail, with one identity."""
    server = FakeImapServer(gmail=True)
    server.add_message(
        "INBOX", INVOICE, labels={"Bills/2026"}, gm_msgid=101, gm_thrid=100, internal_date=WHEN
    )
    with server.connect() as session:
        rows = []
        for folder in ("INBOX", "Bills/2026", "[Gmail]/All Mail"):
            (row,) = session.fetch_headers(uids_in(session, folder))
            rows.append(row)
        assert {(row.gm_msgid, row.gm_thrid) for row in rows} == {(101, 100)}
        assert all(row.gm_labels == {"\\Inbox", "Bills/2026"} for row in rows)
        names = {folder.name for folder in session.list_folders()}
        assert {"Bills", "Bills/2026"} <= names
        assert uids_in(session, "[Gmail]/Trash") == []


def test_gmail_trash_and_spam_hold_messages_alone() -> None:
    """Mail in Trash or Spam is only there: not in All Mail, INBOX or its labels."""
    server = FakeImapServer(gmail=True)
    server.add_message("[Gmail]/Trash", PLAIN, labels={"Receipts"}, internal_date=WHEN)
    server.add_message("[Gmail]/Spam", NEWSLETTER, internal_date=WHEN)
    with server.connect() as session:
        counts = {
            folder: session.status(folder).messages
            for folder in ("[Gmail]/Trash", "[Gmail]/Spam", "[Gmail]/All Mail", "INBOX", "Receipts")
        }
    assert counts == {
        "[Gmail]/Trash": 1,
        "[Gmail]/Spam": 1,
        "[Gmail]/All Mail": 0,
        "INBOX": 0,
        "Receipts": 0,
    }


def test_gmail_label_changes_move_the_message_and_raise_modseq() -> None:
    """Archiving in Gmail's web interface removes ``\\Inbox``; All Mail sees a change."""
    server = FakeImapServer(gmail=True)
    server.add_message("INBOX", PLAIN, gm_msgid=7, internal_date=WHEN)
    with server.connect() as session:
        baseline = session.examine("[Gmail]/All Mail").highest_modseq
        assert baseline is not None
        server.set_labels(7, {"Receipts"})
        assert session.status("INBOX").messages == 0
        assert session.status("Receipts").messages == 1
        session.examine("[Gmail]/All Mail")
        (row,) = session.fetch_changed_since(baseline)
        assert (row.uid, row.flags, row.gm_labels) == (1, frozenset(), {"Receipts"})
        # A label the message gets back gives it a new UID in that folder.
        server.set_labels(7, {"\\INBOX", "Receipts"})
        assert uids_in(session, "INBOX") == [2]


def test_gmail_flags_belong_to_the_message_and_starred_follows_flagged() -> None:
    """A flag set in one folder shows in all of them, and ``\\Flagged`` puts mail in Starred."""
    server = FakeImapServer(gmail=True)
    uid = server.add_message("INBOX", PLAIN, labels={"Receipts"}, internal_date=WHEN)
    server.set_flags("INBOX", uid, {"\\Flagged", "\\Seen"})
    server.add_message("[Gmail]/Starred", NEWSLETTER, internal_date=WHEN)
    with server.connect() as session:
        assert session.status("[Gmail]/Starred").messages == 2
        for folder in ("Receipts", "[Gmail]/All Mail"):
            session.examine(folder)
            assert session.fetch_flags([1])[0].flags == {"\\Flagged", "\\Seen"}
        server.set_flags("Receipts", 1, {"\\Seen"})
        assert session.status("[Gmail]/Starred").messages == 1


def test_gmail_expunge_does_what_gmail_does() -> None:
    """Expunging removes a label, All Mail sends to Trash, and Trash deletes for good."""
    server = FakeImapServer(gmail=True)
    server.add_message("INBOX", PLAIN, labels={"Receipts"}, gm_msgid=7, internal_date=WHEN)

    def counts() -> tuple[int, ...]:
        with server.connect() as session:
            folders = ("INBOX", "Receipts", "[Gmail]/All Mail", "[Gmail]/Trash")
            return tuple(session.status(folder).messages for folder in folders)

    server.expunge("INBOX", [1])
    assert counts() == (0, 1, 1, 0)
    server.expunge("[Gmail]/All Mail", [1])
    assert counts() == (0, 0, 0, 1)
    server.expunge("[Gmail]/Trash", [1])
    assert counts() == (0, 0, 0, 0)
    with pytest.raises(KeyError):
        server.set_labels(7, {"\\Inbox"})


def test_gmail_values_are_checked() -> None:
    """X-GM-MSGIDs are unique, Gmail's folders are fixed, and labels need Gmail mode."""
    gmail = FakeImapServer(gmail=True)
    gmail.add_message("INBOX", PLAIN, gm_msgid=7, internal_date=WHEN)
    with pytest.raises(ValueError, match="taken"):
        gmail.add_message("INBOX", PLAIN, gm_msgid=7, internal_date=WHEN)
    first = gmail.add_message("[Gmail]/All Mail", PLAIN, internal_date=WHEN)
    second = gmail.add_message("[Gmail]/All Mail", PLAIN, internal_date=WHEN)
    with gmail.connect() as session:
        session.examine("[Gmail]/All Mail")
        msgids = [row.gm_msgid for row in session.fetch_headers([first, second])]
    assert len(set(msgids)) == 2
    assert 7 not in msgids
    with pytest.raises(ValueError, match="fixed"):
        gmail.add_folder("Sent", special_use="\\Sent")
    with pytest.raises(ValueError, match="Gmail"):
        gmail.add_folder("[Gmail]/Mine")
    with pytest.raises(ValueError):
        gmail.add_message("[Gmail]", PLAIN, internal_date=WHEN)
    with pytest.raises(ValueError, match="gmail=True"):
        FakeImapServer().set_labels(7, {"\\Inbox"})
    with pytest.raises(ValueError, match="delimiter"):
        FakeImapServer(gmail=True, delimiter=".")


def test_gmail_ids_need_the_gmail_capability() -> None:
    """Without ``X-GM-EXT-1``, sessions get no ``X-GM-*`` values, even in Gmail's layout."""
    server = FakeImapServer(gmail=True, without={"X-GM-EXT-1"})
    server.add_message("INBOX", PLAIN, internal_date=WHEN)
    with server.connect() as session:
        session.examine("INBOX")
        (row,) = session.fetch_headers([1])
        (flags,) = session.fetch_flags([1])
    assert (row.gm_msgid, row.gm_thrid, row.gm_labels, flags.gm_labels) == (None,) * 4


# --- Missing capabilities --------------------------------------------------------------


def test_a_server_without_condstore() -> None:
    """No HIGHESTMODSEQ or MODSEQ, CHANGEDSINCE is refused, and full FLAGS fetches still work."""
    server = with_notes(1, without={"CONDSTORE"})
    with server.connect() as session:
        assert "CONDSTORE" not in session.capabilities()
        assert session.status("INBOX").highest_modseq is None
        assert session.examine("INBOX").highest_modseq is None
        assert session.fetch_flags([1])[0].modseq is None
        with pytest.raises(ImapCommandError, match="CONDSTORE"):
            session.fetch_changed_since(0)
        server.set_flags("INBOX", 1, {"\\Seen"})
        assert session.fetch_flags(session.search_all_uids())[0].flags == {"\\Seen"}


@pytest.mark.parametrize("missing", [{"MOVE"}, {"UIDPLUS"}, {"MOVE", "UIDPLUS"}])
def test_a_server_without_move_or_uidplus(missing: set[str]) -> None:
    """The capabilities say what is missing; reading works as before."""
    server = with_notes(1, without=missing)
    with server.connect() as session:
        capabilities = session.capabilities()
        assert not missing & capabilities
        assert "IMAP4REV1" in capabilities
        assert [row.uid for row in session.fetch_headers(uids_in(session, "INBOX"))] == [1]


def test_a_server_without_special_use_or_children() -> None:
    """Without those capabilities, LIST has no SPECIAL-USE or child attributes."""
    server = FakeImapServer(without={"special-use", "CHILDREN"})
    server.add_folder("Sent", special_use="\\Sent")
    with server.connect() as session:
        assert all(folder.attributes == frozenset() for folder in session.list_folders())


def test_without_names_only_capabilities_the_server_has() -> None:
    """Leaving out a capability the server wouldn't have is a mistake in the test."""
    with pytest.raises(ValueError, match="X-GM-EXT-1"):
        FakeImapServer(without={"X-GM-EXT-1"})


# --- Failure injection -----------------------------------------------------------------


def test_every_session_method_can_be_scripted() -> None:
    """The scripting vocabulary covers exactly the protocols' methods that send a command."""
    protocol = {name for name in vars(ImapSession) if not name.startswith("_")}
    writes = {name for name in vars(WritableSession) if not name.startswith("_")}
    # why_no_move() answers from the capabilities, so it sends nothing to script.
    assert protocol | (writes - {"why_no_move"}) == METHODS == set(CALLS) | set(WRITE_CALLS)
    assert {"UID FETCH", "UID STORE", "UID MOVE", "UID EXPUNGE", "APPEND"} <= COMMANDS
    assert "EXPUNGE" not in COMMANDS  # No session has a plain EXPUNGE to send (D9).


@pytest.mark.parametrize("method", sorted(CALLS))
def test_a_failure_can_be_injected_at_any_call(method: str) -> None:
    """The scripted call raises once; with a command error, the session carries on."""
    server = with_notes(1)
    session = server.connect()
    session.examine("INBOX")
    server.calls.clear()
    server.fail(method, error=ImapCommandError)
    with pytest.raises(ImapCommandError, match=f"injected failure in {method}"):
        CALLS[method](session)
    if method == "logout":
        # LOGOUT ends the session even when it fails.
        with pytest.raises(ImapConnectionError):
            session.status("INBOX")
        return
    # INBOX is still open, except after a failed EXAMINE, and the next call reopens it.
    CALLS[method](session)
    assert server.calls.count(method) == 2
    session.logout()


def test_a_dropped_connection_ends_the_session() -> None:
    """By default an injected failure drops the connection; a new session works."""
    server = with_notes(1)
    server.fail("UID FETCH")
    session = server.connect()
    session.examine("INBOX")
    with pytest.raises(ImapConnectionError, match="injected"):
        session.fetch_headers([1])
    with pytest.raises(ImapConnectionError):
        session.status("INBOX")
    assert server.calls.count("STATUS") == 0  # A closed connection sends nothing.
    with server.connect() as again:
        again.examine("INBOX")
        assert [row.uid for row in again.fetch_headers([1])] == [1]


def test_a_failure_targets_the_nth_call_on_a_folder() -> None:
    """``nth`` counts matching calls from now on, and ``folder`` narrows what matches."""
    server = with_notes(1)
    server.add_folder("Sent", special_use="\\Sent")
    server.fail("STATUS", folder="Sent", nth=2, error=ImapCommandError("NO try later"))
    with server.connect() as session:
        session.status("Sent")
        session.status("INBOX")
        session.status("INBOX")
        with pytest.raises(ImapCommandError, match="try later"):
            session.status("Sent")
        session.status("Sent")


def test_scripting_checks_its_arguments() -> None:
    """Names that are neither methods nor commands, and counts below 1, are refused."""
    server = FakeImapServer()
    with pytest.raises(ValueError, match="UID FETCH"):
        server.fail("FETCH")
    with pytest.raises(ValueError):
        server.before("fetch", lambda: None)
    with pytest.raises(ValueError, match="nth"):
        server.fail("STATUS", nth=0)


def test_before_runs_once_just_before_the_call() -> None:
    """The action runs before the matching call is served, and only once."""
    server = with_notes(1)
    order: list[str] = []
    server.before("search_all_uids", lambda: order.append("action"))
    with server.connect() as session:
        session.examine("INBOX")
        order.append("examined")
        session.search_all_uids()
        order.append("searched")
        session.search_all_uids()
    assert order == ["examined", "action", "searched"]


# --- Call counts -----------------------------------------------------------------------


def quiet_sync(session: ImapSession, known: dict[str, FolderStatus]) -> None:
    """Sync in the cheapest way: STATUS each folder, and look inside only if it changed.

    Args:
        session: The session.
        known: Each folder's status at the last sync, updated in place.
    """
    for folder in session.list_folders():
        if not folder.selectable:
            continue
        status = session.status(folder.name)
        if known.get(folder.name) == status:
            continue
        session.examine(folder.name)
        session.fetch_headers(session.search_all_uids())
        known[folder.name] = status


def test_a_quiet_sync_costs_one_status_per_folder() -> None:
    """Call counts show a second sync of an unchanged account: one STATUS each, no FETCH."""
    server = with_notes(3)
    server.add_folder("Sent", special_use="\\Sent")
    server.add_folder("Archive", special_use="\\Archive")
    server.add_message("Sent", PLAIN, internal_date=WHEN)
    known: dict[str, FolderStatus] = {}
    with server.connect() as session:
        quiet_sync(session, known)
        assert server.calls.count("UID FETCH") == 2  # Archive is empty, so it fetches nothing.
        server.calls.clear()
        quiet_sync(session, known)
        assert server.calls.count("STATUS") == 3
        assert server.calls.count("UID FETCH") == 0
        assert server.calls.count("EXAMINE") == 0
        server.add_message("Sent", NEWSLETTER, internal_date=WHEN)
        server.calls.clear()
        quiet_sync(session, known)
    assert server.calls.count("STATUS") == 3
    assert [call.folder for call in server.calls.matching("UID FETCH")] == ["Sent"]


def test_the_call_log_records_each_call() -> None:
    """Each call has its session, method, command, folder and UIDs."""
    server = with_notes(3)
    first = server.connect()
    second = server.connect()
    first.examine("inbox")
    first.fetch_headers([3, 1, 1])
    first.fetch_changed_since(5)
    first.fetch_messages([])
    second.capabilities()
    fetches = server.calls.matching("UID FETCH")
    assert [(call.method, call.folder, call.uids) for call in fetches] == [
        ("fetch_headers", "INBOX", (1, 3)),
        ("fetch_changed_since", "INBOX", ()),
    ]
    assert fetches[1].modseq == 5
    (empty,) = server.calls.matching("fetch_messages")
    assert empty.command is None  # An empty fetch sends nothing.
    assert server.calls.count(folder="Inbox") == 4
    assert server.calls.count(session=second.number) == 1
    assert server.calls[-1].method == "capabilities"
    assert server.calls[-1].command is None
    assert len(server.calls) == len(list(server.calls)) == 5


def test_the_call_log_refuses_unknown_names() -> None:
    """``count("FETCH")`` would always be 0, since the command is ``UID FETCH``, so it raises."""
    server = FakeImapServer()
    with pytest.raises(ValueError, match="UID FETCH"):
        server.calls.count("FETCH")


# --- Threads ---------------------------------------------------------------------------


def test_sessions_in_threads_share_one_server() -> None:
    """Sessions in worker threads read while another thread changes flags, without errors."""
    server = with_notes(40)

    def read() -> int:
        with server.connect() as session:
            for _ in range(10):
                session.fetch_headers(uids_in(session, "INBOX"))
            return session.number

    def write() -> None:
        for uid in range(1, 41):
            server.set_flags("INBOX", uid, {"\\Seen"})

    with ThreadPoolExecutor(max_workers=5) as pool:
        readers = [pool.submit(read) for _ in range(4)]
        writer = pool.submit(write)
        numbers = {future.result() for future in readers}
        writer.result()
    assert numbers == {1, 2, 3, 4}
    assert server.calls.count("EXAMINE") == 40
    with server.connect() as session:
        rows = session.fetch_flags(uids_in(session, "INBOX"))
    assert all(row.flags == {"\\Seen"} for row in rows)
