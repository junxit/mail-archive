"""Sync against the fake server: the header cache, folder by folder, and complete sweeps.

The partial-sweep tests come first. Completeness is a safety input: only a complete account
sweep may make a message "only copy" (decisions D9, invariant 3), so every way a sweep can fall
short must leave the account's sweep unmarked.
"""

import dataclasses
import errno
import fcntl
import json
import logging
import sqlite3
import subprocess
import sys
import textwrap
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from mail_archive.core.db import CACHE, connect, transaction
from mail_archive.core.identity import message_identity
from mail_archive.core.imap import ImapCommandError, ImapSession, parse_header_fields
from mail_archive.core.models import (
    FlagRow,
    FolderInfo,
    FolderStatus,
    HeaderRow,
    IdentityRow,
    SelectInfo,
)
from mail_archive.core.sync import (
    FULL_FLAGS_INTERVAL,
    HEADER_RETRY_INTERVAL,
    MAX_SWEEP_ROUNDS,
    MINIMAL_FETCH,
    AccountResult,
    FolderFinished,
    FolderStarted,
    HeadersFetched,
    HeadersFetchedAgain,
    SyncAlreadyRunning,
    SyncEvent,
    account_lock,
    sync_account,
)
from mail_archive.core.vault import message_id_of, vault_identity
from mail_archive.demo.fake_server import FakeImapServer, FakeImapSession
from tests.core.test_conversations import cached_before
from tests.messages import INVOICE, NEWSLETTER, PLAIN, TWO_IDS, crlf, note

ACCOUNT = "work"
WHEN = datetime(2026, 9, 24, 7, 30, tzinfo=UTC)
INVOICE_ID = "<invoice-0917@larkspur.example>"
PLAIN_ID = "<lunch-friday@example.com>"


class Clock:
    """A clock that tests move by hand."""

    def __init__(self) -> None:
        """Start at a fixed time."""
        self.now = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        """Tell the time.

        Returns:
            The current fake time.
        """
        return self.now

    def advance(self, delta: timedelta) -> None:
        """Move the clock on.

        Args:
            delta: How far.
        """
        self.now += delta


class Doctored:
    """A fake session with some of its answers changed, for what the fake server can't do.

    Every call the doctored methods don't cover goes to the real fake session.
    """

    def __init__(
        self,
        session: FakeImapSession,
        *,
        hide: Iterable[str] = (),
        folders: Callable[[list[FolderInfo]], list[FolderInfo]] | None = None,
        uidvalidity: dict[str, int] | None = None,
        drop_rows: Iterable[int] = (),
        drop_identities: Iterable[int] = (),
        search: Callable[[list[int]], list[int]] | None = None,
        rows: Callable[[HeaderRow], HeaderRow] | None = None,
        identities: Callable[[IdentityRow], IdentityRow] | None = None,
        changed_since: Callable[[list[FlagRow]], list[FlagRow]] | None = None,
    ) -> None:
        """Wrap a session.

        Args:
            session: The fake session.
            hide: Folders that LIST leaves out.
            folders: Rewrites what LIST returns, after ``hide``.
            uidvalidity: A UIDVALIDITY for STATUS and EXAMINE to report, by folder, instead of
                the folder's own.
            drop_rows: UIDs whose header rows can't be read, as the adapter leaves them out.
            drop_identities: UIDs whose identity rows, from the minimal fetch, can't be read
                either.
            search: Rewrites what ``UID SEARCH ALL`` returns.
            rows: Rewrites each header row.
            identities: Rewrites each identity row.
            changed_since: Rewrites what a ``CHANGEDSINCE`` fetch returns.
        """
        self._session = session
        self._hide = set(hide)
        self._folders = folders
        self._uidvalidity = dict(uidvalidity or {})
        self._drop = set(drop_rows)
        self._drop_identities = set(drop_identities)
        self._search = search
        self._rows = rows
        self._identities = identities
        self._changed_since = changed_since

    def __getattr__(self, name: str) -> object:
        """Pass any other call to the fake session.

        Args:
            name: The attribute.

        Returns:
            The fake session's attribute.
        """
        return getattr(self._session, name)

    def __enter__(self) -> Doctored:
        """Use the session in a ``with`` block, as the real ones are.

        Returns:
            This session.
        """
        return self

    def __exit__(self, *exc_info: object) -> None:
        """Log the fake session out.

        Args:
            *exc_info: The exception that ended the block, if any.
        """
        self._session.__exit__(None, None, None)

    def list_folders(self) -> list[FolderInfo]:
        """List the folders, without the hidden ones, then rewrite the list.

        Returns:
            The folders.
        """
        listed = [f for f in self._session.list_folders() if f.name not in self._hide]
        return listed if self._folders is None else self._folders(listed)

    def status(self, folder: str) -> FolderStatus:
        """Read a folder's STATUS, with the UIDVALIDITY it is to report.

        Args:
            folder: The folder.

        Returns:
            The counters.
        """
        status = self._session.status(folder)
        if folder not in self._uidvalidity:
            return status
        return dataclasses.replace(status, uidvalidity=self._uidvalidity[folder])

    def examine(self, folder: str) -> SelectInfo:
        """Open a folder, reporting the UIDVALIDITY it is to report.

        Args:
            folder: The folder.

        Returns:
            What the server says about it.
        """
        select = self._session.examine(folder)
        if folder not in self._uidvalidity:
            return select
        return dataclasses.replace(select, uidvalidity=self._uidvalidity[folder])

    def search_all_uids(self) -> list[int]:
        """Search, then rewrite the answer.

        Returns:
            The UIDs.
        """
        uids = self._session.search_all_uids()
        return uids if self._search is None else self._search(uids)

    def fetch_headers(self, uids: Iterable[int]) -> list[HeaderRow]:
        """Fetch header rows, dropping and rewriting some.

        Args:
            uids: The UIDs.

        Returns:
            The rows.
        """
        rows = [row for row in self._session.fetch_headers(uids) if row.uid not in self._drop]
        return rows if self._rows is None else [self._rows(row) for row in rows]

    def fetch_identities(self, uids: Iterable[int]) -> list[IdentityRow]:
        """Fetch identity rows, dropping and rewriting some.

        Args:
            uids: The UIDs.

        Returns:
            The rows.
        """
        rows = [
            row
            for row in self._session.fetch_identities(uids)
            if row.uid not in self._drop_identities
        ]
        return rows if self._identities is None else [self._identities(row) for row in rows]

    def fetch_changed_since(self, modseq: int) -> list[FlagRow]:
        """Fetch the flags that changed, then rewrite the answer.

        Args:
            modseq: The mod-sequence.

        Returns:
            The flag rows.
        """
        rows = self._session.fetch_changed_since(modseq)
        return rows if self._changed_since is None else self._changed_since(rows)


@pytest.fixture
def cache(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """An empty header cache.

    Yields:
        Its connection.
    """
    connection = connect(tmp_path / "cache.db", CACHE)
    yield connection
    connection.close()


@pytest.fixture
def clock() -> Clock:
    """A clock for the sync.

    Returns:
        The clock.
    """
    return Clock()


def plain_server(**options: object) -> FakeImapServer:
    """A plain IMAP server: INBOX, Archive, Sent, Junk and Trash, in that LIST order.

    Args:
        **options: Passed to :class:`FakeImapServer`, such as ``without``.

    Returns:
        The server, with no mail yet.
    """
    server = FakeImapServer(**options)
    server.add_folder("Archive")
    server.add_folder("Sent", special_use="\\Sent")
    server.add_folder("Junk", special_use="\\Junk")
    server.add_folder("Trash", special_use="\\Trash")
    return server


def run(
    server: FakeImapServer,
    cache: sqlite3.Connection,
    clock: Clock,
    *,
    doctor: Callable[[FakeImapSession], ImapSession] | None = None,
    **options: object,
) -> AccountResult:
    """Sync the account once, in a session of its own.

    Args:
        server: The server.
        cache: The cache.
        clock: The clock.
        doctor: Wraps the session, to change some of its answers.
        **options: Passed to :func:`sync_account`.

    Returns:
        What the sync reports.
    """
    with server.connect() as session:
        used = session if doctor is None else doctor(session)
        return sync_account(used, cache, ACCOUNT, clock=clock, **options)


def query(cache: sqlite3.Connection, sql: str, *args: object) -> list[sqlite3.Row]:
    """Run a query, with rows readable by column name.

    Args:
        cache: The cache.
        sql: The query.
        *args: Its parameters.

    Returns:
        The rows.
    """
    cursor = cache.cursor()
    cursor.row_factory = sqlite3.Row
    return cursor.execute(sql, args).fetchall()


def folder_row(cache: sqlite3.Connection, name: str) -> sqlite3.Row:
    """Read a folder's row.

    Args:
        cache: The cache.
        name: The folder.

    Returns:
        The row.
    """
    (row,) = query(cache, "SELECT * FROM folders WHERE account = ? AND name = ?", ACCOUNT, name)
    return row


def messages(cache: sqlite3.Connection, folder: str, *, present: bool = True) -> list[sqlite3.Row]:
    """Read a folder's message rows, by UID.

    Args:
        cache: The cache.
        folder: The folder.
        present: Only the messages present on the server, or only those that aren't.

    Returns:
        The rows.
    """
    return query(
        cache,
        "SELECT m.* FROM server_messages m JOIN folders f ON f.id = m.folder_id "
        "WHERE f.account = ? AND f.name = ? AND m.present = ? ORDER BY m.uid",
        ACCOUNT,
        folder,
        int(present),
    )


def uids(cache: sqlite3.Connection, folder: str) -> list[int]:
    """List the UIDs present in a folder, by the cache.

    Args:
        cache: The cache.
        folder: The folder.

    Returns:
        The UIDs, ascending.
    """
    return [row["uid"] for row in messages(cache, folder)]


def account_sweep(cache: sqlite3.Connection) -> int | None:
    """Read when the account's last complete sweep finished, whatever happened since.

    Args:
        cache: The cache.

    Returns:
        The Unix time, or None if there has been none.
    """
    (row,) = query(cache, "SELECT last_complete_sweep FROM accounts WHERE id = ?", ACCOUNT)
    return row["last_complete_sweep"]


def complete_sweep(cache: sqlite3.Connection) -> int | None:
    """Read when the account was last swept, if the cache still reads as that sweep left it.

    This is the rule "only copy" (#6) reads: a sweep stands until a run that doesn't complete
    marks some message no longer present.

    Args:
        cache: The cache.

    Returns:
        The Unix time, or None if the cache can't be read as completely swept.
    """
    (row,) = query(cache, "SELECT last_complete_sweep, dirty FROM accounts WHERE id = ?", ACCOUNT)
    return None if row["dirty"] else row["last_complete_sweep"]


def present_in(cache: sqlite3.Connection, message_id: str) -> list[str]:
    """Find the folders where the cache has a message present.

    Args:
        cache: The cache.
        message_id: The message's normalized Message-ID.

    Returns:
        The folders' names, sorted.
    """
    rows = query(
        cache,
        "SELECT f.name FROM server_messages m JOIN folders f ON f.id = m.folder_id "
        "WHERE m.message_id = ? AND m.present = 1 ORDER BY f.name",
        message_id,
    )
    return [row["name"] for row in rows]


def move(server: FakeImapServer, source: str, uid: int, target: str, raw: bytes) -> None:
    """Move a message as another client would: a copy into the target, then an expunge.

    Args:
        server: The server.
        source: The folder the message is in.
        uid: Its UID there.
        target: The folder it moves to.
        raw: Its bytes.
    """
    server.add_message(target, raw, internal_date=WHEN)
    server.expunge(source, [uid])


def stamp(clock: Clock) -> int:
    """The clock's time, as the cache stores times.

    Args:
        clock: The clock.

    Returns:
        Unix seconds.
    """
    return int(clock().timestamp())


def failed(result: AccountResult) -> set[str]:
    """Name the folders that failed.

    Args:
        result: A sync's result.

    Returns:
        Their names.
    """
    return {folder.folder for folder in result.folders if folder.error is not None}


def interrupt() -> None:
    """Stand in for Ctrl-C.

    Raises:
        KeyboardInterrupt: Always.
    """
    raise KeyboardInterrupt


#: An unpaired surrogate, which UTF-8, and so SQLite, has no form for. Made from its code point,
#: so none sits in this file.
LONE_SURROGATE = chr(0xD800)


def unstorable_subject(uid: int) -> Callable[[HeaderRow], HeaderRow]:
    """Make a rewrite that gives one message's header row a subject that can't be stored.

    Args:
        uid: The message's UID.

    Returns:
        The rewrite, for Doctored's ``rows``.
    """

    def rewrite(row: HeaderRow) -> HeaderRow:
        if row.uid != uid:
            return row
        envelope = dataclasses.replace(row.envelope, subject=f"Invoice {LONE_SURROGATE}")
        return dataclasses.replace(row, envelope=envelope)

    return rewrite


# --- Partial sweeps: none of these may complete the account's sweep -------------------------


def test_a_failed_folder_is_never_marked_complete(cache: sqlite3.Connection, clock: Clock) -> None:
    """A folder that fails stays stale, unswept, and keeps the account's sweep unmarked."""
    server = plain_server()
    server.add_message("INBOX", note(1), internal_date=WHEN)
    server.add_message("Archive", note(2), internal_date=WHEN)
    server.fail("fetch_headers", folder="Archive", error=ImapCommandError)

    result = run(server, cache, clock)

    assert failed(result) == {"Archive"}
    assert not result.swept
    assert result.incomplete is not None
    assert folder_row(cache, "Archive")["last_complete_sweep"] is None
    assert folder_row(cache, "Archive")["stale"] == 1
    assert folder_row(cache, "INBOX")["last_complete_sweep"] == stamp(clock)
    assert folder_row(cache, "INBOX")["stale"] == 0
    assert account_sweep(cache) is None


def test_a_failure_after_mail_left_a_folder_leaves_the_account_unswept(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """Mail that moved into a folder that then fails is in no folder, so the last sweep lapses.

    The message leaves Archive, which syncs and marks it gone, for Trash, whose STATUS fails.
    Were the earlier sweep to stand, the message would look like the only copy. Its time is
    kept, neither moved forward nor cleared, but the account no longer reads as swept.
    """
    server = plain_server()
    uid = server.add_message("Archive", INVOICE, internal_date=WHEN)
    assert run(server, cache, clock).swept
    swept_at = account_sweep(cache)
    clock.advance(timedelta(minutes=5))
    move(server, "Archive", uid, "Trash", INVOICE)
    server.fail("status", folder="Trash", error=ImapCommandError)

    result = run(server, cache, clock)

    assert failed(result) == {"Trash"}
    assert not result.swept
    assert present_in(cache, INVOICE_ID) == []
    assert account_sweep(cache) == swept_at
    assert complete_sweep(cache) is None
    assert folder_row(cache, "Trash")["stale"] == 1

    assert run(server, cache, clock).swept
    assert complete_sweep(cache) == stamp(clock)
    assert present_in(cache, INVOICE_ID) == ["Trash"]


def test_a_failure_that_marks_nothing_gone_leaves_the_last_sweep_standing(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A failed sync that only adds mail can't make a message look gone, so the sweep stands."""
    server = plain_server()
    server.add_message("Trash", note(1), internal_date=WHEN)
    assert run(server, cache, clock).swept
    swept_at = account_sweep(cache)
    clock.advance(timedelta(minutes=5))
    server.add_message("INBOX", note(2), internal_date=WHEN)
    server.fail("status", folder="Trash", error=ImapCommandError)

    result = run(server, cache, clock)

    assert failed(result) == {"Trash"}
    assert not result.swept
    assert uids(cache, "INBOX") == [1]
    assert complete_sweep(cache) == swept_at


def test_ctrl_c_after_mail_left_a_folder_leaves_the_account_unswept(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """Ctrl-C between folders, after one of them marked mail gone, lets the last sweep lapse.

    Nothing else in the cache shows that a sync stopped partway: Ctrl-C comes at Sent's STATUS,
    so no folder is stale, and within the same second every folder's time is the account's.
    """
    server = plain_server()
    uid = server.add_message("Archive", INVOICE, internal_date=WHEN)
    assert run(server, cache, clock).swept
    move(server, "Archive", uid, "Trash", INVOICE)
    server.before("status", interrupt, folder="Sent")

    with pytest.raises(KeyboardInterrupt):
        run(server, cache, clock)

    assert present_in(cache, INVOICE_ID) == []
    assert complete_sweep(cache) is None

    assert run(server, cache, clock).swept
    assert complete_sweep(cache) == stamp(clock)
    assert present_in(cache, INVOICE_ID) == ["Trash"]


def test_gmail_hiding_all_mail_after_a_sweep_leaves_the_account_unswept(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """Without All Mail every Gmail message is in no folder, so the last sweep must lapse."""
    server = FakeImapServer(gmail=True)
    server.add_message("INBOX", PLAIN, internal_date=WHEN)
    assert run(server, cache, clock).swept

    result = run(server, cache, clock, doctor=lambda s: Doctored(s, hide={"[Gmail]/All Mail"}))

    assert result.error is not None
    assert present_in(cache, PLAIN_ID) == []
    assert complete_sweep(cache) is None

    assert run(server, cache, clock).swept
    assert present_in(cache, PLAIN_ID) == ["[Gmail]/All Mail"]


def test_gmail_hiding_trash_after_a_sweep_leaves_the_account_unswept(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """Mail in Trash still counts as on the server, so hiding Trash lets the last sweep lapse."""
    server = FakeImapServer(gmail=True)
    server.add_message("[Gmail]/Trash", PLAIN, internal_date=WHEN)
    assert run(server, cache, clock).swept

    result = run(server, cache, clock, doctor=lambda s: Doctored(s, hide={"[Gmail]/Trash"}))

    assert not failed(result)
    assert not result.swept
    assert present_in(cache, PLAIN_ID) == []
    assert complete_sweep(cache) is None

    assert run(server, cache, clock).swept
    assert present_in(cache, PLAIN_ID) == ["[Gmail]/Trash"]


def test_a_failure_mid_folder_keeps_the_batches_already_written(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """Batches written before a failure stay; the folder stays incomplete; a rerun finishes it."""
    server = plain_server()
    for number in range(7):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    server.fail("fetch_headers", folder="INBOX", nth=2, error=ImapCommandError)

    result = run(server, cache, clock, batch_size=3)

    assert failed(result) == {"INBOX"}
    assert uids(cache, "INBOX") == [1, 2, 3]
    assert folder_row(cache, "INBOX")["last_complete_sweep"] is None
    assert account_sweep(cache) is None

    again = run(server, cache, clock, batch_size=3)

    assert again.swept
    assert uids(cache, "INBOX") == [1, 2, 3, 4, 5, 6, 7]
    assert len(query(cache, "SELECT * FROM server_messages")) == 7


def test_a_dropped_connection_ends_the_sweep(cache: sqlite3.Connection, clock: Clock) -> None:
    """A connection that drops mid-sweep stops it there, and the sweep isn't complete."""
    server = plain_server()
    server.add_message("Junk", note(1), internal_date=WHEN)
    server.fail("status", folder="Sent")  # A dropped connection, by default.

    result = run(server, cache, clock)

    assert result.error is not None
    assert not result.swept
    assert failed(result) == {"Sent"}
    assert folder_row(cache, "Sent")["stale"] == 1
    assert folder_row(cache, "Junk")["last_complete_sweep"] is None  # Never reached.
    assert account_sweep(cache) is None


def test_a_failed_list_marks_nothing(cache: sqlite3.Connection, clock: Clock) -> None:
    """Without the folder list there is no sweep at all."""
    server = plain_server()
    server.fail("list_folders", error=ImapCommandError)

    result = run(server, cache, clock)

    assert result.error is not None
    assert not result.swept
    assert server.calls.count("STATUS") == 0
    assert account_sweep(cache) is None


def test_syncing_one_folder_never_completes_the_account_sweep(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """Even on a server with only INBOX, syncing that one folder isn't an account sweep."""
    server = FakeImapServer()
    server.add_message("INBOX", note(1), internal_date=WHEN)

    result = run(server, cache, clock, folder="INBOX")

    assert not failed(result)
    assert not result.swept
    assert uids(cache, "INBOX") == [1]
    assert folder_row(cache, "INBOX")["last_complete_sweep"] == stamp(clock)
    assert account_sweep(cache) is None


def test_syncing_one_folder_after_mail_left_it_leaves_the_account_unswept(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A sync of one folder can't see where mail it finds gone went, so the last sweep lapses.

    One that finds nothing gone leaves the sweep standing: the cache still holds all it found.
    """
    server = plain_server()
    uid = server.add_message("Archive", INVOICE, internal_date=WHEN)
    assert run(server, cache, clock).swept
    swept_at = account_sweep(cache)
    clock.advance(timedelta(minutes=5))
    server.add_message("Archive", PLAIN, internal_date=WHEN)

    assert not run(server, cache, clock, folder="Archive").swept
    assert complete_sweep(cache) == swept_at

    move(server, "Archive", uid, "INBOX", INVOICE)

    assert not run(server, cache, clock, folder="Archive").swept
    assert present_in(cache, INVOICE_ID) == []
    assert account_sweep(cache) == swept_at
    assert complete_sweep(cache) is None

    assert run(server, cache, clock).swept
    assert present_in(cache, INVOICE_ID) == ["INBOX"]


def test_an_interrupted_sweep_leaves_the_cache_consistent(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """Ctrl-C mid-sweep rolls back the batch in hand; a rerun finishes without duplicates."""
    server = plain_server()
    for number in range(5):
        server.add_message("Archive", note(number), internal_date=WHEN)
    server.before("fetch_headers", interrupt, folder="Archive", nth=2)

    with pytest.raises(KeyboardInterrupt):
        run(server, cache, clock, batch_size=2)

    assert cache.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert not cache.in_transaction
    assert uids(cache, "Archive") == [1, 2]
    assert folder_row(cache, "Archive")["stale"] == 1
    assert folder_row(cache, "Archive")["last_complete_sweep"] is None
    assert account_sweep(cache) is None

    assert run(server, cache, clock, batch_size=2).swept
    assert uids(cache, "Archive") == [1, 2, 3, 4, 5]
    assert len(query(cache, "SELECT * FROM server_messages")) == 5


def test_a_message_the_minimal_fetch_cant_read_keeps_the_folder_incomplete(
    cache: sqlite3.Connection, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """A message whose header row can't be read, nor its identity, is unknown, never absent.

    The rest of the folder is cached. The folder fails, saying how many such messages there are,
    and the log says which, so no sweep completes, this time or the next.
    """
    server = plain_server()
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)

    def doctor(session: FakeImapSession) -> Doctored:
        return Doctored(session, drop_rows={2}, drop_identities={2})

    with caplog.at_level(logging.WARNING, logger="mail_archive"):
        result = run(server, cache, clock, doctor=doctor)

    (inbox,) = [folder for folder in result.folders if folder.folder == "INBOX"]
    assert inbox.error == (
        "1 message couldn't be read, not even enough to identify it; the log says which"
    )
    assert "UID 2 of INBOX" in caplog.text
    assert not result.swept
    assert result.incomplete is not None
    assert uids(cache, "INBOX") == [1, 3]
    assert folder_row(cache, "INBOX")["stale"] == 1
    assert folder_row(cache, "INBOX")["last_complete_sweep"] is None
    assert account_sweep(cache) is None

    assert not run(server, cache, clock, doctor=doctor).swept
    assert account_sweep(cache) is None


def vault_copy_identity(server: FakeImapServer, folder: str, uid: int) -> tuple[str | None, ...]:
    """Work out a message's Message-ID and identity as the vault does, from BODY.PEEK[].

    Args:
        server: The server.
        folder: The message's folder.
        uid: Its UID there.

    Returns:
        Its Message-ID, as ``message_id_of()`` reads it, and its identity, as
        ``vault_identity()`` gives it off Gmail.
    """
    with server.connect() as session:
        session.examine(folder)
        (copy,) = session.fetch_messages([uid])
    message_id = message_id_of(copy.data)
    return message_id, vault_identity(None, message_id, copy.size)


def test_a_message_with_two_message_ids_gets_a_minimal_row_with_its_vault_identity(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A message with two Message-ID fields whose header row can't be read gets a minimal row.

    Its identity is the one the vault gives its copy, from its first field, and so is its
    header row's in another folder, though this server's ENVELOPE reports the last, as
    Dovecot's does. Its folder completes, and so does the account's sweep.
    """
    server = plain_server(envelope_message_id="last")
    server.add_message("Archive", TWO_IDS, internal_date=WHEN)
    server.add_message("INBOX", note(1), internal_date=WHEN)
    uid = server.add_message("INBOX", TWO_IDS, internal_date=WHEN)

    result = run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={uid}))

    assert result.swept
    assert not failed(result)
    (inbox,) = [folder for folder in result.folders if folder.folder == "INBOX"]
    assert (inbox.new, inbox.unreadable) == (2, 1)
    (readable,) = messages(cache, "Archive")
    minimal = messages(cache, "INBOX")[-1]
    assert (readable["unreadable_headers"], minimal["unreadable_headers"]) == (0, 1)
    first = "<first-of-two@example.com>"
    expected = (first, message_identity(gm_msgid=None, message_id=first, size=len(TWO_IDS)))
    assert vault_copy_identity(server, "INBOX", uid) == expected
    assert (minimal["message_id"], minimal["identity"]) == expected
    assert (readable["message_id"], readable["identity"]) == expected
    assert folder_row(cache, "INBOX")["stale"] == 0
    assert complete_sweep(cache) == stamp(clock)


def test_a_refused_minimal_fetch_keeps_the_folder_incomplete(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A server that refuses the minimal fetch leaves those messages unknown, and its folder failed.

    The refusal costs only those messages: the rest of the batch, and of the folder, is cached.
    """
    server = plain_server()
    for number in range(5):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    server.fail("fetch_identities", folder="INBOX", error=ImapCommandError)

    result = run(server, cache, clock, batch_size=3, doctor=lambda s: Doctored(s, drop_rows={2}))

    assert failed(result) == {"INBOX"}
    assert not result.swept
    assert uids(cache, "INBOX") == [1, 3, 4, 5]
    assert folder_row(cache, "INBOX")["stale"] == 1
    assert account_sweep(cache) is None


def test_a_dropped_connection_in_the_minimal_fetch_ends_the_sweep(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A connection that drops during the minimal fetch stops the sync, as it would anywhere."""
    server = plain_server()
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    server.fail("fetch_identities", folder="INBOX")  # A dropped connection, by default.

    result = run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2}))

    assert result.error is not None
    assert failed(result) == {"INBOX"}
    assert not result.swept
    assert 2 not in uids(cache, "INBOX")
    assert folder_row(cache, "INBOX")["stale"] == 1
    assert account_sweep(cache) is None


def test_mail_that_moved_where_it_cant_be_read_leaves_the_account_unswept(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A message gone from one folder, and unreadable in the one it moved to, is in no folder.

    So the last sweep lapses. Once the minimal fetch can read it, the message is present again,
    by its identity, and the sweep completes.
    """
    server = plain_server()
    uid = server.add_message("Archive", INVOICE, internal_date=WHEN)
    assert run(server, cache, clock).swept
    move(server, "Archive", uid, "INBOX", INVOICE)  # UID 1 in INBOX, which was empty.

    result = run(
        server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={1}, drop_identities={1})
    )

    assert failed(result) == {"INBOX"}
    assert present_in(cache, INVOICE_ID) == []
    assert complete_sweep(cache) is None

    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={1})).swept
    assert present_in(cache, INVOICE_ID) == ["INBOX"]
    assert complete_sweep(cache) == stamp(clock)


def test_a_message_expunged_mid_fetch_is_not_unreadable(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A UID missing from a fetch because another client expunged it is just gone."""
    server = plain_server()
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    server.before("fetch_headers", lambda: server.expunge("INBOX", [2]), folder="INBOX")

    result = run(server, cache, clock)

    assert not failed(result)
    assert result.swept
    assert uids(cache, "INBOX") == [1, 3]


def test_mail_moved_during_a_sweep_is_found_before_the_sweep_completes(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A message moved into a folder already checked is found by another round of STATUS.

    INBOX is checked before Archive. The move happens between the two, so this round finds the
    message in neither folder. Without another round, the sweep would call it gone.
    """
    server = plain_server()
    uid = server.add_message("Archive", INVOICE, internal_date=WHEN)
    assert run(server, cache, clock).swept

    def move() -> None:
        server.expunge("Archive", [uid])
        server.add_message("INBOX", INVOICE, internal_date=WHEN)

    server.before("status", move, folder="Archive")
    server.calls.clear()

    result = run(server, cache, clock)

    assert result.swept
    assert uids(cache, "Archive") == []
    assert [row["message_id"] for row in messages(cache, "INBOX")] == [
        "<invoice-0917@larkspur.example>"
    ]
    assert server.calls.count("LIST") == 3  # The sweep, then two rounds that check it.


def test_mail_that_keeps_moving_leaves_the_sweep_incomplete(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """When every round finds new movement, the sweep gives up rather than guess."""
    server = plain_server()
    assert run(server, cache, clock).swept
    swept_at = account_sweep(cache)
    for round_number in range(1, MAX_SWEEP_ROUNDS + 1):
        message = note(100 + round_number)
        server.before(
            "status",
            lambda message=message: server.add_message("INBOX", message, internal_date=WHEN),
            folder="INBOX",
            nth=round_number,
        )
    clock.advance(timedelta(minutes=5))

    result = run(server, cache, clock)

    assert not failed(result)
    assert not result.swept
    assert result.incomplete is not None
    assert account_sweep(cache) == swept_at
    assert len(uids(cache, "INBOX")) == MAX_SWEEP_ROUNDS  # What it saw is still cached.


def test_a_server_whose_search_contradicts_its_status_never_completes(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A folder STATUS says holds mail, but whose search finds none, is never taken as empty."""
    server = plain_server()
    server.add_message("Archive", note(1), internal_date=WHEN)
    assert run(server, cache, clock).swept
    swept_at = account_sweep(cache)
    server.add_message("Archive", note(2), internal_date=WHEN)
    clock.advance(timedelta(minutes=5))

    result = run(server, cache, clock, doctor=lambda s: Doctored(s, search=lambda found: []))

    assert not result.swept
    assert account_sweep(cache) == swept_at
    assert complete_sweep(cache) is None  # Its message was marked gone.


def test_two_folders_listed_under_one_name_never_complete(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """Two folders whose names decode alike can't be told apart, so one's mail goes unsynced.

    The adapter lists both, as ``&2AA-`` and ``&-2AA-`` would be; sync can read only one.
    """
    server = plain_server()
    server.add_message("Archive", note(1), internal_date=WHEN)

    def twice(listed: list[FolderInfo]) -> list[FolderInfo]:
        return [*listed, *(folder for folder in listed if folder.name == "Archive")]

    result = run(server, cache, clock, doctor=lambda s: Doctored(s, folders=twice))

    assert not failed(result)
    assert not result.swept
    assert result.incomplete is not None
    assert "'Archive'" in result.incomplete
    assert "rename one of them in another mail client" in result.incomplete
    assert account_sweep(cache) is None


def test_inbox_listed_in_two_spellings_never_completes(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """INBOX and "Inbox" both decode to INBOX, and only INBOX itself opens.

    On a server that keeps "Inbox" apart from INBOX, the mail in it would be found nowhere, so
    no sweep completes while both are listed, though INBOX syncs.
    """
    server = plain_server()
    server.add_message("INBOX", PLAIN, internal_date=WHEN)

    def twice(listed: list[FolderInfo]) -> list[FolderInfo]:
        return [*listed, *(folder for folder in listed if folder.name == "INBOX")]

    result = run(server, cache, clock, doctor=lambda s: Doctored(s, folders=twice))

    assert not failed(result)
    assert not result.swept
    assert result.incomplete is not None
    assert "INBOX itself syncs" in result.incomplete
    assert "rename that folder in another mail client" in result.incomplete
    assert present_in(cache, PLAIN_ID) == ["INBOX"]
    assert account_sweep(cache) is None


def test_a_repeated_name_that_is_never_swept_doesnt_stop_a_sweep(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A Gmail label or a \\Noselect folder holds no mail of its own, so a repeat costs nothing."""
    server = FakeImapServer(gmail=True)
    server.add_folder("Receipts")
    server.add_message("INBOX", PLAIN, labels={"Receipts"}, internal_date=WHEN)

    def twice(listed: list[FolderInfo]) -> list[FolderInfo]:
        repeated = [folder for folder in listed if folder.name in {"Receipts", "[Gmail]"}]
        return [*listed, *repeated]

    result = run(server, cache, clock, doctor=lambda s: Doctored(s, folders=twice))

    assert result.swept
    assert present_in(cache, PLAIN_ID) == ["[Gmail]/All Mail"]


def test_a_list_without_inbox_is_not_trusted(cache: sqlite3.Connection, clock: Clock) -> None:
    """Every server has INBOX, so a folder list without it can't vouch for a complete sweep."""
    server = plain_server()

    result = run(server, cache, clock, doctor=lambda s: Doctored(s, hide={"INBOX"}))

    assert not result.swept
    assert result.incomplete is not None
    assert "INBOX" in result.incomplete


@pytest.mark.parametrize(
    ("hidden", "named"), [("[Gmail]/Trash", "Trash"), ("[Gmail]/Spam", "Spam")]
)
def test_gmail_without_trash_or_spam_in_imap_never_completes(
    cache: sqlite3.Connection, clock: Clock, hidden: str, named: str
) -> None:
    """Gmail can hide Trash or Spam from IMAP; mail there would be unknown, so no sweep."""
    server = FakeImapServer(gmail=True)
    server.add_message("INBOX", PLAIN, internal_date=WHEN)

    result = run(server, cache, clock, doctor=lambda s: Doctored(s, hide={hidden}))

    assert not failed(result)
    assert not result.swept
    assert result.incomplete is not None
    assert named in result.incomplete
    assert account_sweep(cache) is None


@pytest.mark.parametrize(
    ("folder", "named"),
    [("INBOX", "All Mail"), ("[Gmail]/Trash", "Trash"), ("[Gmail]/Spam", "Spam")],
)
def test_a_gmail_folder_at_a_folder_size_limit_never_completes(
    cache: sqlite3.Connection, clock: Clock, folder: str, named: str
) -> None:
    """Gmail can show an IMAP folder only its newest 1,000, 2,000, 5,000 or 10,000 messages.

    STATUS and SEARCH agree with the cut, so older mail would look gone. A swept folder at
    exactly one of those counts may be cut short, so the sweep doesn't complete, and says which.
    Trash counts as much as All Mail: mail there is still on the server.
    """
    server = FakeImapServer(gmail=True)
    for number in range(1_000):
        server.add_message(folder, note(number), internal_date=WHEN)

    result = run(server, cache, clock)

    assert not failed(result)
    assert not result.swept
    assert result.incomplete is not None
    assert f"Gmail's {named} (1,000 messages)" in result.incomplete
    assert "'Folder size limits'" in result.incomplete
    assert complete_sweep(cache) is None

    server.add_message(folder, note(1_000), internal_date=WHEN)
    assert run(server, cache, clock).swept


def test_gmail_without_all_mail_in_imap_syncs_nothing(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """Without All Mail there's nothing Gmail sync can read."""
    server = FakeImapServer(gmail=True)

    result = run(server, cache, clock, doctor=lambda s: Doctored(s, hide={"[Gmail]/All Mail"}))

    assert result.error is not None
    assert "All Mail" in result.error
    assert not result.swept
    assert server.calls.count("STATUS") == 0


def test_an_identity_too_big_to_store_costs_only_its_message(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A server's X-GM-MSGID too big for SQLite makes that message unreadable, not the sync crash.

    The minimal fetch gets the same X-GM-MSGID, and a minimal row whose own numbers can't be
    stored counts as the minimal fetch failing.
    """
    server = FakeImapServer(gmail=True)
    for number in range(2):
        server.add_message("INBOX", note(number), internal_date=WHEN)

    def huge(row: HeaderRow) -> HeaderRow:
        return dataclasses.replace(row, gm_msgid=2**64) if row.uid == 1 else row

    def huge_identity(row: IdentityRow) -> IdentityRow:
        return dataclasses.replace(row, gm_msgid=2**64) if row.uid == 1 else row

    result = run(
        server, cache, clock, doctor=lambda s: Doctored(s, rows=huge, identities=huge_identity)
    )

    assert failed(result) == {"[Gmail]/All Mail"}
    assert uids(cache, "[Gmail]/All Mail") == [2]
    assert not result.swept


def test_a_minimal_row_that_cant_be_stored_either_keeps_the_folder_incomplete(
    cache: sqlite3.Connection, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """A minimal row that can't be stored counts as the minimal fetch failing, for any reason.

    Here both rows of message 2 hold an unpaired surrogate, its subject and its Message-ID. It
    is unknown, never absent: its folder fails, the rest of the folder is cached, and no sweep
    completes. The log names its UID, and quotes neither.
    """
    server = plain_server()
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)

    def unstorable_id(row: IdentityRow) -> IdentityRow:
        if row.uid != 2:
            return row
        return dataclasses.replace(row, message_id=f"<{LONE_SURROGATE}@example.com>")

    def doctor(session: FakeImapSession) -> Doctored:
        return Doctored(session, rows=unstorable_subject(2), identities=unstorable_id)

    with caplog.at_level(logging.WARNING, logger="mail_archive"):
        result = run(server, cache, clock, doctor=doctor)

    assert failed(result) == {"INBOX"}
    assert not result.swept
    assert uids(cache, "INBOX") == [1, 3]
    assert folder_row(cache, "INBOX")["stale"] == 1
    assert account_sweep(cache) is None
    assert "UID 2 of INBOX: its header row can't be stored" in caplog.text
    assert "UID 2 of INBOX: its minimal row can't be stored either" in caplog.text
    assert LONE_SURROGATE not in caplog.text


# --- What a sync caches ---------------------------------------------------------------------


def test_a_first_sync_caches_every_message_with_its_headers(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """Each row holds the identity, flags, dates, addresses and header fields sync keeps."""
    server = plain_server()
    server.add_message("INBOX", NEWSLETTER, flags={"\\Seen", "$Forwarded"}, internal_date=WHEN)
    server.add_message("Archive", INVOICE, internal_date=WHEN + timedelta(hours=1))

    result = run(server, cache, clock)

    assert result.swept
    assert result.error is None
    assert account_sweep(cache) == stamp(clock)
    (newsletter,) = messages(cache, "INBOX")
    assert newsletter["uid"] == 1
    assert newsletter["message_id"] == "<menu-october@lea.example.net>"
    assert newsletter["identity"] == message_identity(
        gm_msgid=None, message_id="<menu-october@lea.example.net>", size=len(NEWSLETTER)
    )
    assert newsletter["size"] == len(NEWSLETTER)
    assert json.loads(newsletter["flags"]) == ["$Forwarded", "\\Seen"]
    assert newsletter["labels"] is None
    assert newsletter["internal_date"] == int(WHEN.timestamp())
    assert newsletter["date"] == int(datetime(2026, 9, 24, 9, 12, tzinfo=UTC).timestamp())
    assert newsletter["subject"] == "Café menu for October"
    assert newsletter["from_name"] == "Boulangerie Léa"
    assert newsletter["from_address"] == "news@lea.example.net"
    assert json.loads(newsletter["to_names"]) == ["Tobias Klein", "Moreau, Ines"]
    assert json.loads(newsletter["to_addresses"]) == ["tobias@example.org", "ines@example.com"]
    assert json.loads(newsletter["cc_names"]) == ["Renée Faure"]
    assert json.loads(newsletter["cc_addresses"]) == ["renee@example.net"]
    assert newsletter["in_reply_to"] == "<menu-september@lea.example.net>"
    assert newsletter["refs"] == ("<menu-august@lea.example.net> <menu-september@lea.example.net>")
    assert newsletter["list_unsubscribe"] == (
        "<mailto:leave@lea.example.net>, <https://lea.example.net/leave>"
    )
    assert newsletter["precedence"] == "bulk"
    assert newsletter["auto_submitted"] == "auto-generated"
    assert newsletter["has_attachment"] == 0
    (invoice,) = messages(cache, "Archive")
    assert invoice["has_attachment"] == 1
    assert json.loads(invoice["flags"]) == []
    assert json.loads(invoice["cc_names"]) == []

    folders = {row["name"]: row for row in query(cache, "SELECT * FROM folders")}
    assert set(folders) == {"INBOX", "Archive", "Sent", "Junk", "Trash"}
    assert folders["Trash"]["special_use"] == "\\Trash"
    assert folders["INBOX"]["delimiter"] == "/"
    assert all(row["swept"] and row["listed"] and not row["stale"] for row in folders.values())
    assert folders["INBOX"]["messages"] == 1
    assert folders["INBOX"]["uidnext"] == 2


def test_a_quiet_second_sync_costs_one_status_per_folder(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """With nothing changed, a sync sends LIST and one STATUS per folder, and fetches nothing."""
    server = plain_server()
    for number in range(4):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    server.add_message("Sent", PLAIN, internal_date=WHEN)
    assert run(server, cache, clock).swept
    server.calls.clear()
    clock.advance(timedelta(minutes=5))

    result = run(server, cache, clock)

    assert result.swept
    assert account_sweep(cache) == stamp(clock)
    assert all(folder.unchanged for folder in result.folders)
    assert server.calls.count("STATUS") == 5
    assert {call.folder for call in server.calls.matching("STATUS")} == {
        "INBOX",
        "Archive",
        "Sent",
        "Junk",
        "Trash",
    }
    assert server.calls.count("UID FETCH") == 0
    assert server.calls.count("EXAMINE") == 0
    assert server.calls.count("UID SEARCH") == 0
    assert server.calls.count("LIST") == 1


def test_mail_with_two_message_ids_costs_no_command_more(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """The first Message-ID field comes with the header fetch that sync already sends.

    So on a server whose ENVELOPE reports the last of two fields, as Dovecot's does, the first
    sync fetches each folder's new mail in one header fetch, plus the minimal fetch for the
    message whose header row can't be read, as for any mail. Once nothing changes, a sync sends
    LIST, one STATUS per folder and LOGOUT, and nothing else, minimal row and all.
    """
    server = plain_server(envelope_message_id="last")
    server.add_message("INBOX", note(1), internal_date=WHEN)
    server.add_message("INBOX", TWO_IDS, internal_date=WHEN)
    server.add_message("Archive", TWO_IDS, internal_date=WHEN)
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2})).swept
    assert [(call.folder, call.uids) for call in server.calls.matching("fetch_headers")] == [
        ("INBOX", (1, 2)),
        ("Archive", (1,)),
    ]
    assert [call.uids for call in server.calls.matching("fetch_identities")] == [(2,)]
    server.calls.clear()
    clock.advance(timedelta(minutes=5))

    result = run(server, cache, clock)

    assert result.swept
    assert all(folder.unchanged for folder in result.folders)
    (inbox,) = [folder for folder in result.folders if folder.folder == "INBOX"]
    assert inbox.unreadable == 1
    sent = sorted(call.command for call in server.calls if call.command is not None)
    assert sent == ["LIST", "LOGOUT", *["STATUS"] * 5]


def test_new_mail_is_fetched_in_batches_written_one_transaction_each(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """1,100 new messages take three fetches of at most 500, and a handful of transactions."""
    server = plain_server()
    for number in range(1_100):
        server.add_message("Archive", note(number), internal_date=WHEN)
    commits: list[str] = []
    cache.set_trace_callback(lambda sql: commits.append(sql) if sql == "COMMIT" else None)

    result = run(server, cache, clock)

    cache.set_trace_callback(None)
    assert result.swept
    fetches = server.calls.matching("fetch_headers")
    assert [len(call.uids) for call in fetches] == [500, 500, 100]
    assert len(uids(cache, "Archive")) == 1_100
    # Per batch and per folder, never per message; threading commits per batch of rows too (#241).
    assert len(commits) < 50


def test_new_mail_between_syncs_is_added(cache: sqlite3.Connection, clock: Clock) -> None:
    """Mail delivered after a sync appears after the next one, fetched by explicit UID."""
    server = plain_server()
    server.add_message("INBOX", note(1), internal_date=WHEN)
    assert run(server, cache, clock).swept
    server.add_message("INBOX", note(2), internal_date=WHEN)
    server.add_message("INBOX", note(3), internal_date=WHEN)
    server.calls.clear()

    result = run(server, cache, clock)

    assert result.swept
    assert uids(cache, "INBOX") == [1, 2, 3]
    (inbox,) = [folder for folder in result.folders if folder.folder == "INBOX"]
    assert inbox.new == 2
    (fetch,) = server.calls.matching("fetch_headers")
    assert fetch.uids == (2, 3)


def test_new_mail_during_a_sync_is_found_by_the_next_round(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """Mail delivered after a folder's search is caught before the sweep is complete."""
    server = plain_server()
    server.add_message("INBOX", note(1), internal_date=WHEN)
    server.before(
        "fetch_headers",
        lambda: server.add_message("INBOX", note(2), internal_date=WHEN),
        folder="INBOX",
    )

    result = run(server, cache, clock)

    assert result.swept
    assert uids(cache, "INBOX") == [1, 2]


def test_flag_changes_with_condstore_come_from_changedsince(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """With CONDSTORE, a flag change costs one CHANGEDSINCE fetch from the last HIGHESTMODSEQ."""
    server = plain_server()
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    assert run(server, cache, clock).swept
    modseq = folder_row(cache, "INBOX")["highest_modseq"]
    server.set_flags("INBOX", 2, {"\\Seen", "\\Flagged"})
    server.calls.clear()

    result = run(server, cache, clock)

    assert result.swept
    (inbox,) = [folder for folder in result.folders if folder.folder == "INBOX"]
    assert inbox.changed == 1
    assert inbox.new == 0
    (changed,) = server.calls.matching("fetch_changed_since")
    assert changed.modseq == modseq
    assert server.calls.count("fetch_flags") == 0
    assert server.calls.count("fetch_headers") == 0
    assert server.calls.count("UID SEARCH") == 0  # Nothing arrived or left.
    assert [json.loads(row["flags"]) for row in messages(cache, "INBOX")] == [
        [],
        ["\\Flagged", "\\Seen"],
        [],
    ]


def test_flag_changes_without_condstore_wait_for_the_hourly_flags_fetch(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """Without CONDSTORE, STATUS can't see flag changes, so every flag is fetched each hour."""
    server = plain_server(without={"CONDSTORE"})
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    server.add_message("Sent", PLAIN, internal_date=WHEN)
    assert run(server, cache, clock).swept
    server.set_flags("INBOX", 1, {"\\Seen"})

    clock.advance(FULL_FLAGS_INTERVAL - timedelta(minutes=1))
    server.calls.clear()
    assert run(server, cache, clock).swept
    assert server.calls.count("UID FETCH") == 0
    assert json.loads(messages(cache, "INBOX")[0]["flags"]) == []

    clock.advance(timedelta(minutes=1))
    server.calls.clear()
    result = run(server, cache, clock)

    assert result.swept
    flag_fetches = server.calls.matching("fetch_flags")
    assert {call.folder for call in flag_fetches} == {"INBOX", "Sent"}  # The rest are empty.
    assert [call.uids for call in flag_fetches if call.folder == "INBOX"] == [(1, 2, 3)]
    assert server.calls.count("EXAMINE") == 2
    assert json.loads(messages(cache, "INBOX")[0]["flags"]) == ["\\Seen"]
    assert server.calls.count("fetch_changed_since") == 0

    server.calls.clear()
    assert run(server, cache, clock).swept
    assert server.calls.count("UID FETCH") == 0  # Not due again for an hour.


def test_new_mail_without_condstore_doesnt_bring_the_flags_fetch_forward(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """New mail is fetched at once; the other messages' flags still wait for the hour."""
    server = plain_server(without={"CONDSTORE"})
    server.add_message("INBOX", note(1), internal_date=WHEN)
    assert run(server, cache, clock).swept
    server.add_message("INBOX", note(2), internal_date=WHEN)
    server.calls.clear()

    assert run(server, cache, clock).swept

    assert server.calls.count("fetch_flags") == 0
    assert uids(cache, "INBOX") == [1, 2]


def test_expunges_are_found_by_diffing_uid_search(cache: sqlite3.Connection, clock: Clock) -> None:
    """A message another client expunged stays in the cache, no longer present."""
    server = plain_server()
    for number in range(4):
        server.add_message("Archive", note(number), internal_date=WHEN)
    assert run(server, cache, clock).swept
    server.expunge("Archive", [2, 3])

    result = run(server, cache, clock)

    assert result.swept
    (archive,) = [folder for folder in result.folders if folder.folder == "Archive"]
    assert archive.removed == 2
    assert uids(cache, "Archive") == [1, 4]
    assert [row["uid"] for row in messages(cache, "Archive", present=False)] == [2, 3]
    assert folder_row(cache, "Archive")["messages"] == 2


def test_a_uidvalidity_reset_supersedes_the_old_rows_and_fetches_again(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """After a reset, every message is fetched under the new UIDVALIDITY, with no duplicates."""
    server = plain_server()
    for number in range(3):
        server.add_message("Archive", note(number), internal_date=WHEN)
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    assert run(server, cache, clock).swept
    old = folder_row(cache, "Archive")["uidvalidity"]
    identities = {row["identity"] for row in messages(cache, "Archive")[1:]}
    server.expunge("Archive", [1])  # Gone before the reset; three messages are left.
    new = server.reset_uidvalidity("Archive")

    result = run(server, cache, clock)

    assert result.swept
    (archive,) = [folder for folder in result.folders if folder.folder == "Archive"]
    assert archive.reset
    assert archive.new == 3
    rows = messages(cache, "Archive")
    assert [(row["uidvalidity"], row["uid"]) for row in rows] == [(new, 1), (new, 2), (new, 3)]
    assert {row["identity"] for row in rows} == identities
    assert folder_row(cache, "Archive")["uidvalidity"] == new != old
    # The old copies of messages fetched again are dropped. The one that left the server stays,
    # no longer present, as an expunged message would.
    gone = messages(cache, "Archive", present=False)
    assert [(row["uidvalidity"], row["uid"], row["superseded"]) for row in gone] == [(old, 1, 1)]


def test_a_reset_left_half_done_is_finished_without_duplicates(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A reset interrupted mid-fetch is finished by the next sync, still without duplicates."""
    server = plain_server()
    for number in range(5):
        server.add_message("Archive", note(number), internal_date=WHEN)
    assert run(server, cache, clock).swept
    new = server.reset_uidvalidity("Archive")
    server.fail("fetch_headers", folder="Archive", nth=2, error=ImapCommandError)

    assert not run(server, cache, clock, batch_size=2).swept
    assert uids(cache, "Archive") == [1, 2]

    assert run(server, cache, clock, batch_size=2).swept
    rows = messages(cache, "Archive")
    assert [(row["uidvalidity"], row["uid"]) for row in rows] == [(new, n) for n in range(1, 6)]
    assert len(query(cache, "SELECT * FROM server_messages")) == 5


def test_a_uidvalidity_that_changes_back_before_the_refetch_is_fetched_again(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """STATUS and EXAMINE report another UIDVALIDITY once, as a cluster or a restore can.

    That supersedes every row. If the fetch under the new value then fails, the next STATUS
    matches what the folder held before; the folder must still be fetched again, not taken as
    unchanged with nothing present.
    """
    server = plain_server()
    for number in range(3):
        server.add_message("Archive", note(number), internal_date=WHEN)
    assert run(server, cache, clock).swept
    other = folder_row(cache, "Archive")["uidvalidity"] + 1
    server.fail("fetch_headers", folder="Archive", error=ImapCommandError)

    glitch = run(server, cache, clock, doctor=lambda s: Doctored(s, uidvalidity={"Archive": other}))

    assert failed(glitch) == {"Archive"}
    assert uids(cache, "Archive") == []

    assert run(server, cache, clock).swept
    assert uids(cache, "Archive") == [1, 2, 3]
    assert folder_row(cache, "Archive")["messages"] == 3


def test_a_reset_between_status_and_examine_keeps_no_old_mod_sequence(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """UIDVALIDITY can change between a folder's STATUS and its EXAMINE.

    STATUS's UIDNEXT and HIGHESTMODSEQ then count in the old numbering, so the folder keeps
    neither, and its flags are next fetched in full rather than CHANGEDSINCE that old value,
    which a server that restarts its mod-sequences would answer with nothing.
    """
    server = plain_server()
    for number in range(3):
        server.add_message("Archive", note(number), internal_date=WHEN)
    assert run(server, cache, clock).swept
    server.add_message("Archive", note(3), internal_date=WHEN)
    with server.connect() as session:
        stale = session.status("Archive").highest_modseq
    server.before("examine", lambda: server.reset_uidvalidity("Archive"), folder="Archive")
    server.calls.clear()

    assert run(server, cache, clock).swept

    assert stale not in [call.modseq for call in server.calls.matching("fetch_changed_since")]
    assert "Archive" in {call.folder for call in server.calls.matching("fetch_flags")}
    assert uids(cache, "Archive") == [1, 2, 3, 4]


def test_flags_after_a_reset_left_half_done_are_fetched_in_full(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A reset left half done forgets the folder's HIGHESTMODSEQ, so all its flags are fetched.

    Mod-sequences can restart under a new UIDVALIDITY, so CHANGEDSINCE the old value could miss
    changes to the messages fetched before the failure, and with CONDSTORE no hourly fetch would
    catch them later. Here the server's CHANGEDSINCE finds nothing, as such a server's would.
    """
    server = plain_server()
    for number in range(5):
        server.add_message("Archive", note(number), internal_date=WHEN)
    assert run(server, cache, clock).swept
    server.reset_uidvalidity("Archive")
    server.fail("fetch_headers", folder="Archive", nth=2, error=ImapCommandError)
    assert not run(server, cache, clock, batch_size=2).swept
    assert uids(cache, "Archive") == [1, 2]
    server.set_flags("Archive", 1, {"\\Seen"})
    server.calls.clear()

    result = run(
        server,
        cache,
        clock,
        batch_size=2,
        doctor=lambda s: Doctored(s, changed_since=lambda rows: []),
    )

    assert result.swept
    assert json.loads(messages(cache, "Archive")[0]["flags"]) == ["\\Seen"]
    assert server.calls.count("fetch_changed_since") == 0
    assert [call.uids for call in server.calls.matching("fetch_flags")] == [(1, 2)]


def test_a_folder_gone_from_the_list_takes_its_messages_with_it(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A folder deleted on the server is no longer listed, and its mail no longer present.

    That takes a second LIST, which agrees, before the sweep completes.
    """
    server = plain_server()
    server.add_message("Archive", note(1), internal_date=WHEN)
    assert run(server, cache, clock).swept
    server.calls.clear()

    result = run(server, cache, clock, doctor=lambda s: Doctored(s, hide={"Archive"}))

    assert result.swept
    assert server.calls.count("LIST") == 2
    assert folder_row(cache, "Archive")["listed"] == 0
    assert uids(cache, "Archive") == []

    # Back again, it is fetched afresh rather than trusted from before.
    server.calls.clear()
    assert run(server, cache, clock).swept
    assert uids(cache, "Archive") == [1]
    assert folder_row(cache, "Archive")["listed"] == 1


def test_a_folder_missing_from_one_list_needs_another_to_agree(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A LIST that leaves a folder out makes its mail gone, which another LIST must confirm.

    Here the folder is back in the next LIST, as after a passing fault on the server, so its
    mail is present again before the sweep completes, rather than looking like the only copy.
    """
    server = plain_server()
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    assert run(server, cache, clock).swept
    lists: list[list[FolderInfo]] = []

    def flaky(listed: list[FolderInfo]) -> list[FolderInfo]:
        lists.append(listed)
        if len(lists) > 1:
            return listed
        return [folder for folder in listed if folder.name != "Archive"]

    result = run(server, cache, clock, doctor=lambda s: Doctored(s, folders=flaky))

    assert result.swept
    assert len(lists) > 1
    assert present_in(cache, INVOICE_ID) == ["Archive"]
    assert complete_sweep(cache) == stamp(clock)


def test_a_folder_name_with_escape_sequences_is_stored_as_sent(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """The cache keeps a folder's real name; only what reaches a terminal is sanitized."""
    server = plain_server()
    name = "Red\x1b[31mAlert\x1b]0;owned\x07"
    server.add_folder(name)
    server.add_message(name, note(1), internal_date=WHEN)

    assert run(server, cache, clock).swept

    assert uids(cache, name) == [1]


def test_words_that_decode_to_lone_surrogates_no_longer_stop_the_sync(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A subject or a name in UTF-7 can decode to an unpaired surrogate, which can't be stored.

    ``+2AA-`` is U+D800 alone. Writing it raised UnicodeEncodeError, which nothing caught, so
    one such message stopped every sync of its account. Each now becomes U+FFFD, the message
    gets its header row, and the sweep completes.
    """
    server = plain_server()
    word = "=?utf-7?Q?+2AA-?="
    odd = crlf(
        f"From: {word} <ines@example.com>\nTo: {word} <tobias@example.org>\n"
        f"Cc: {word} <lea@example.net>\nSubject: {word}\nMessage-ID: <odd@example.com>\n"
        "\nHello.\n"
    )
    server.add_message("INBOX", odd, internal_date=WHEN)
    server.add_message("Archive", INVOICE, internal_date=WHEN)

    result = run(server, cache, clock)

    assert result.swept
    assert not failed(result)
    (row,) = messages(cache, "INBOX")
    replacement = chr(0xFFFD)
    assert row["unreadable_headers"] == 0
    assert (row["subject"], row["from_name"]) == (replacement, replacement)
    assert json.loads(row["to_names"]) == json.loads(row["cc_names"]) == [replacement]
    assert present_in(cache, INVOICE_ID) == ["Archive"]


# --- Headers that can't be read: minimal rows -------------------------------------------------

#: The columns a minimal row leaves NULL: everything a header row holds beyond where the message
#: is and what identifies it.
HEADER_ONLY = (
    "gm_thrid",
    "labels",
    "flags",
    "internal_date",
    "subject",
    "from_name",
    "from_address",
    "to_names",
    "to_addresses",
    "cc_names",
    "cc_addresses",
    "date",
    "has_attachment",
    "in_reply_to",
    "refs",
    "list_unsubscribe",
    "precedence",
    "auto_submitted",
)


def flags_of(rows: list[sqlite3.Row]) -> list[list[str] | None]:
    """Read each row's flags, None for a minimal row's.

    Args:
        rows: Message rows.

    Returns:
        Their flags, in order.
    """
    return [None if row["flags"] is None else json.loads(row["flags"]) for row in rows]


def test_unreadable_headers_get_a_minimal_row_and_the_sweep_completes(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A message whose header row can't be read is cached by what identifies it, and counted.

    The minimal fetch asks for that message alone. Its row is marked as having unreadable
    headers and holds none of a header row's other columns, and both the folder and the account's
    sweep complete. Its header row isn't fetched again in the same sync.
    """
    server = plain_server()
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)

    result = run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2}))

    assert result.swept
    assert not failed(result)
    (inbox,) = [folder for folder in result.folders if folder.folder == "INBOX"]
    assert (inbox.new, inbox.unreadable) == (3, 1)
    assert [call.uids for call in server.calls.matching("fetch_identities")] == [(2,)]
    assert [call.uids for call in server.calls.matching("fetch_headers")] == [(1, 2, 3)]
    assert folder_row(cache, "INBOX")["last_header_retry"] is None
    first, minimal, third = messages(cache, "INBOX")
    assert (first["unreadable_headers"], third["unreadable_headers"]) == (0, 0)
    assert (minimal["uid"], minimal["unreadable_headers"]) == (2, 1)
    assert minimal["message_id"] == "<note-1@example.com>"
    assert minimal["size"] == len(note(1))
    assert minimal["gm_msgid"] is None
    assert minimal["identity"] == message_identity(
        gm_msgid=None, message_id="<note-1@example.com>", size=len(note(1))
    )
    assert {column: minimal[column] for column in HEADER_ONLY} == dict.fromkeys(HEADER_ONLY)
    assert (folder_row(cache, "INBOX")["stale"], folder_row(cache, "INBOX")["messages"]) == (0, 3)
    assert folder_row(cache, "INBOX")["last_complete_sweep"] == stamp(clock)
    assert complete_sweep(cache) == stamp(clock)


def test_a_minimal_rows_identity_matches_the_messages_other_copies(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A minimal row's identity is message_identity()'s, from RFC822.SIZE and the Message-ID.

    So it is the identity of the same message's header row in another folder, and of its vault
    copy, which #4 keys the same way, from what BODY.PEEK[] returns.
    """
    server = plain_server()
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    for number in range(2):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    uid = server.add_message("INBOX", INVOICE, internal_date=WHEN)

    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={uid})).swept

    (readable,) = messages(cache, "Archive")
    minimal = messages(cache, "INBOX")[-1]
    assert (readable["unreadable_headers"], minimal["unreadable_headers"]) == (0, 1)
    expected = message_identity(gm_msgid=None, message_id=INVOICE_ID, size=len(INVOICE))
    assert minimal["identity"] == readable["identity"] == expected
    with server.connect() as session:
        session.examine("INBOX")
        (copy,) = session.fetch_messages([uid])
    vault_copy = message_identity(
        gm_msgid=None, message_id=parse_header_fields(copy.data).get("message-id"), size=copy.size
    )
    assert minimal["identity"] == vault_copy


def test_a_minimal_row_on_gmail_is_keyed_by_its_x_gm_msgid(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """On Gmail the minimal fetch asks for X-GM-MSGID too, and the identity is that, as ever.

    Its labels aren't fetched, so they are unknown, and NULL. Its X-GM-THRID is (#242), which
    the row keeps beside it, its gm_thrid staying NULL, as every minimal row's does.
    """
    server = FakeImapServer(gmail=True)
    msgid, thrid = 1_800_000_000_000_000_444, 1_800_000_000_000_000_440
    server.add_message(
        "INBOX", PLAIN, labels={"Receipts"}, gm_msgid=msgid, gm_thrid=thrid, internal_date=WHEN
    )

    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={1})).swept

    (minimal,) = messages(cache, "[Gmail]/All Mail")
    assert minimal["unreadable_headers"] == 1
    assert (minimal["gm_msgid"], minimal["message_id"]) == (msgid, PLAIN_ID)
    assert minimal["identity"] == f"gm:{msgid}"
    assert minimal["identity"] == message_identity(
        gm_msgid=msgid, message_id=PLAIN_ID, size=len(PLAIN)
    )
    assert (minimal["labels"], minimal["gm_thrid"]) == (None, None)
    assert (minimal["minimal_gm_thrid"], minimal["minimal_fetch"]) == (thrid, MINIMAL_FETCH)
    assert [call.uids for call in server.calls.matching("fetch_identities")] == [(1,)]


def test_a_header_row_too_big_to_store_still_gets_a_minimal_row(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """Only a minimal row's own numbers must fit: an X-GM-THRID too big costs the header row."""
    server = FakeImapServer(gmail=True)
    for number in range(2):
        server.add_message("INBOX", note(number), internal_date=WHEN)

    def huge(row: HeaderRow) -> HeaderRow:
        return dataclasses.replace(row, gm_thrid=2**64) if row.uid == 1 else row

    result = run(server, cache, clock, doctor=lambda s: Doctored(s, rows=huge))

    assert result.swept
    first, second = messages(cache, "[Gmail]/All Mail")
    assert (first["unreadable_headers"], second["unreadable_headers"]) == (1, 0)
    assert first["identity"] == f"gm:{first['gm_msgid']}"


def test_a_header_row_that_cant_be_stored_gets_a_minimal_row(
    cache: sqlite3.Connection, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """Any header row that can't be stored counts as unreadable, so it gets a minimal row.

    Here message 2's subject holds an unpaired surrogate, as one decoded some other way than
    decode_text() could: UTF-8 has no form for it, so it would fail the whole batch's write.
    Each row is checked first, so only that message falls back to a minimal row, with the
    identity its header row would have had, and the sweep completes. The log doesn't quote it.
    """
    server = plain_server()
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)

    with caplog.at_level(logging.WARNING, logger="mail_archive"):
        result = run(server, cache, clock, doctor=lambda s: Doctored(s, rows=unstorable_subject(2)))

    assert result.swept
    assert not failed(result)
    rows = messages(cache, "INBOX")
    assert [row["unreadable_headers"] for row in rows] == [0, 1, 0]
    assert [row["subject"] for row in rows] == ["Note 0", None, "Note 2"]
    assert rows[1]["identity"] == message_identity(
        gm_msgid=None, message_id="<note-1@example.com>", size=len(note(1))
    )
    assert "UID 2 of INBOX: its header row can't be stored" in caplog.text
    assert LONE_SURROGATE not in caplog.text


def test_a_message_without_a_message_id_gets_a_minimal_row_without_an_identity(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """Off Gmail, a message with no Message-ID has no identity, in a minimal row as in a header row.

    It can be matched only by where it came from (core/identity.py), which the row holds too.
    """
    server = plain_server()
    bare = crlf("From: Ines Moreau <ines@example.com>\nSubject: No id\n\nHello.\n")
    server.add_message("INBOX", bare, internal_date=WHEN)

    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={1})).swept

    (row,) = messages(cache, "INBOX")
    assert (row["unreadable_headers"], row["message_id"], row["identity"]) == (1, None, None)
    assert row["size"] == len(bare)


def test_a_minimal_row_stays_until_its_message_leaves(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A quiet sync keeps a minimal row, without fetching it again, and still counts it.

    It stays minimal even though its header row could be read now: a quiet sync costs one STATUS
    per folder, as ever. Once the message is expunged, its row is no longer present, like any
    other, no longer counted, and not fetched again.
    """
    server = plain_server()
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2})).swept
    server.calls.clear()

    quiet = run(server, cache, clock)

    assert quiet.swept
    (inbox,) = [folder for folder in quiet.folders if folder.folder == "INBOX"]
    assert (inbox.unchanged, inbox.unreadable) == (True, 1)
    assert server.calls.count("STATUS") == 5
    assert server.calls.count("UID FETCH") == 0
    assert messages(cache, "INBOX")[1]["unreadable_headers"] == 1

    server.expunge("INBOX", [2])
    server.calls.clear()
    gone = run(server, cache, clock)

    assert gone.swept
    (inbox,) = [folder for folder in gone.folders if folder.folder == "INBOX"]
    assert (inbox.removed, inbox.unreadable) == (1, 0)
    assert uids(cache, "INBOX") == [1, 3]
    assert server.calls.count("fetch_headers") == 0
    assert folder_row(cache, "INBOX")["last_header_retry"] is None


def test_flag_changes_leave_a_minimal_row_alone(cache: sqlite3.Connection, clock: Clock) -> None:
    """A minimal row holds no flags, and keeps none: a flag change isn't written or counted.

    CHANGEDSINCE also returns mail that arrived since, here a message whose header row can't be
    read, which isn't counted as changed either. Its header row still can't be read when the
    flag change makes the next sync look in the folder, so it stays minimal.
    """
    server = plain_server()
    for number in range(2):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    assert run(server, cache, clock).swept
    unread = server.add_message("INBOX", note(2), internal_date=WHEN)
    server.set_flags("INBOX", 1, {"\\Seen"})
    server.set_flags("INBOX", unread, {"\\Flagged"})

    result = run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={unread}))

    assert result.swept
    (inbox,) = [folder for folder in result.folders if folder.folder == "INBOX"]
    assert (inbox.new, inbox.changed, inbox.unreadable) == (1, 1, 1)
    assert flags_of(messages(cache, "INBOX")) == [["\\Seen"], [], None]

    server.set_flags("INBOX", unread, {"\\Seen"})
    again = run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={unread}))

    (inbox,) = [folder for folder in again.folders if folder.folder == "INBOX"]
    assert inbox.changed == 0
    assert flags_of(messages(cache, "INBOX")) == [["\\Seen"], [], None]


def test_the_hourly_flags_fetch_doesnt_ask_for_a_minimal_rows_flags(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """Without CONDSTORE, every message's flags are fetched each hour, but a minimal row's.

    It never stores flags, so asking the server for them would be wasted. Here its header row
    still can't be read when the flags fetch looks in the folder, so it stays minimal.
    """
    server = plain_server(without={"CONDSTORE"})
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2})).swept
    server.set_flags("INBOX", 1, {"\\Seen"})
    server.set_flags("INBOX", 2, {"\\Flagged"})
    clock.advance(FULL_FLAGS_INTERVAL)
    server.calls.clear()

    result = run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2}))

    assert result.swept
    flag_fetches = server.calls.matching("fetch_flags")
    assert [call.uids for call in flag_fetches if call.folder == "INBOX"] == [(1, 3)]
    assert flags_of(messages(cache, "INBOX")) == [["\\Seen"], None, []]


def test_a_reset_refetches_a_minimal_row_without_duplicates(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """After a UIDVALIDITY reset, a minimal row's old copy is dropped by its identity, as any is."""
    server = plain_server()
    for number in range(3):
        server.add_message("Archive", note(number), internal_date=WHEN)
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2})).swept
    new = server.reset_uidvalidity("Archive")

    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2})).swept

    rows = messages(cache, "Archive")
    assert [(row["uidvalidity"], row["uid"], row["unreadable_headers"]) for row in rows] == [
        (new, 1, 0),
        (new, 2, 1),
        (new, 3, 0),
    ]
    assert len(query(cache, "SELECT * FROM server_messages")) == 3


def test_rows_fetched_after_a_reset_are_marked_renumbered(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A sync that finds a folder renumbered marks each row it fetches there, a minimal row
    included, and so does the sync that finishes a reset left half done. The daily retry, which
    reads the minimal row's header row in place, keeps the mark. Mail that arrives after that,
    and every other folder, stays unmarked (#78)."""
    server = plain_server()
    for number in range(3):
        server.add_message("Archive", note(number), internal_date=WHEN)
    server.add_message("INBOX", INVOICE, internal_date=WHEN)
    assert run(server, cache, clock).swept
    server.reset_uidvalidity("Archive")
    server.fail("fetch_headers", folder="Archive", nth=2, error=ImapCommandError)
    assert not run(server, cache, clock, batch_size=2).swept

    unreadable = run(
        server, cache, clock, batch_size=2, doctor=lambda s: Doctored(s, drop_rows={3})
    )
    assert unreadable.swept
    rows = messages(cache, "Archive")
    assert [(row["uid"], row["unreadable_headers"], row["renumbered"]) for row in rows] == [
        (1, 0, 1),
        (2, 0, 1),
        (3, 1, 1),
    ]
    server.add_message("Archive", note(3), internal_date=WHEN)
    assert run(server, cache, clock).swept  # Examines Archive, so the retry reads UID 3 again.

    rows = messages(cache, "Archive")
    assert [(row["uid"], row["unreadable_headers"], row["renumbered"]) for row in rows] == [
        (1, 0, 1),
        (2, 0, 1),
        (3, 0, 1),
        (4, 0, 0),
    ]
    assert [row["renumbered"] for row in messages(cache, "INBOX")] == [0]


def test_a_row_fetched_again_keeps_what_is_known_of_its_bytes(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A folder missing from a LIST, then back, is fetched afresh over its rows, which keep the
    sha256 a link by bytes stored and their renumbered mark: a UID always holds the same bytes."""
    server = plain_server()
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    assert run(server, cache, clock).swept
    server.reset_uidvalidity("Archive")
    assert run(server, cache, clock).swept
    with transaction(cache):
        cache.execute("UPDATE server_messages SET sha256 = ? WHERE present = 1", ("ab" * 32,))
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, hide={"Archive"})).swept

    assert run(server, cache, clock).swept

    (row,) = messages(cache, "Archive")
    assert (row["sha256"], row["renumbered"]) == ("ab" * 32, 1)


def test_a_row_fetched_again_unreadable_becomes_a_minimal_row(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A folder missing from a LIST, then back, is fetched afresh, over the rows it had.

    A header row fetched again that can't be read now becomes a minimal row in place, with the
    same identity and none of its old header columns.
    """
    server = plain_server()
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    assert run(server, cache, clock).swept
    (before,) = messages(cache, "Archive")
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, hide={"Archive"})).swept

    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={1})).swept

    (after,) = messages(cache, "Archive")
    assert after["id"] == before["id"]
    assert (after["unreadable_headers"], after["identity"]) == (1, before["identity"])
    assert {column: after[column] for column in HEADER_ONLY} == dict.fromkeys(HEADER_ONLY)
    assert after["minimal_date"] == before["date"]  # What its own header says, kept beside.


#: The columns that only a minimal row fills with what threads it: what its header says (#136),
#: and on Gmail its X-GM-THRID (#242).
MINIMAL_ONLY = ("minimal_in_reply_to", "minimal_refs", "minimal_date", "minimal_gm_thrid")


def test_a_minimal_row_keeps_what_its_header_says_for_threading_it(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A minimal row keeps what the message's whole header says for threading it into its
    conversation (#136): its first In-Reply-To and References fields, unfolded, and its Date,
    in Unix seconds, in columns of their own. A header row leaves those empty, since its own
    in_reply_to, refs and date say the same; so does a minimal row whose header has none. What
    tells that one from a row cached before the minimal fetch read any of it is the version of
    the minimal fetch it keeps (#242), which a header row leaves empty too."""
    server = plain_server()
    server.add_message("INBOX", PLAIN, internal_date=WHEN)
    server.add_message("INBOX", NEWSLETTER, internal_date=WHEN)
    server.add_message("INBOX", NO_MESSAGE_ID, internal_date=WHEN)

    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2, 3})).swept

    header, reply, bare = messages(cache, "INBOX")
    assert (header["unreadable_headers"], reply["unreadable_headers"]) == (0, 1)
    sent = datetime(2026, 9, 24, 9, 12, tzinfo=UTC)  # 11:12 +0200, as NEWSLETTER says.
    assert {column: reply[column] for column in MINIMAL_ONLY} == {
        "minimal_in_reply_to": "<menu-september@lea.example.net>",
        "minimal_refs": "<menu-august@lea.example.net> <menu-september@lea.example.net>",
        "minimal_date": int(sent.timestamp()),
        "minimal_gm_thrid": None,  # Off Gmail.
    }
    assert {column: reply[column] for column in HEADER_ONLY} == dict.fromkeys(HEADER_ONLY)
    for row in (header, bare):
        assert {column: row[column] for column in MINIMAL_ONLY} == dict.fromkeys(MINIMAL_ONLY)
    versions = (header["minimal_fetch"], reply["minimal_fetch"], bare["minimal_fetch"])
    assert versions == (None, MINIMAL_FETCH, MINIMAL_FETCH)


def test_what_threads_a_minimal_row_never_costs_the_message_its_row(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """What a minimal row keeps for threading it can't keep its folder's sweep from completing:
    text that can't be stored, as an unpaired surrogate can't, is left out, as a field that
    can't be read is, and the rest is kept, a Date at the end of datetime's range included."""
    server = plain_server()
    server.add_message("INBOX", NEWSLETTER, internal_date=WHEN)
    late = datetime(9999, 12, 31, 23, 0, tzinfo=timezone(-timedelta(hours=23)))

    def rewrite(row: IdentityRow) -> IdentityRow:
        return dataclasses.replace(row, references=f"<a@example.com>{chr(0xD800)}", date=late)

    result = run(
        server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={1}, identities=rewrite)
    )

    assert result.swept and not failed(result)
    (row,) = messages(cache, "INBOX")
    assert row["unreadable_headers"] == 1
    assert {column: row[column] for column in MINIMAL_ONLY} == {
        "minimal_in_reply_to": "<menu-september@lea.example.net>",
        "minimal_refs": None,
        "minimal_date": int(late.timestamp()),
        "minimal_gm_thrid": None,
    }
    assert row["minimal_fetch"] == MINIMAL_FETCH


@pytest.mark.parametrize("thrid", [None, 2**64, -1], ids=["unreadable", "too-large", "negative"])
def test_a_gmail_minimal_row_whose_x_gm_thrid_cant_be_read_or_stored_is_kept_without_it(
    cache: sqlite3.Connection, clock: Clock, thrid: int | None
) -> None:
    """On Gmail a minimal row keeps its X-GM-THRID (#242), but can do without it: one the
    adapter couldn't read, and so left out, or one beyond SQLite's integers, is left out of the
    row, not the message, which keeps the rest, so its folder's sweep completes (D9, invariant
    3). The row then threads as Gmail's minimal rows did before."""
    server = FakeImapServer(gmail=True)
    server.add_message("INBOX", NEWSLETTER, internal_date=WHEN)

    def rewrite(row: IdentityRow) -> IdentityRow:
        return dataclasses.replace(row, gm_thrid=thrid)

    result = run(
        server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={1}, identities=rewrite)
    )

    assert result.swept and not failed(result)
    (row,) = messages(cache, "[Gmail]/All Mail")
    assert (row["unreadable_headers"], row["identity"]) == (1, f"gm:{row['gm_msgid']}")
    assert (row["gm_thrid"], row["minimal_gm_thrid"]) == (None, None)
    assert row["minimal_refs"] == "<menu-august@lea.example.net> <menu-september@lea.example.net>"
    assert row["minimal_fetch"] == MINIMAL_FETCH


# --- Minimal rows read again: the daily retry -----------------------------------------------


def another_message_id(uid: int) -> Callable[[HeaderRow], HeaderRow]:
    """Make a rewrite that gives one message's header row another Message-ID, so another identity.

    It changes the Message-ID that the row's identity uses, its first Message-ID field, not the
    one ENVELOPE reports.

    Args:
        uid: The message's UID.

    Returns:
        The rewrite, for Doctored's ``rows``.
    """

    def rewrite(row: HeaderRow) -> HeaderRow:
        if row.uid != uid:
            return row
        return dataclasses.replace(row, message_id="<another@example.com>")

    return rewrite


def the_minimal_row(cache: sqlite3.Connection) -> sqlite3.Row:
    """Read the cache's one minimal row.

    Args:
        cache: The cache.

    Returns:
        The row.
    """
    (row,) = query(cache, "SELECT * FROM server_messages WHERE unreadable_headers = 1")
    return row


#: A message with no Message-ID. Off Gmail it has no identity, in a minimal row as in a header row.
NO_MESSAGE_ID = crlf("From: Ines Moreau <ines@example.com>\nSubject: No id\n\nHello.\n")


@pytest.mark.parametrize(
    ("gmail", "raw", "subject"),
    [
        pytest.param(False, note(1), "Note 1", id="plain"),
        pytest.param(True, note(1), "Note 1", id="gmail"),
        pytest.param(False, NO_MESSAGE_ID, "No id", id="no-message-id"),
        pytest.param(False, TWO_IDS, "Two ids", id="two-message-ids"),
        pytest.param(True, TWO_IDS, "Two ids", id="two-message-ids-gmail"),
    ],
)
def test_a_minimal_row_whose_headers_now_read_becomes_a_header_row(
    cache: sqlite3.Connection,
    clock: Clock,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    gmail: bool,
    raw: bytes,
    subject: str,
) -> None:
    """A retry gives a message the header row it lacked, in place of its minimal row.

    New mail makes the next sync look in the folder, and the retry asks for the minimal row's
    header row alone, after the new mail's. The row keeps its place and its identity, so it still
    matches the message's other rows and its vault copy, and it holds what a header row fetched
    afresh holds, column for column. That holds for a message with no Message-ID too, whose
    identity is NULL off Gmail, before the retry and after, and for one with two Message-ID
    fields, whose rows both take the first, though this server's ENVELOPE reports the last, as
    Dovecot's does. It isn't new mail: the folder's new count is the mail that arrived. The log
    names its UID. Once it is read, the folder has nothing left to retry.
    """
    if gmail:
        server = FakeImapServer(gmail=True, envelope_message_id="last")
    else:
        server = plain_server(envelope_message_id="last")
    folder = "[Gmail]/All Mail" if gmail else "INBOX"
    for message in (note(0), raw, note(2)):
        server.add_message("INBOX", message, flags={"\\Seen"}, internal_date=WHEN)
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2})).swept
    before = the_minimal_row(cache)
    server.add_message("INBOX", note(3), internal_date=WHEN)
    server.calls.clear()

    with caplog.at_level(logging.INFO, logger="mail_archive"):
        result = run(server, cache, clock)

    assert result.swept
    (synced,) = [one for one in result.folders if one.folder == folder]
    assert (synced.new, synced.changed, synced.unreadable) == (1, 0, 0)
    assert [call.uids for call in server.calls.matching("fetch_headers")] == [(4,), (2,)]
    assert server.calls.count("fetch_identities") == 0
    after = messages(cache, folder)[1]
    assert (after["id"], after["uid"], after["unreadable_headers"]) == (before["id"], 2, 0)
    identity = message_identity(  # None for the message with no Message-ID.
        gm_msgid=before["gm_msgid"],
        message_id=parse_header_fields(raw).get("message-id"),
        size=len(raw),
    )
    assert after["identity"] == before["identity"] == identity
    assert after["subject"] == subject
    # What the minimal fetch read for threading it gives way to the header row's own (#136),
    # the X-GM-THRID on Gmail included (#242).
    assert (before["minimal_date"] is None) == (parse_header_fields(raw).get("date") is None)
    assert {column: after[column] for column in MINIMAL_ONLY} == dict.fromkeys(MINIMAL_ONLY)
    assert after["date"] == before["minimal_date"]
    assert before["minimal_gm_thrid"] == after["gm_thrid"]
    assert (before["minimal_fetch"], after["minimal_fetch"]) == (MINIMAL_FETCH, None)
    assert folder_row(cache, folder)["last_header_retry"] == stamp(clock)
    assert f"read the header row of UID 2 of {folder}" in caplog.text
    clean = connect(tmp_path / "clean.db", CACHE)
    try:
        assert run(server, clean, clock).swept
        fresh = messages(clean, folder)[1]
    finally:
        clean.close()
    assert fresh["uid"] == 2
    ignored = {"id", "folder_id", "thread"}  # Each cache numbers its own rows and threads.
    assert {key: after[key] for key in after.keys() if key not in ignored} == {
        key: fresh[key] for key in fresh.keys() if key not in ignored
    }

    clock.advance(HEADER_RETRY_INTERVAL)
    server.add_message("INBOX", note(4), internal_date=WHEN)
    server.calls.clear()
    assert run(server, cache, clock).swept
    assert [call.uids for call in server.calls.matching("fetch_headers")] == [(5,)]


@pytest.mark.parametrize(
    ("doctor", "logged"),
    [
        pytest.param(
            lambda s: Doctored(s, drop_rows={2}),
            "UID 2 of INBOX keeps its minimal row: its header row still can't be read",
            id="still-unreadable",
        ),
        pytest.param(
            lambda s: Doctored(s, rows=unstorable_subject(2)),
            "UID 2 of INBOX keeps its minimal row: its header row still can't be stored",
            id="still-unstorable",
        ),
        pytest.param(
            lambda s: Doctored(s, rows=another_message_id(2)),
            "UID 2 of INBOX keeps its minimal row: its header row gives it another identity",
            id="another-identity",
        ),
    ],
)
def test_a_retry_that_fails_keeps_the_minimal_row_and_the_message_present(
    cache: sqlite3.Connection,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
    doctor: Callable[[FakeImapSession], ImapSession],
    logged: str,
) -> None:
    """A header row that still can't be read or stored, or has another identity, changes nothing.

    The minimal row stays as it was, column for column, so the message keeps the identity that
    matches its other rows and its vault copy, and stays present: the folder and the account's
    sweep complete. The log says why, without quoting the row: a row that still can't be read or
    stored at DEBUG, another identity at WARNING. The folder's line says none was read, and the
    retry counts as the day's.
    """
    server = plain_server()
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2})).swept
    before = the_minimal_row(cache)
    server.add_message("INBOX", note(3), internal_date=WHEN)
    server.calls.clear()

    with caplog.at_level(logging.DEBUG, logger="mail_archive"):
        result = run(server, cache, clock, doctor=doctor)

    assert result.swept
    assert not failed(result)
    (inbox,) = [folder for folder in result.folders if folder.folder == "INBOX"]
    assert (inbox.new, inbox.unreadable) == (1, 1)
    assert [call.uids for call in server.calls.matching("fetch_headers")] == [(4,), (2,)]
    assert dict(the_minimal_row(cache)) == dict(before)
    assert uids(cache, "INBOX") == [1, 2, 3, 4]
    assert present_in(cache, "<note-1@example.com>") == ["INBOX"]
    assert complete_sweep(cache) == stamp(clock)
    assert folder_row(cache, "INBOX")["last_header_retry"] == stamp(clock)
    assert logged in caplog.text
    assert "retried the minimal rows in INBOX: read 0 of 1" in caplog.text
    assert LONE_SURROGATE not in caplog.text


def test_a_row_changed_during_its_retry_is_left_as_it_is(
    cache: sqlite3.Connection, clock: Clock, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A minimal row that something else changes during the retry isn't written over, or blamed.

    Here another connection to the cache marks it no longer present just before its header row is
    fetched again, as a write from the TUI might once Phase 2 lets it change mail. The account's
    lock keeps out other syncs, not other writers. The retry then writes nothing for it, and the
    log says it changed, not that its header row gives it another identity.
    """
    server = plain_server(without={"CONDSTORE"})
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2})).swept
    elsewhere = connect(tmp_path / "cache.db", CACHE)
    server.before(
        "fetch_headers",
        lambda: elsewhere.execute("UPDATE server_messages SET present = 0 WHERE uid = 2"),
        folder="INBOX",
    )
    clock.advance(FULL_FLAGS_INTERVAL)
    server.calls.clear()

    try:
        with caplog.at_level(logging.INFO, logger="mail_archive"):
            result = run(server, cache, clock)
    finally:
        elsewhere.close()

    assert not failed(result)
    assert [call.uids for call in server.calls.matching("fetch_headers")] == [(2,)]
    (row,) = messages(cache, "INBOX", present=False)
    assert (row["uid"], row["unreadable_headers"], row["subject"]) == (2, 1, None)
    assert "UID 2 of INBOX wasn't read again: its row changed during the sync" in caplog.text
    assert "another identity" not in caplog.text


def test_rows_that_still_cant_be_read_add_one_line_to_the_log_for_their_folder(
    cache: sqlite3.Connection, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """At the default level, a retry logs one line for its folder, however many rows stay unread.

    So a minimal row that stays unreadable doesn't add a line of sync's own to every day's log.
    At DEBUG, which --verbose sets, each one is named.
    """
    server = plain_server()
    for number in range(4):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2, 3})).swept
    server.add_message("INBOX", note(4), internal_date=WHEN)
    caplog.clear()

    with caplog.at_level(logging.DEBUG, logger="mail_archive"):
        assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2, 3})).swept

    logged = [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == "mail_archive.core.sync"
    ]
    assert [message for level, message in logged if level >= logging.INFO] == [
        "retried the minimal rows in INBOX: read 0 of 2",
        "synced INBOX: 1 new, 0 changed, 0 removed",
        "completed a sweep of work",
    ]
    assert [message for level, message in logged if level == logging.DEBUG] == [
        "UID 2 of INBOX keeps its minimal row: its header row still can't be read",
        "UID 3 of INBOX keeps its minimal row: its header row still can't be read",
    ]


def test_a_refused_retry_keeps_the_minimal_row_and_the_folder_completes(
    cache: sqlite3.Connection, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """A server that refuses the retry, with NO or BAD, changes neither the row nor the result.

    Here the hourly flags fetch, on a server without CONDSTORE, is what makes the sync look in
    the folder. The refusal is logged, the minimal row stays, its message stays present, and the
    folder and the account's sweep complete, as if no retry had been due. The refused retry
    counts as the day's, so the next hourly look in the folder doesn't send another.
    """
    server = plain_server(without={"CONDSTORE"})
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2})).swept
    before = the_minimal_row(cache)
    server.fail("fetch_headers", folder="INBOX", error=ImapCommandError)
    clock.advance(FULL_FLAGS_INTERVAL)
    server.calls.clear()

    with caplog.at_level(logging.WARNING, logger="mail_archive"):
        result = run(server, cache, clock)

    assert result.swept
    assert result.error is None
    (inbox,) = [folder for folder in result.folders if folder.folder == "INBOX"]
    assert (inbox.error, inbox.new, inbox.changed, inbox.unreadable) == (None, 0, 0, 1)
    assert [call.uids for call in server.calls.matching("fetch_headers")] == [(2,)]
    assert dict(the_minimal_row(cache)) == dict(before)
    assert present_in(cache, "<note-1@example.com>") == ["INBOX"]
    inbox_row = folder_row(cache, "INBOX")
    assert (inbox_row["stale"], inbox_row["last_complete_sweep"]) == (0, stamp(clock))
    assert inbox_row["last_header_retry"] == stamp(clock)
    assert complete_sweep(cache) == stamp(clock)
    assert "the server refused to fetch header rows again in INBOX" in caplog.text

    clock.advance(FULL_FLAGS_INTERVAL)
    server.calls.clear()
    assert run(server, cache, clock).swept
    assert [call.uids for call in server.calls.matching("fetch_flags", folder="INBOX")] == [(1, 3)]
    assert server.calls.count("fetch_headers") == 0


def test_a_retry_that_drops_the_connection_waits_a_day_for_the_next(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A connection that drops during the retry stops the sync, as it would anywhere.

    The minimal row stays, and its message present. The folder is synced again by the next sync,
    but its retry isn't sent again: the stamp is written before the fetch, so even a retry that
    always drops the connection costs at most one sync a day.
    """
    server = plain_server(without={"CONDSTORE"})
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2})).swept
    before = the_minimal_row(cache)
    server.fail("fetch_headers", folder="INBOX")  # A dropped connection, by default.
    clock.advance(FULL_FLAGS_INTERVAL)

    result = run(server, cache, clock)

    assert result.error is not None
    assert failed(result) == {"INBOX"}
    assert not result.swept
    assert dict(the_minimal_row(cache)) == dict(before)
    assert folder_row(cache, "INBOX")["stale"] == 1
    assert folder_row(cache, "INBOX")["last_header_retry"] == stamp(clock)

    server.calls.clear()
    assert run(server, cache, clock).swept
    assert [call.uids for call in server.calls.matching("fetch_flags", folder="INBOX")] == [(1, 3)]
    assert server.calls.count("fetch_headers") == 0
    assert present_in(cache, "<note-1@example.com>") == ["INBOX"]
    assert complete_sweep(cache) == stamp(clock)


@pytest.mark.parametrize(
    ("without", "later"),
    [
        pytest.param((), timedelta(days=2), id="condstore"),
        pytest.param(("CONDSTORE",), FULL_FLAGS_INTERVAL - timedelta(minutes=1), id="no-condstore"),
    ],
)
def test_a_quiet_sync_sends_no_retry(
    cache: sqlite3.Connection, clock: Clock, without: tuple[str, ...], later: timedelta
) -> None:
    """A retry rides on a sync that looks in the folder anyway, never in place of STATUS's shortcut.

    So a quiet sync costs one STATUS per folder and nothing else, even with a retry due and a
    header row that could be read now. Without CONDSTORE, the hourly flags fetch isn't due yet.
    """
    server = plain_server(without=without)
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2})).swept
    clock.advance(later)
    server.calls.clear()

    result = run(server, cache, clock)

    assert result.swept
    assert all(folder.unchanged for folder in result.folders)
    commands = [call.command for call in server.calls if call.command is not None]
    assert commands == ["LIST", *["STATUS"] * 5, "LOGOUT"]
    assert the_minimal_row(cache)["uid"] == 2
    assert folder_row(cache, "INBOX")["last_header_retry"] is None


@pytest.mark.parametrize("without", [(), ("CONDSTORE",)], ids=["condstore", "no-condstore"])
def test_a_folder_retries_at_most_once_a_day(
    cache: sqlite3.Connection, clock: Clock, without: tuple[str, ...]
) -> None:
    """However often syncs look in a folder, its minimal rows' header rows are fetched once a day.

    Here new mail makes each sync look in INBOX, and the header row still can't be read. The
    first sync that looks retries, and mail arriving during its sweep makes a second round look
    again, which doesn't. A day less a minute later, a sync that looks doesn't retry either; a
    day later, one does.
    """
    server = plain_server(without=without)
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)

    def doctor(session: FakeImapSession) -> Doctored:
        return Doctored(session, drop_rows={2})

    assert run(server, cache, clock, doctor=doctor).swept
    server.add_message("INBOX", note(3), internal_date=WHEN)
    server.before(
        "status", lambda: server.add_message("INBOX", note(4), internal_date=WHEN), folder="Trash"
    )
    server.calls.clear()

    assert run(server, cache, clock, doctor=doctor).swept
    assert [call.uids for call in server.calls.matching("fetch_headers")] == [(4,), (2,), (5,)]
    first = stamp(clock)
    assert folder_row(cache, "INBOX")["last_header_retry"] == first

    clock.advance(HEADER_RETRY_INTERVAL - timedelta(minutes=1))
    server.add_message("INBOX", note(5), internal_date=WHEN)
    server.calls.clear()
    assert run(server, cache, clock, doctor=doctor).swept
    assert [call.uids for call in server.calls.matching("fetch_headers")] == [(6,)]
    assert folder_row(cache, "INBOX")["last_header_retry"] == first

    clock.advance(timedelta(minutes=1))
    server.add_message("INBOX", note(6), internal_date=WHEN)
    server.calls.clear()
    assert run(server, cache, clock, doctor=doctor).swept
    assert [call.uids for call in server.calls.matching("fetch_headers")] == [(7,), (2,)]
    assert folder_row(cache, "INBOX")["last_header_retry"] == stamp(clock)
    assert the_minimal_row(cache)["uid"] == 2


def test_a_folder_no_longer_listed_forgets_when_it_last_retried(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A folder no longer listed forgets its retry's stamp, with the rest of its state.

    So a folder that comes back starts afresh.
    """
    server = plain_server()
    for number in range(3):
        server.add_message("Archive", note(number), internal_date=WHEN)
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2})).swept
    server.add_message("Archive", note(3), internal_date=WHEN)
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2})).swept
    assert folder_row(cache, "Archive")["last_header_retry"] == stamp(clock)

    assert run(server, cache, clock, doctor=lambda s: Doctored(s, hide={"Archive"})).swept

    assert folder_row(cache, "Archive")["last_header_retry"] is None


# --- Minimal rows cached before: the minimal fetch again (#242) ------------------------------


def minimal_server(*, gmail: bool) -> tuple[FakeImapServer, str]:
    """A server whose INBOX holds three messages, the second a reply, and the folder sync
    finds them in: INBOX, or on Gmail All Mail.

    Args:
        gmail: Make it a Gmail server.

    Returns:
        The server, and the folder.
    """
    server = FakeImapServer(gmail=True) if gmail else plain_server()
    for message in (note(0), NEWSLETTER, note(2)):
        server.add_message("INBOX", message, internal_date=WHEN)
    return server, "[Gmail]/All Mail" if gmail else "INBOX"


@pytest.mark.parametrize(
    ("gmail", "version"),
    [
        pytest.param(False, 9, id="before-0010"),
        pytest.param(True, 9, id="before-0010-gmail"),
        pytest.param(True, 10, id="before-0011-gmail"),
    ],
)
def test_a_minimal_row_cached_before_gets_what_the_minimal_fetch_reads_at_the_retry(
    cache: sqlite3.Connection,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
    gmail: bool,
    version: int,
) -> None:
    """A minimal row cached before the minimal fetch read what threads a message holds none of
    it: none of its header before 0010, and no X-GM-THRID before 0011. Its columns can't tell it
    from a row whose header names nothing; the version of the minimal fetch, which it lacks,
    does (#242). A quiet sync asks nothing for it: one STATUS per folder (D15). The next sync
    that examines its folder with the retry due asks for its header row, which still can't be
    read, then for it alone with the minimal fetch, which fills it in place: the same row and
    identity as a minimal row cached now, the message present, the sweep complete. A day later
    the retry asks for its header row again, but nothing more."""
    server, folder = minimal_server(gmail=gmail)

    def doctor(session: FakeImapSession) -> Doctored:
        return Doctored(session, drop_rows={2})

    assert run(server, cache, clock, doctor=doctor).swept
    now = the_minimal_row(cache)
    cached_before(cache, version)
    before = the_minimal_row(cache)
    assert (before["minimal_gm_thrid"], before["minimal_fetch"]) == (None, None)
    assert (before["minimal_refs"] is None) == (version == 9)
    clock.advance(HEADER_RETRY_INTERVAL)
    server.calls.clear()

    assert run(server, cache, clock, doctor=doctor).swept
    commands = [call.command for call in server.calls if call.command is not None]
    assert commands == ["LIST", *["STATUS"] * (3 if gmail else 5), "LOGOUT"]
    assert dict(the_minimal_row(cache)) == dict(before)

    server.add_message("INBOX", note(3), internal_date=WHEN)
    server.calls.clear()
    with caplog.at_level(logging.INFO, logger="mail_archive"):
        result = run(server, cache, clock, doctor=doctor)

    assert result.swept and not failed(result)
    assert [call.uids for call in server.calls.matching("fetch_headers")] == [(4,), (2,)]
    assert [call.uids for call in server.calls.matching("fetch_identities")] == [(2,)]
    after = the_minimal_row(cache)
    assert {key: after[key] for key in after.keys() if key != "thread"} == {
        key: now[key] for key in now.keys() if key != "thread"
    }
    assert after["minimal_refs"] is not None
    assert (after["minimal_gm_thrid"] is not None) == gmail
    assert present_in(cache, "<menu-october@lea.example.net>") == [folder]
    said = f"fetched the minimal rows an earlier version cached in {folder} again: filled 1 of 1"
    assert said in caplog.text

    clock.advance(HEADER_RETRY_INTERVAL)
    server.add_message("INBOX", note(4), internal_date=WHEN)
    server.calls.clear()
    assert run(server, cache, clock, doctor=doctor).swept
    assert [call.uids for call in server.calls.matching("fetch_headers")] == [(5,), (2,)]
    assert server.calls.count("fetch_identities") == 0


def another_identity(row: IdentityRow) -> IdentityRow:
    """Give an identity row another Message-ID, and so another identity off Gmail.

    Args:
        row: The row.

    Returns:
        The row, changed.
    """
    return dataclasses.replace(row, message_id="<another@example.com>")


def unstorable_identity(row: IdentityRow) -> IdentityRow:
    """Give an identity row a size too large to store, which its identity needs.

    Args:
        row: The row.

    Returns:
        The row, changed.
    """
    return dataclasses.replace(row, size=2**64)


@pytest.mark.parametrize(
    ("change", "logged"),
    [
        pytest.param({"drop_identities": {2}}, None, id="left-out"),
        pytest.param(
            {"identities": another_identity},
            "UID 2 of INBOX keeps its minimal row as it was: the minimal fetch gives it another "
            "identity",
            id="another-identity",
        ),
        pytest.param({"identities": unstorable_identity}, None, id="unstorable"),
        pytest.param({}, "the server refused the minimal fetch again in INBOX", id="refused"),
    ],
)
def test_a_minimal_row_cached_before_that_the_minimal_fetch_cant_fill_stays_as_it_was(
    cache: sqlite3.Connection,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
    change: dict[str, object],
    logged: str | None,
) -> None:
    """A minimal fetch that leaves the row out, gives it another identity, or one that can't be
    stored, or that the server refuses, changes nothing: the row stays as it was, its message
    present, and the folder and the sweep complete. It still lacks what the minimal fetch reads,
    so the next day's retry asks for it again, and fills it."""
    server, _ = minimal_server(gmail=False)
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2})).swept
    cached_before(cache, 9)
    before = the_minimal_row(cache)
    server.add_message("INBOX", note(3), internal_date=WHEN)
    if not change:
        server.fail("fetch_identities", folder="INBOX", error=ImapCommandError)
    server.calls.clear()

    with caplog.at_level(logging.WARNING, logger="mail_archive"):
        result = run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2}, **change))

    assert result.swept and not failed(result)
    assert [call.uids for call in server.calls.matching("fetch_identities")] == [(2,)]
    assert dict(the_minimal_row(cache)) == dict(before)
    assert present_in(cache, "<menu-october@lea.example.net>") == ["INBOX"]
    assert complete_sweep(cache) == stamp(clock)
    if logged is not None:
        assert logged in caplog.text
    assert LONE_SURROGATE not in caplog.text

    clock.advance(HEADER_RETRY_INTERVAL)
    server.add_message("INBOX", note(4), internal_date=WHEN)
    server.calls.clear()
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2})).swept
    assert [call.uids for call in server.calls.matching("fetch_identities")] == [(2,)]
    assert the_minimal_row(cache)["minimal_fetch"] == MINIMAL_FETCH


def test_a_minimal_fetch_again_that_drops_the_connection_waits_a_day_for_the_next(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A connection that drops during the retry's minimal fetch stops the sync, as it would
    anywhere: the minimal row stays as it was and its message present, and the next sync syncs
    the folder again without asking for it, since the retry's stamp is written first."""
    server, _ = minimal_server(gmail=False)
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2})).swept
    cached_before(cache, 9)
    before = the_minimal_row(cache)
    server.add_message("INBOX", note(3), internal_date=WHEN)
    server.fail("fetch_identities", folder="INBOX")  # A dropped connection, by default.

    result = run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2}))

    assert failed(result) == {"INBOX"} and not result.swept
    assert dict(the_minimal_row(cache)) == dict(before)
    assert folder_row(cache, "INBOX")["last_header_retry"] == stamp(clock)

    server.calls.clear()
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2})).swept
    assert server.calls.count("fetch_identities") == 0
    assert present_in(cache, "<menu-october@lea.example.net>") == ["INBOX"]


def test_a_minimal_row_cached_before_whose_header_row_now_reads_needs_no_minimal_fetch(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A minimal row cached before whose header row the retry reads becomes a header row, as
    any does, and the minimal fetch isn't asked for it."""
    server, _ = minimal_server(gmail=False)
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2})).swept
    cached_before(cache, 9)
    server.add_message("INBOX", note(3), internal_date=WHEN)
    server.calls.clear()

    assert run(server, cache, clock).swept

    assert [call.uids for call in server.calls.matching("fetch_headers")] == [(4,), (2,)]
    assert server.calls.count("fetch_identities") == 0
    (minimal,) = cache.execute(
        "SELECT count(*) FROM server_messages WHERE unreadable_headers = 1"
    ).fetchone()
    assert minimal == 0


# --- Gmail ------------------------------------------------------------------------------------


def test_gmail_sweeps_only_all_mail_trash_and_spam(cache: sqlite3.Connection, clock: Clock) -> None:
    """INBOX and labels are views of All Mail on Gmail, so only three folders are swept."""
    server = FakeImapServer(gmail=True)
    msgid = 1_800_000_000_000_000_111
    server.add_message(
        "INBOX", PLAIN, labels={"Receipts"}, gm_msgid=msgid, gm_thrid=7, internal_date=WHEN
    )
    server.add_message("[Gmail]/Trash", note(1), internal_date=WHEN)
    server.add_message("[Gmail]/Spam", note(2), internal_date=WHEN)

    result = run(server, cache, clock)

    assert result.swept
    assert {call.folder for call in server.calls.matching("STATUS")} == {
        "[Gmail]/All Mail",
        "[Gmail]/Spam",
        "[Gmail]/Trash",
    }
    assert {call.folder for call in server.calls.matching("EXAMINE")} == {
        "[Gmail]/All Mail",
        "[Gmail]/Spam",
        "[Gmail]/Trash",
    }
    (row,) = messages(cache, "[Gmail]/All Mail")
    assert row["gm_msgid"] == msgid
    assert row["gm_thrid"] == 7
    assert row["identity"] == f"gm:{msgid}"
    assert json.loads(row["labels"]) == ["Receipts", "\\Inbox"]
    swept = {r["name"]: r["swept"] for r in query(cache, "SELECT name, swept FROM folders")}
    assert swept["INBOX"] == swept["Receipts"] == swept["[Gmail]"] == 0
    assert swept["[Gmail]/All Mail"] == swept["[Gmail]/Trash"] == swept["[Gmail]/Spam"] == 1
    assert messages(cache, "INBOX") == []


def test_gmail_label_changes_arrive_with_the_flag_changes(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """Labeling a message in Gmail changes its row, through CHANGEDSINCE."""
    server = FakeImapServer(gmail=True)
    msgid = 1_800_000_000_000_000_222
    server.add_message("INBOX", PLAIN, gm_msgid=msgid, internal_date=WHEN)
    assert run(server, cache, clock).swept
    server.set_labels(msgid, {"\\Inbox", "Travel"})
    server.calls.clear()

    result = run(server, cache, clock)

    assert result.swept
    (all_mail,) = [f for f in result.folders if f.folder == "[Gmail]/All Mail"]
    assert all_mail.changed == 1
    assert json.loads(messages(cache, "[Gmail]/All Mail")[0]["labels"]) == ["Travel", "\\Inbox"]
    assert server.calls.count("fetch_changed_since") == 1


def test_gmail_trash_counts_as_on_the_server(cache: sqlite3.Connection, clock: Clock) -> None:
    """Mail deleted in Gmail moves to Trash, where the sweep still finds it."""
    server = FakeImapServer(gmail=True)
    msgid = 1_800_000_000_000_000_333
    server.add_message("INBOX", PLAIN, gm_msgid=msgid, internal_date=WHEN)
    assert run(server, cache, clock).swept
    (row,) = messages(cache, "[Gmail]/All Mail")
    server.expunge("[Gmail]/All Mail", [row["uid"]])  # Gmail moves it to Trash.

    assert run(server, cache, clock).swept

    assert messages(cache, "[Gmail]/All Mail") == []
    (trashed,) = messages(cache, "[Gmail]/Trash")
    assert trashed["identity"] == f"gm:{msgid}"


@pytest.mark.parametrize("folder", ["INBOX", "Receipts", "[Gmail]/Sent Mail"])
def test_gmail_views_cant_be_synced_alone(
    cache: sqlite3.Connection, clock: Clock, folder: str
) -> None:
    """On Gmail, sync --folder takes only the swept folders, and says which those are."""
    server = FakeImapServer(gmail=True)
    server.add_folder("Receipts")

    result = run(server, cache, clock, folder=folder)

    assert result.error is not None
    assert "[Gmail]/All Mail" in result.error
    assert server.calls.count("STATUS") == 0


def test_an_unknown_folder_cant_be_synced(cache: sqlite3.Connection, clock: Clock) -> None:
    """A folder the server doesn't list is an error, not an empty folder."""
    server = plain_server()

    result = run(server, cache, clock, folder="Nope")

    assert result.error is not None
    assert "Nope" in result.error
    assert server.calls.count("STATUS") == 0


# --- Progress and cancelling ------------------------------------------------------------------


def test_progress_is_reported_through_a_callback(cache: sqlite3.Connection, clock: Clock) -> None:
    """Each folder reports its start, each batch of headers, and its end."""
    server = FakeImapServer()
    for number in range(5):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    events: list[SyncEvent] = []

    run(server, cache, clock, folder="INBOX", progress=events.append, batch_size=2)

    assert events[0] == FolderStarted(ACCOUNT, "INBOX", 1, 1)
    assert events[1:4] == [
        HeadersFetched(ACCOUNT, "INBOX", 2, 5),
        HeadersFetched(ACCOUNT, "INBOX", 4, 5),
        HeadersFetched(ACCOUNT, "INBOX", 5, 5),
    ]
    (finished,) = events[4:]
    assert isinstance(finished, FolderFinished)
    assert finished.result.new == 5


def test_each_finished_event_keeps_what_its_round_found(
    cache: sqlite3.Connection, clock: Clock
) -> None:
    """A later round adds to the account's result for a folder, never to an event already sent.

    The TUI reads events in another thread, where a result that changed after it was sent would
    show a count that moves.
    """
    server = plain_server()
    server.add_message("INBOX", note(1), internal_date=WHEN)
    server.before(
        "fetch_headers",
        lambda: server.add_message("INBOX", note(2), internal_date=WHEN),
        folder="INBOX",
    )
    events: list[SyncEvent] = []

    result = run(server, cache, clock, progress=events.append)

    assert result.swept
    finished = [
        event.result
        for event in events
        if isinstance(event, FolderFinished) and event.result.folder == "INBOX"
    ]
    assert [round_result.new for round_result in finished] == [1, 1, 0]
    (inbox,) = [folder for folder in result.folders if folder.folder == "INBOX"]
    assert inbox.new == 2


def test_a_progress_callback_can_cancel_the_sync(cache: sqlite3.Connection, clock: Clock) -> None:
    """An exception from the callback stops the sync, as Ctrl-C does, leaving no partial batch."""
    server = FakeImapServer()
    for number in range(5):
        server.add_message("INBOX", note(number), internal_date=WHEN)

    class Cancelled(Exception):
        """The user cancelled."""

    def cancel_after_first_batch(event: SyncEvent) -> None:
        if isinstance(event, HeadersFetched):
            raise Cancelled

    with pytest.raises(Cancelled):
        run(server, cache, clock, progress=cancel_after_first_batch, batch_size=2)

    assert uids(cache, "INBOX") == [1, 2]
    assert folder_row(cache, "INBOX")["stale"] == 1
    assert account_sweep(cache) is None
    assert run(server, cache, clock).swept
    assert uids(cache, "INBOX") == [1, 2, 3, 4, 5]


def test_the_retry_reports_each_batch(cache: sqlite3.Connection, clock: Clock) -> None:
    """The daily retry reports each batch as it is done, after the new mail's, as that fetch does.

    So a retry over many batches keeps the progress moving, a batch the server refuses included.
    """
    server = plain_server()
    for number in range(5):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2, 3, 4})).swept
    server.add_message("INBOX", note(5), internal_date=WHEN)
    server.fail("fetch_headers", folder="INBOX", nth=3, error=ImapCommandError)  # The last batch.
    events: list[SyncEvent] = []

    run(server, cache, clock, folder="INBOX", progress=events.append, batch_size=2)

    assert events[:-1] == [
        FolderStarted(ACCOUNT, "INBOX", 1, 1),
        HeadersFetched(ACCOUNT, "INBOX", 1, 1),
        HeadersFetchedAgain(ACCOUNT, "INBOX", 2, 3),
        HeadersFetchedAgain(ACCOUNT, "INBOX", 3, 3),
    ]
    assert isinstance(events[-1], FolderFinished)
    assert [call.uids for call in server.calls.matching("fetch_headers")][-2:] == [(2, 3), (4,)]
    assert the_minimal_row(cache)["uid"] == 4


def test_a_progress_callback_can_cancel_the_retry(cache: sqlite3.Connection, clock: Clock) -> None:
    """An exception from the callback stops the retry between batches, as it stops any fetch.

    The batch done before it keeps its header rows, the rest stay minimal, and the folder stays
    stale. The retry already counts as the day's, so the next sync completes without it.
    """
    server = plain_server()
    for number in range(5):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    assert run(server, cache, clock, doctor=lambda s: Doctored(s, drop_rows={2, 3, 4})).swept
    server.add_message("INBOX", note(5), internal_date=WHEN)

    class Cancelled(Exception):
        """The user cancelled."""

    def cancel_after_first_retry_batch(event: SyncEvent) -> None:
        if isinstance(event, HeadersFetchedAgain):
            raise Cancelled

    with pytest.raises(Cancelled):
        run(server, cache, clock, progress=cancel_after_first_retry_batch, batch_size=2)

    assert [row["unreadable_headers"] for row in messages(cache, "INBOX")] == [0, 0, 0, 1, 0, 0]
    assert folder_row(cache, "INBOX")["stale"] == 1
    assert folder_row(cache, "INBOX")["last_header_retry"] == stamp(clock)
    server.calls.clear()
    assert run(server, cache, clock).swept
    assert server.calls.count("fetch_headers") == 0
    assert the_minimal_row(cache)["uid"] == 4


def test_the_batch_size_must_be_positive(cache: sqlite3.Connection, clock: Clock) -> None:
    """A batch of no messages would never finish."""
    with pytest.raises(ValueError, match="batch"):
        run(FakeImapServer(), cache, clock, batch_size=0)


# --- The per-account lock ---------------------------------------------------------------------


def test_a_second_sync_of_an_account_is_refused_at_once(tmp_path: Path) -> None:
    """While one sync holds an account's lock, another can't take it, but other accounts can."""
    with account_lock(tmp_path, "work"):
        with pytest.raises(SyncAlreadyRunning, match="work"):
            with account_lock(tmp_path, "work"):
                pass
        with account_lock(tmp_path, "personal"):
            pass
    with account_lock(tmp_path, "work"):  # Free again.
        pass
    assert (tmp_path / "work.lock").stat().st_mode & 0o777 == 0o600


def test_the_lock_holds_across_processes(tmp_path: Path) -> None:
    """The TUI and the CLI are separate processes; the lock keeps them apart."""
    script = textwrap.dedent(
        f"""
        import sys
        from pathlib import Path
        from mail_archive.core.sync import account_lock
        with account_lock(Path({str(tmp_path)!r}), "work"):
            print("held", flush=True)
            sys.stdin.readline()
        """
    )
    holder = subprocess.Popen(  # noqa: S603 - this interpreter, on a fixed script
        [sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    try:
        assert holder.stdout is not None and holder.stdin is not None
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(SyncAlreadyRunning):
            with account_lock(tmp_path, "work"):
                pass
        holder.stdin.write("\n")
        holder.stdin.flush()
        assert holder.wait(timeout=30) == 0
    finally:
        holder.kill()
        holder.wait()
        for stream in (holder.stdin, holder.stdout):
            if stream is not None:
                stream.close()
    with account_lock(tmp_path, "work"):
        pass


def test_the_lock_never_falls_back_to_a_soft_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without flock, a lock file would outlive a crash and stop every later sync, so it fails.

    filelock would otherwise fall back to a soft lock, which only its holder ever removes.
    """

    def no_flock(fd: int, operation: int) -> None:
        raise OSError(errno.ENOSYS, "flock isn't supported here")

    monkeypatch.setattr(fcntl, "flock", no_flock)

    with pytest.raises(OSError) as raised:
        with account_lock(tmp_path, "work"):
            pytest.fail("the lock was taken")
    assert raised.value.errno == errno.ENOSYS


@pytest.mark.parametrize("bad", ["", "../work", "Work", ".hidden", "a/b"])
def test_the_lock_takes_only_account_ids(tmp_path: Path, bad: str) -> None:
    """An account id is a slug; anything else could name a file outside the lock directory."""
    with pytest.raises(ValueError, match="account id"):
        with account_lock(tmp_path, bad):
            pass
