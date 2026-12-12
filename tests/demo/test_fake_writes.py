"""The fake server's own write features (#9): its call log, Gmail's labels, and failures.

What writes share with real servers is checked by the contract suite, in
``tests/contract/test_writes.py``. These tests cover what only the fake server offers: which
commands a write records, what Gmail mode does with a move, a write a test makes fail, and a
server that sends no untagged FETCH for a ``.SILENT`` store (#203).
"""

from collections.abc import Callable
from datetime import UTC, datetime

import pytest

from mail_archive.core.imap import ImapCommandError, ImapConnectionError, WritableSession
from mail_archive.demo.fake_server import FakeImapServer, FakeWritableImapSession
from tests.messages import PLAIN, note

WHEN = datetime(2026, 9, 24, 9, 30, tzinfo=UTC)

#: One call of each writable method, on a plain server whose INBOX holds UID 1.
WRITE_CALLS: dict[str, Callable[[FakeWritableImapSession], object]] = {
    "select": lambda session: session.select("INBOX"),
    "store_flags": lambda session: session.store_flags([1], ["\\Seen"], add=True),
    "move": lambda session: session.move([1], "Trash"),
    "expunge": lambda session: session.expunge([1]),
    "append": lambda session: session.append("INBOX", note(9), internal_date=WHEN),
}


def plain(count: int = 1, *, without: frozenset[str] = frozenset()) -> FakeImapServer:
    """A plain server with a Trash folder and some notes in INBOX.

    Args:
        count: How many notes.
        without: Capabilities to leave out.

    Returns:
        The server.
    """
    server = FakeImapServer(without=without)
    server.add_folder("Trash", special_use="\\Trash")
    for number in range(1, count + 1):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    return server


def test_a_writable_session_is_a_separate_factory() -> None:
    """connect() gives a session that can't write; connect_writable() one that can (D9)."""
    server = plain()
    read_only = server.connect()
    assert not isinstance(read_only, WritableSession)
    assert isinstance(server.connect_writable(), WritableSession)
    assert read_only.number == 1  # Both are numbered as sessions of one server.
    assert server.connect_writable().number == 3


def test_each_write_records_its_command() -> None:
    """The call log names the command a real server would see, with the UIDs it carried."""
    server = plain(2)
    with server.connect_writable() as writer:
        writer.select("INBOX")
        writer.store_flags([1, 2], ["\\Seen"], add=True)
        writer.move([1], "Trash")
        writer.append("INBOX", PLAIN, internal_date=WHEN)
    assert [call.command for call in server.calls] == [
        "SELECT",
        "UID STORE",
        "UID MOVE",
        "APPEND",
        "LOGOUT",
    ]
    stored = server.calls.matching("store_flags")[0]
    assert (stored.folder, stored.uids) == ("INBOX", (1, 2))


def test_a_store_of_nothing_sends_no_command() -> None:
    """Storing no flags, or on no UIDs, sends nothing, as a real client wouldn't."""
    server = plain()
    with server.connect_writable() as writer:
        writer.select("INBOX")
        writer.store_flags([1], [], add=True)
        writer.store_flags([], ["\\Seen"], add=True)
    assert server.calls.count("UID STORE") == 0


def test_the_fallback_records_three_commands() -> None:
    """Without MOVE, one move records UID COPY, UID STORE and UID EXPUNGE, under "move"."""
    server = plain(without=frozenset({"MOVE"}))
    with server.connect_writable() as writer:
        writer.select("INBOX")
        writer.move([1], "Trash")
    assert [call.command for call in server.calls.matching("move")] == [
        "UID COPY",
        "UID STORE",
        "UID EXPUNGE",
    ]
    assert server.calls.count("store_flags") == 0  # The store inside a move isn't a flag change.


def test_a_uid_expunge_removes_only_deleted_messages() -> None:
    """UID EXPUNGE takes away the messages among its UIDs that are flagged \\Deleted, no more."""
    server = plain(2, without=frozenset({"MOVE"}))
    with server.connect_writable() as writer:
        writer.select("INBOX")
        writer.move([1], "Trash")
        assert writer.search_all_uids() == [2]  # UID 2 wasn't named, so it stays.
        writer.select("Trash")
        assert writer.search_all_uids() == [1]


def test_without_uidplus_there_is_no_uid_expunge() -> None:
    """A server without UIDPLUS has no UID-scoped expunge, so moves are refused (D9)."""
    server = plain(without=frozenset({"MOVE", "UIDPLUS"}))
    with server.connect_writable() as writer:
        writer.select("INBOX")
        with pytest.raises(ImapCommandError, match="neither MOVE nor UIDPLUS"):
            writer.move([1], "Trash")
    assert server.calls.count("UID COPY") == 0


def test_append_without_uidplus_reports_no_uid() -> None:
    """Without UIDPLUS the append happens, and reports no UID."""
    server = plain(without=frozenset({"UIDPLUS"}))
    with server.connect_writable() as writer:
        result = writer.append("INBOX", PLAIN, internal_date=WHEN)
        assert (result.uidvalidity, result.uid) == (None, None)
        assert len(writer.search_all_uids() if writer.select("INBOX") else []) == 2


def test_gmail_labels_move_mail_between_views() -> None:
    """In Gmail mode, taking a label away takes the message out of that label's folder (D2)."""
    server = FakeImapServer(gmail=True)
    uid = server.add_message("INBOX", PLAIN, internal_date=WHEN, labels=["\\Inbox"])
    with server.connect_writable() as writer:
        writer.select("INBOX")
        writer.store_labels([uid], ["Receipts"], add=True)
        writer.store_labels([uid], ["\\Inbox"], add=False)
        assert writer.search_all_uids() == []  # Out of INBOX, which is the \\Inbox view.
        writer.select("Receipts")
        assert len(writer.search_all_uids()) == 1


def test_a_label_named_with_a_space_a_quote_and_an_accent_is_stored_as_gmail_stores_it() -> None:
    """A label is a name, not an atom, so it may hold a space, a quote or a character outside
    ASCII: the message gets it, and a label new to the server a folder of its own, which LIST
    names and which shows the message, as Gmail does (#232)."""
    server = FakeImapServer(gmail=True)
    server.add_message("INBOX", PLAIN, internal_date=WHEN, labels=["\\Inbox"])
    label = 'Suivi "café"'
    with server.connect_writable() as writer:
        writer.select("[Gmail]/All Mail")
        assert list(writer.store_labels([1], [label], add=True).modseqs) == [1]
        assert writer.fetch_flags([1])[0].gm_labels == {"\\Inbox", label}
        assert label in {folder.name for folder in writer.list_folders()}
        writer.select(label)
        assert len(writer.search_all_uids()) == 1


@pytest.mark.parametrize(
    "label",
    ["", "Follow" + chr(10) + "up", "Follow" + chr(0x2028) + "up"],
    ids=["empty", "a line break", "U+2028"],
)
def test_a_label_that_cant_be_sent_at_all_is_refused_as_the_adapter_refuses_it(label: str) -> None:
    """The fake checks a label as the real adapter does (``check_label()``): one that can't be
    sent at all raises before the store is recorded, and the message keeps its labels (#232)."""
    server = FakeImapServer(gmail=True)
    server.add_message("INBOX", PLAIN, internal_date=WHEN, labels=["\\Inbox"])
    with server.connect_writable() as writer:
        writer.select("[Gmail]/All Mail")
        with pytest.raises(ValueError, match="not a label a session can send"):
            writer.store_labels([1], ["Receipts", label], add=True)
        assert writer.fetch_flags([1])[0].gm_labels == {"\\Inbox"}
    assert server.calls.count("UID STORE") == 0


def test_a_gmail_move_to_trash_takes_it_out_of_every_label() -> None:
    """Gmail's delete is a move from All Mail to Trash, which no label's folder then shows."""
    server = FakeImapServer(gmail=True)
    uid = server.add_message("INBOX", PLAIN, internal_date=WHEN, labels=["\\Inbox", "Receipts"])
    with server.connect_writable() as writer:
        writer.select("INBOX")
        result = writer.move([uid], "[Gmail]/Trash")
        assert result.copied is not None
        for folder in ("INBOX", "Receipts", "[Gmail]/All Mail"):
            writer.select(folder)
            assert writer.search_all_uids() == []
        writer.select("[Gmail]/Trash")
        assert writer.search_all_uids() == [result.copied.uids[uid]]


def test_a_store_with_nothing_to_change_names_no_modseq() -> None:
    """Only a change draws a new mod-sequence, so a label or a flag a message has already, or
    one it hasn't got to take away, is reported for no UID, as RFC 7162 section 3.1.11 says a
    server should; what a Gmail label move reads (#176)."""
    server = FakeImapServer(gmail=True)
    server.add_message("INBOX", PLAIN, internal_date=WHEN, labels=["\\Inbox"])
    with server.connect_writable() as writer:
        writer.select("[Gmail]/All Mail")
        assert writer.store_labels([1], ["\\Inbox"], add=True).modseqs == {}
        assert writer.store_labels([1], ["Receipts"], add=False).modseqs == {}
        assert writer.store_flags([1], ["\\Flagged"], add=False).modseqs == {}
        assert list(writer.store_labels([1], ["Receipts"], add=True).modseqs) == [1]
        assert list(writer.store_flags([1], ["\\Flagged"], add=True).modseqs) == [1]


def test_a_server_that_sends_no_fetch_under_silent_still_changes_the_mail() -> None:
    """``silent_fetch=False`` stands for a server that sends no untagged FETCH for a .SILENT
    store, as RFC 7162 allows (#203): a store of flags or labels reports no MODSEQ, under
    CONDSTORE too, but the change is made, and a fetch shows it with a new MODSEQ."""
    server = FakeImapServer(silent_fetch=False)
    server.add_message("INBOX", note(1), internal_date=WHEN)
    with server.connect_writable() as writer:
        opened = writer.select("INBOX")
        assert "CONDSTORE" in writer.capabilities()
        assert opened.highest_modseq is not None
        assert writer.store_flags([1], ["\\Seen"], add=True).modseqs == {}
        (row,) = writer.fetch_flags([1])
        assert row.flags == {"\\Seen"}
        assert row.modseq is not None and row.modseq > opened.highest_modseq
    gmail = FakeImapServer(gmail=True)
    gmail.add_message("INBOX", PLAIN, internal_date=WHEN, labels=["\\Inbox"])
    gmail.silent_fetch = False  # It can change between calls, as a test needs.
    with gmail.connect_writable() as writer:
        writer.select("[Gmail]/All Mail")
        assert writer.store_labels([1], ["Receipts"], add=True).modseqs == {}
        assert writer.fetch_flags([1])[0].gm_labels == {"\\Inbox", "Receipts"}
        gmail.silent_fetch = True
        assert list(writer.store_flags([1], ["\\Flagged"], add=True).modseqs) == [1]


def test_a_flag_change_in_gmail_mode_moves_the_starred_view() -> None:
    """Flagging a Gmail message puts it in the Starred folder, as Gmail's view of \\Flagged."""
    server = FakeImapServer(gmail=True)
    uid = server.add_message("INBOX", PLAIN, internal_date=WHEN, labels=["\\Inbox"])
    with server.connect_writable() as writer:
        writer.select("INBOX")
        writer.store_flags([uid], ["\\Flagged"], add=True)
        writer.select("[Gmail]/Starred")
        assert len(writer.search_all_uids()) == 1


@pytest.mark.parametrize("method", sorted(WRITE_CALLS))
def test_a_failure_can_be_injected_at_any_write(method: str) -> None:
    """A scripted failure raises once; with a command error, the session carries on."""
    server = plain()
    writer = server.connect_writable()
    writer.select("INBOX")
    server.calls.clear()
    server.fail(method, error=ImapCommandError)
    with pytest.raises(ImapCommandError, match=f"injected failure in {method}"):
        WRITE_CALLS[method](writer)
    WRITE_CALLS[method](writer)  # The session is still usable, and the folder still open.
    assert server.calls.count(method) >= 2


def test_a_dropped_connection_ends_a_write() -> None:
    """A connection error ends the session, as it does for a read."""
    server = plain()
    writer = server.connect_writable()
    writer.select("INBOX")
    server.fail("store_flags", error=ImapConnectionError)
    with pytest.raises(ImapConnectionError):
        writer.store_flags([1], ["\\Seen"], add=True)
    with pytest.raises(ImapConnectionError):
        writer.select("INBOX")


def test_a_write_before_a_call_sees_another_clients_change() -> None:
    """before() runs just before a write, as another client changing the mail would."""
    server = plain()
    writer = server.connect_writable()
    writer.select("INBOX")
    server.before("store_flags", lambda: server.expunge("INBOX", [1]))
    # The message went while the store was on its way, so it stores nothing and says nothing.
    assert writer.store_flags([1], ["\\Seen"], add=True).modseqs == {}
