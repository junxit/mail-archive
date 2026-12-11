"""The contract that every WritableSession implementation keeps (#9).

These tests use only the :class:`~mail_archive.core.imap.WritableSession` protocol and the
:class:`~tests.contract.servers.ContractServer` back door, so they run unchanged against every
server in ``servers.SERVERS``: the fake one, the fake one without MOVE, and Dovecot in CI's
integration job, which is what #9's first acceptance criterion asks for.

What they check is the ticket's Scope: flag changes, moves and deletes round-trip, ``APPEND``
returns the new UID, the ``UID COPY`` fallback stands in for a server without MOVE, and a
server without UIDPLUS disables moves with a reason rather than send a plain ``EXPUNGE``
(D9, invariant 2). They also check what a flag change reads when a store's reply names
nothing: a fetch's MODSEQ, against the HIGHESTMODSEQ the ``SELECT`` reported (#203).
"""

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone

import pytest

from mail_archive.core.imap import NO_UIDPLUS, ImapCommandError, WritableSession
from mail_archive.core.models import FolderInfo
from tests.contract.servers import ContractServer
from tests.messages import PLAIN, note

WHEN = datetime(2026, 9, 24, 9, 30, tzinfo=timezone(timedelta(hours=2)))


@pytest.fixture
def writer(server: ContractServer) -> Iterator[WritableSession]:
    """Open a writable session on the test's server, and log out afterwards.

    Args:
        server: The test's server.

    Yields:
        The session.
    """
    with server.connect_writable() as opened:
        yield opened


def trash(session: WritableSession) -> str:
    """Find the Trash folder by SPECIAL-USE, as a plain delete does (D9).

    Args:
        session: The session.

    Returns:
        Its name.
    """
    return next(folder.name for folder in session.list_folders() if folder.special_use == "\\Trash")


def folder(session: WritableSession, name: str) -> FolderInfo:
    """Find one folder in the list.

    Args:
        session: The session.
        name: Its name.

    Returns:
        Its entry.
    """
    return next(entry for entry in session.list_folders() if entry.name == name)


def flags_of(session: WritableSession, uid: int) -> frozenset[str]:
    """Read one message's flags from the open folder.

    Args:
        session: The session.
        uid: The message's UID.

    Returns:
        Its flags, or an empty set when the folder no longer holds it.
    """
    rows = session.fetch_flags([uid])
    return rows[0].flags if rows else frozenset()


def test_the_session_has_every_write_method(writer: WritableSession) -> None:
    """It implements the whole WritableSession protocol, reads included."""
    assert isinstance(writer, WritableSession)


def test_select_opens_a_folder_read_write(writer: WritableSession) -> None:
    """A read-write SELECT reports the folder, and says it isn't read-only."""
    info = writer.select("INBOX")
    assert info.read_only is False
    assert info.uidvalidity > 0


def test_a_write_without_a_folder_open_raises(writer: WritableSession) -> None:
    """Writing with no folder open for writing raises, and sends nothing."""
    with pytest.raises(ImapCommandError):
        writer.store_flags([1], ["\\Seen"], add=True)
    writer.examine("INBOX")  # Read-only: still no folder open for writing.
    with pytest.raises(ImapCommandError):
        writer.store_flags([1], ["\\Seen"], add=True)


def test_flags_round_trip(server: ContractServer, writer: WritableSession) -> None:
    """Flags added and taken away come back from the server, and nothing else changes."""
    uid = server.append("INBOX", note(1), internal_date=WHEN)
    writer.select("INBOX")
    writer.store_flags([uid], ["\\Seen", "\\Flagged"], add=True)
    assert {"\\Seen", "\\Flagged"} <= flags_of(writer, uid)
    writer.store_flags([uid], ["\\Seen"], add=False)
    found = flags_of(writer, uid)
    assert "\\Seen" not in found
    assert "\\Flagged" in found
    assert writer.fetch_messages([uid])[0].data == note(1)


def test_a_store_of_no_flags_sends_nothing(server: ContractServer, writer: WritableSession) -> None:
    """Storing no flags changes nothing and reports nothing."""
    uid = server.append("INBOX", note(1), internal_date=WHEN)
    writer.select("INBOX")
    assert writer.store_flags([uid], [], add=True).modseqs == {}
    assert writer.store_flags([], ["\\Seen"], add=True).modseqs == {}
    assert flags_of(writer, uid) == frozenset()


def test_a_store_reports_modseqs_under_condstore(
    server: ContractServer, writer: WritableSession
) -> None:
    """With CONDSTORE a STORE reports each message's new MODSEQ, even with .SILENT."""
    uid = server.append("INBOX", note(1), internal_date=WHEN)
    writer.select("INBOX")
    result = writer.store_flags([uid], ["\\Seen"], add=True)
    if "CONDSTORE" in writer.capabilities():
        assert result.modseqs[uid] > 0
        assert result.highest_modseq == result.modseqs[uid]
    else:
        assert result.modseqs == {}


def test_a_store_with_nothing_to_change_reports_no_modseq(
    server: ContractServer, writer: WritableSession
) -> None:
    """A flag the message has already, or one it hasn't got to take away, draws no new
    mod-sequence, so the reply names no MODSEQ, as RFC 7162 section 3.1.11 says a server
    should. A Gmail label move reads a store's silence about a message another of its stores
    named as just that: nothing to change on it (#176)."""
    uid = server.append("INBOX", note(1), internal_date=WHEN)
    writer.select("INBOX")
    writer.store_flags([uid], ["\\Seen"], add=True)
    assert writer.store_flags([uid], ["\\Seen"], add=True).modseqs == {}
    assert writer.store_flags([uid], ["\\Flagged"], add=False).modseqs == {}
    assert flags_of(writer, uid) == {"\\Seen"}


def test_a_fetch_after_a_store_shows_the_change_with_a_newer_modseq(
    server: ContractServer, writer: WritableSession
) -> None:
    """Under CONDSTORE a fetch after a store shows the flag stored, with a MODSEQ above the
    HIGHESTMODSEQ the SELECT before the store reported: what a flag change reads when the
    store's own reply names nothing, as a server may for a .SILENT store (#203)."""
    uid = server.append("INBOX", note(1), internal_date=WHEN)
    opened = writer.select("INBOX")
    if "CONDSTORE" not in writer.capabilities():
        pytest.skip("without CONDSTORE nothing is owed, so nothing is fetched")
    assert opened.highest_modseq is not None
    writer.store_flags([uid], ["\\Seen"], add=True)
    (row,) = writer.fetch_flags([uid])
    assert "\\Seen" in row.flags
    assert row.modseq is not None
    assert row.modseq > opened.highest_modseq


def test_a_store_with_nothing_to_change_leaves_the_modseq_as_it_was(
    server: ContractServer, writer: WritableSession
) -> None:
    """A store with nothing to change on a message leaves its MODSEQ at or below the
    HIGHESTMODSEQ the SELECT before the store reported, as RFC 7162 section 3.1.11 says a
    server should. So the fetch after it shows the message unchanged, and a flag it had
    already isn't taken for the write's own change, which undo would then take away (#203)."""
    uid = server.append("INBOX", note(1), internal_date=WHEN)
    writer.select("INBOX")
    if "CONDSTORE" not in writer.capabilities():
        pytest.skip("without CONDSTORE nothing is owed, so nothing is fetched")
    writer.store_flags([uid], ["\\Seen"], add=True)
    opened = writer.select("INBOX")
    assert opened.highest_modseq is not None
    writer.store_flags([uid], ["\\Seen"], add=True)
    (row,) = writer.fetch_flags([uid])
    assert row.modseq is not None
    assert row.modseq <= opened.highest_modseq


def test_changed_since_the_select_reads_a_store_and_the_changes_made_before_it(
    server: ContractServer, writer: WritableSession
) -> None:
    """What a flag change leaves the next sync to read, under CONDSTORE (#306). Another client
    stars one message and answers another after the write's SELECT, and the write's store then
    marks the first read. The write leaves the folder's cached HIGHESTMODSEQ at the SELECT's, so
    the next sync's STATUS reports one above it and the sync doesn't stop there; its
    CHANGEDSINCE from the SELECT's returns both messages, each with every flag the server holds
    and a MODSEQ above the SELECT's: the store's own change read back, and the other client's
    with it, even on the message the store changed. CHANGEDSINCE from what STATUS reported,
    which that sync leaves the cache holding, then returns nothing."""
    first, second = (server.append("INBOX", note(n), internal_date=WHEN) for n in (1, 2))
    opened = writer.select("INBOX")
    if "CONDSTORE" not in writer.capabilities():
        pytest.skip("without CONDSTORE a sync fetches every message's flags instead")
    assert opened.highest_modseq is not None
    server.set_flags("INBOX", first, {"\\Flagged"})
    server.set_flags("INBOX", second, {"\\Answered"})
    writer.store_flags([first], ["\\Seen"], add=True)
    with server.connect() as reader:
        status = reader.status("INBOX")
        assert status.highest_modseq is not None
        assert status.highest_modseq > opened.highest_modseq
        reader.examine("INBOX")
        rows = reader.fetch_changed_since(opened.highest_modseq)
        assert reader.fetch_changed_since(status.highest_modseq) == []
    assert [(row.uid, row.flags) for row in rows] == [
        (first, {"\\Flagged", "\\Seen"}),
        (second, {"\\Answered"}),
    ]
    for row in rows:
        assert row.modseq is not None
        assert opened.highest_modseq < row.modseq <= status.highest_modseq


def test_a_move_round_trips(server: ContractServer, writer: WritableSession) -> None:
    """A move takes the mail out of its folder and puts it in the other, bytes and all."""
    uid = server.append("INBOX", PLAIN, internal_date=WHEN)
    where = trash(writer)
    writer.select("INBOX")
    result = writer.move([uid], where)
    assert result.how in ("move", "copy")
    assert result.uids == (uid,)
    assert writer.search_all_uids() == []
    writer.select(where)
    assert result.copied is not None  # Every server the suite runs has UIDPLUS.
    moved = result.copied.uids[uid]
    assert writer.search_uids([moved]) == [moved]
    assert writer.fetch_messages([moved])[0].data == PLAIN


def test_a_move_of_no_uids_sends_nothing(server: ContractServer, writer: WritableSession) -> None:
    """Moving no messages does nothing, and leaves the folder's mail where it is."""
    uid = server.append("INBOX", note(1), internal_date=WHEN)
    writer.select("INBOX")
    assert writer.move([], trash(writer)).uids == ()
    assert writer.search_all_uids() == [uid]


def test_a_move_without_move_uses_copy_and_uid_expunge(
    server: ContractServer, writer: WritableSession
) -> None:
    """Without MOVE, a move copies, flags the original \\Deleted and expunges that UID alone."""
    if "MOVE" in writer.capabilities():
        pytest.skip("this server has MOVE, so the fallback isn't used")
    uid = server.append("INBOX", PLAIN, internal_date=WHEN)
    other = server.append("INBOX", note(2), internal_date=WHEN)
    where = trash(writer)
    writer.select("INBOX")
    result = writer.move([uid], where)
    assert result.how == "copy"
    # The UID EXPUNGE named one UID, so the message beside it stays, whatever its flags.
    assert writer.search_all_uids() == [other]


def test_an_expunge_removes_only_the_uids_it_names(
    server: ContractServer, writer: WritableSession
) -> None:
    """``expunge`` flags its UIDs ``\\Deleted`` and expunges them alone (#14): a message another
    client flagged ``\\Deleted`` stays, as ``UID EXPUNGE`` keeps it, where a plain ``EXPUNGE``
    would take it too (D9, invariant 2)."""
    gone = server.append("INBOX", note(1), internal_date=WHEN)
    flagged = server.append("INBOX", note(2), internal_date=WHEN)
    writer.select("INBOX")
    writer.store_flags([flagged], ["\\Deleted"], add=True)
    writer.expunge([gone])
    assert writer.search_all_uids() == [flagged]
    writer.select(trash(writer))
    assert writer.search_all_uids() == []


def test_an_expunge_of_no_uids_sends_nothing(
    server: ContractServer, writer: WritableSession
) -> None:
    """Expunging no messages does nothing."""
    uid = server.append("INBOX", note(1), internal_date=WHEN)
    writer.select("INBOX")
    writer.expunge([])
    assert writer.search_all_uids() == [uid]


def test_an_expunge_needs_uidplus(writer: WritableSession) -> None:
    """``UID EXPUNGE`` is UIDPLUS's: every server the suite runs offers it."""
    assert "UIDPLUS" in writer.capabilities()


def test_append_returns_the_new_uid(server: ContractServer, writer: WritableSession) -> None:
    """APPEND adds the message, with its flags and date, and reports its UID under UIDPLUS."""
    if not server.carries(PLAIN):
        pytest.skip("this server's back door would rewrite the bytes")
    result = writer.append("INBOX", PLAIN, flags=["\\Seen"], internal_date=WHEN)
    assert "UIDPLUS" in writer.capabilities()
    assert result.uid is not None
    # The UIDVALIDITY it reports is the server's word for the folder as it was: Dovecot can
    # name a different one than the next SELECT reports for a folder its APPEND created, so a
    # caller checks it rather than assumes it (#18, #20, #31).
    assert result.uidvalidity is not None
    assert result.uidvalidity > 0
    writer.select("INBOX")
    assert writer.search_all_uids() == [result.uid]
    assert flags_of(writer, result.uid) == frozenset({"\\Seen"})
    rows = writer.fetch_headers([result.uid])
    assert rows[0].internal_date == WHEN
    assert writer.fetch_messages([result.uid])[0].data == PLAIN


def test_append_leaves_the_open_folder_open(
    server: ContractServer, writer: WritableSession
) -> None:
    """APPEND names its own folder, so the folder open for writing stays open."""
    uid = server.append("INBOX", note(1), internal_date=WHEN)
    writer.select("INBOX")
    writer.append(trash(writer), PLAIN, internal_date=WHEN)
    writer.store_flags([uid], ["\\Seen"], add=True)
    assert flags_of(writer, uid) == frozenset({"\\Seen"})


def test_append_refuses_bytes_a_server_would_rewrite(writer: WritableSession) -> None:
    """A message holding a bare CR or LF, which isn't a valid message, never reaches a server."""
    with pytest.raises(ValueError, match="bare CR or a bare LF"):
        writer.append("INBOX", b"Subject: x\nno CRLF\n", internal_date=WHEN)
    with pytest.raises(ValueError, match="needs a message"):
        writer.append("INBOX", b"", internal_date=WHEN)


def test_a_naive_internal_date_is_refused(writer: WritableSession) -> None:
    """An INTERNALDATE without a time zone names no instant, so APPEND refuses it."""
    with pytest.raises(ValueError, match="time zone"):
        writer.append("INBOX", PLAIN, internal_date=datetime(2026, 1, 1))  # noqa: DTZ001


def test_why_no_move_follows_the_capabilities(writer: WritableSession) -> None:
    """A server with MOVE or UIDPLUS can move mail; without both, it says why it can't."""
    if {"MOVE", "UIDPLUS"} & writer.capabilities():
        assert writer.why_no_move() is None
    else:
        assert writer.why_no_move() == NO_UIDPLUS


def test_a_store_of_a_flag_that_cant_be_sent_raises(writer: WritableSession) -> None:
    """A flag holding a space, a quote or a bracket never goes on the wire."""
    writer.select("INBOX")
    for flag in ("two words", 'quote"', "brace{", "paren)", "", "\\"):
        with pytest.raises(ValueError):
            writer.store_flags([1], [flag], add=True)


def test_gmail_labels_need_the_extension(writer: WritableSession) -> None:
    """X-GM-LABELS works only where the server offers X-GM-EXT-1."""
    writer.select("INBOX")
    if "X-GM-EXT-1" not in writer.capabilities():
        with pytest.raises(ImapCommandError):
            writer.store_labels([1], ["Receipts"], add=True)
