"""The archive job against the fake server: byte-exact copies, Gmail, resumes, crashes, the journal.

Every vault file must hold exactly the bytes ``BODY.PEEK[]`` returned, appear once, and never
be partial in ``cur/``, however the run ends (decisions D2 and D9).
"""

import dataclasses
import errno
import hashlib
import json
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mail_archive.core import bin as vault_bin
from mail_archive.core import jobs as jobs_module
from mail_archive.core import vault as vault_module
from mail_archive.core.db import CACHE, connect, transaction
from mail_archive.core.identity import message_identity
from mail_archive.core.imap import ImapCommandError
from mail_archive.core.jobs import (
    BATCH_SIZE,
    JOURNAL_BATCH,
    ArchiveProgress,
    JobState,
    load_job,
    pending_items,
    run_archive,
    start_archive,
)
from mail_archive.core.models import RawMessage
from mail_archive.core.sync import sync_account
from mail_archive.core.vault import MAILDIR, Vault, doctor, open_vault, rebuild_index
from mail_archive.demo.fake_server import FakeImapServer, FakeImapSession
from mail_archive.demo.generator import AccountShape
from tests.archiving import (
    ACCOUNT,
    archive,
    bases,
    generated_server,
    sync,
    temporary_files,
    vault_files,
)
from tests.messages import INVOICE, MESSAGE_ID_CASES, NEWSLETTER, PLAIN, note

WHEN = datetime(2026, 9, 24, 7, 30, tzinfo=UTC)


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
def vault(tmp_path: Path) -> Vault:
    """A new, empty vault.

    Returns:
        The vault.
    """
    return open_vault(tmp_path / "vault", create=True)


@pytest.fixture
def vault_db(vault: Vault) -> Iterator[sqlite3.Connection]:
    """The vault's vault.db.

    Yields:
        Its connection.
    """
    connection = vault.open_db()
    yield connection
    connection.close()


def plain_server(messages: int = 0) -> FakeImapServer:
    """A plain IMAP server with Archive, Sent, Junk and Trash, and some notes in INBOX.

    Args:
        messages: How many notes to put in INBOX.

    Returns:
        The server.
    """
    server = FakeImapServer()
    server.add_folder("Archive")
    server.add_folder("Sent", special_use="\\Sent")
    server.add_folder("Junk", special_use="\\Junk")
    server.add_folder("Trash", special_use="\\Trash")
    for number in range(messages):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    return server


def peek(server: FakeImapServer, folder: str) -> dict[int, bytes]:
    """Fetch every message in a folder, as BODY.PEEK[] returns it, in a session of its own.

    Args:
        server: The server.
        folder: The folder.

    Returns:
        Each message's bytes, by UID.
    """
    with server.connect() as session:
        session.examine(folder)
        return {raw.uid: raw.data for raw in session.fetch_messages(session.search_all_uids())}


def rows(vault_db: sqlite3.Connection, sql: str, *args: object) -> list[tuple]:
    """Run a query on vault.db.

    Args:
        vault_db: vault.db.
        sql: The query.
        *args: Its parameters.

    Returns:
        The rows.
    """
    return vault_db.execute(sql, args).fetchall()


class Sizes:
    """A fake session whose fetch_messages answers are rewritten, as no fake server does."""

    def __init__(
        self, session: FakeImapSession, rewrite: Callable[[RawMessage, int], RawMessage]
    ) -> None:
        """Wrap a session.

        Args:
            session: The fake session.
            rewrite: Rewrites each message fetched, given how many times its UID was fetched.
        """
        self._session = session
        self._rewrite = rewrite
        self.fetches: dict[int, int] = {}

    def __getattr__(self, name: str) -> object:
        """Pass every other call to the fake session.

        Args:
            name: The attribute.

        Returns:
            The fake session's attribute.
        """
        return getattr(self._session, name)

    def fetch_messages(self, uids: Iterable[int]) -> list[RawMessage]:
        """Fetch, then rewrite each message.

        Args:
            uids: The UIDs.

        Returns:
            The rewritten messages.
        """
        result = []
        for raw in self._session.fetch_messages(uids):
            self.fetches[raw.uid] = self.fetches.get(raw.uid, 0) + 1
            result.append(self._rewrite(raw, self.fetches[raw.uid]))
        return result


def archive_with(
    session: object,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    **options: object,
) -> jobs_module.ArchiveResult:
    """Plan an archive of the whole account, then run it on a given session.

    Args:
        session: The session.
        cache: The cache.
        vault: The vault.
        vault_db: vault.db.
        **options: Passed to run_archive.

    Returns:
        What the run did.
    """
    plan = start_archive(vault, vault_db, cache, ACCOUNT)
    assert plan.job is not None
    return run_archive(session, vault, vault_db, plan, **options)  # type: ignore[arg-type]


# --- Byte-exact copies, with provenance -------------------------------------------------------


def test_archived_files_are_byte_identical_to_body_peek(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Each file holds exactly what BODY.PEEK[] returns, CRLF and all, named as D2 says."""
    server = plain_server()
    server.add_message("INBOX", PLAIN, flags={"\\Seen", "\\Answered"}, internal_date=WHEN)
    server.add_message("INBOX", NEWSLETTER, flags={"$Forwarded", "\\Flagged"}, internal_date=WHEN)
    server.add_message("Archive", INVOICE, flags={"\\Draft", "\\Deleted"}, internal_date=WHEN)
    sync(server, cache)

    result = archive(server, cache, vault, vault_db)

    assert result is not None
    assert (result.archived, result.already, result.failed, result.state) == (3, 0, 0, "done")
    assert result.bytes == len(PLAIN) + len(NEWSLETTER) + len(INVOICE)
    assert vault_files(vault) == {
        f"{ACCOUNT}/Archive/cur/1700000002-1:2,DT.eml": peek(server, "Archive")[1],
        f"{ACCOUNT}/INBOX/cur/1700000001-1:2,RS.eml": peek(server, "INBOX")[1],
        f"{ACCOUNT}/INBOX/cur/1700000001-2:2,FP.eml": peek(server, "INBOX")[2],
    }
    assert peek(server, "INBOX")[1] == PLAIN  # What was delivered, byte for byte.


def test_each_vault_row_records_where_the_file_came_from(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Account, folder, UIDVALIDITY, UID, Message-ID, sha256, sizes, file name and dates."""
    server = plain_server()
    server.add_message("INBOX", PLAIN, flags={"\\Seen"}, internal_date=WHEN)
    sync(server, cache)
    archive(server, cache, vault, vault_db, clock=lambda: WHEN + timedelta(days=1))

    (row,) = rows(
        vault_db,
        "SELECT m.account, f.name, f.path, m.uidvalidity, m.uid, m.gm_msgid, m.message_id, "
        "m.identity, m.rfc822_size, m.size, m.sha256, m.file_name, m.internal_date, m.labels, "
        "m.archived_at, m.server_gone_at FROM messages m JOIN folders f ON f.id = m.folder_id",
    )
    assert row == (
        ACCOUNT,
        "INBOX",
        "INBOX",
        1700000001,
        1,
        None,
        "<lunch-friday@example.com>",
        message_identity(gm_msgid=None, message_id="<lunch-friday@example.com>", size=len(PLAIN)),
        len(PLAIN),
        len(PLAIN),
        hashlib.sha256(PLAIN).hexdigest(),
        "1700000001-1:2,S.eml",
        int(WHEN.timestamp()),
        None,
        int((WHEN + timedelta(days=1)).timestamp()),
        None,
    )
    cached = cache.execute("SELECT identity FROM server_messages").fetchone()
    assert cached == (row[7],)  # The vault copy's identity matches the server copy's.


@pytest.mark.parametrize("gmail", [False, True], ids=["imap", "gmail"])
def test_a_vault_copy_has_its_header_rows_message_id_whichever_one_envelope_reports(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection, gmail: bool
) -> None:
    """Each vault row holds the Message-ID and the identity of its message's cache row.

    The server's ENVELOPE reports the last of two Message-ID fields, as Dovecot's does, but the
    header rows take the first, as the vault reads it from the bytes, so they agree for every
    way of writing the fields, and "only copy" (#6) can match each copy to its server copy. On
    Gmail the identity is the X-GM-MSGID, and the Message-ID columns agree too.
    """
    server = FakeImapServer(gmail=gmail, envelope_message_id="last")
    for raw, _ in MESSAGE_ID_CASES.values():
        server.add_message("INBOX", raw, internal_date=WHEN)
    assert sync(server, cache).swept

    result = archive(server, cache, vault, vault_db)

    assert result is not None
    assert (result.archived, result.failed) == (len(MESSAGE_ID_CASES), 0)
    folder = "[Gmail]/All Mail" if gmail else "INBOX"
    cached = cache.execute(
        "SELECT m.uid, m.message_id, m.identity FROM server_messages m "
        "JOIN folders f ON f.id = m.folder_id WHERE f.name = ? ORDER BY m.uid",
        (folder,),
    ).fetchall()
    assert rows(vault_db, "SELECT uid, message_id, identity FROM messages ORDER BY uid") == cached
    expected = [message_id for _, message_id in MESSAGE_ID_CASES.values()]
    assert [message_id for _, message_id, _ in cached] == expected


@pytest.mark.parametrize("shape", [AccountShape.IMAP, AccountShape.GMAIL])
def test_generated_mail_with_its_edge_cases_archives_byte_for_byte(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection, shape: AccountShape
) -> None:
    """Broken charsets, raw 8-bit headers, control characters and a 10 MiB attachment too."""
    server, messages = generated_server(shape, seed=4)
    assert sync(server, cache).swept
    result = archive(server, cache, vault, vault_db)
    assert result is not None and result.failed == 0
    archived = sorted(vault_files(vault).values())
    if shape is AccountShape.GMAIL:
        expected = [m.raw for m in messages if m.folder == "[Gmail]/All Mail"]
    else:
        expected = [m.raw for m in messages]
    assert archived == sorted(expected)
    assert doctor(vault, vault_db).problems == 0


def test_nested_and_non_ascii_folders_archive_into_nested_directories(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The hierarchy delimiter becomes nested directories, whatever it is."""
    server = FakeImapServer(delimiter=".")
    server.add_folder("Clients.Café Rosière")
    server.add_folder("Clients.a/b")
    server.add_message("Clients.Café Rosière", PLAIN, internal_date=WHEN)
    server.add_message("Clients.a/b", INVOICE, internal_date=WHEN)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    assert sorted(vault_files(vault)) == [
        f"{ACCOUNT}/Clients/Café Rosière/cur/1700000003-1:2,.eml",  # Clients itself is ...002.
        f"{ACCOUNT}/Clients/a%2Fb/cur/1700000004-1:2,.eml",
    ]


def test_archiving_again_fetches_nothing_and_changes_nothing(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Archiving the same message twice is harmless: the second run has nothing to do."""
    server = plain_server(3)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    before = vault_files(vault)
    server.calls.clear()

    assert archive(server, cache, vault, vault_db) is None
    assert server.calls.count() == 0
    assert vault_files(vault) == before


def test_flags_that_changed_since_the_archive_dont_make_a_second_file(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A message's file is found by UIDVALIDITY and UID, whatever its flags are now."""
    server = plain_server(1)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    server.set_flags("INBOX", 1, {"\\Seen"})
    vault_db.execute("DELETE FROM job_items")
    vault_db.execute("DELETE FROM jobs")
    vault_db.execute("DELETE FROM messages")  # As if the record were lost after the write.
    sync(server, cache)

    result = archive(server, cache, vault, vault_db)

    assert result is not None and result.archived == 1
    assert list(vault_files(vault)) == [f"{ACCOUNT}/INBOX/cur/1700000001-1:2,.eml"]
    assert rows(vault_db, "SELECT file_name FROM messages") == [("1700000001-1:2,.eml",)]


# --- Gmail ------------------------------------------------------------------------------------


def gmail_server() -> FakeImapServer:
    """A Gmail server with a message in INBOX and a user label, and one in INBOX alone.

    Returns:
        The server.
    """
    server = FakeImapServer(gmail=True)
    server.add_message("INBOX", PLAIN, labels={"Receipts"}, gm_msgid=101, internal_date=WHEN)
    server.add_message("INBOX", INVOICE, gm_msgid=102, internal_date=WHEN)
    server.add_message("[Gmail]/Trash", NEWSLETTER, gm_msgid=103, internal_date=WHEN)
    return server


def _as_if_every_folder_were_swept(server: FakeImapServer, cache: sqlite3.Connection) -> None:
    """Give the cache rows for Gmail's INBOX and labels, as a sync of every folder would.

    Sync on Gmail sweeps only All Mail, Trash and Spam, so the cache never holds a message's
    INBOX or label rows; without them, a test that a message in both is archived once would
    pass whatever archive did with them.

    Args:
        server: The Gmail server.
        cache: The cache, synced.
    """
    columns = [
        name
        for _, name, *_ in cache.execute("PRAGMA table_info(server_messages)")
        if name not in {"id", "folder_id", "uidvalidity", "uid"}
    ]
    for name in ("INBOX", "Receipts"):
        folder_id = cache.execute(
            "UPDATE folders SET swept = 1 WHERE name = ? RETURNING id", (name,)
        ).fetchone()[0]
        with server.connect() as session:
            uidvalidity = session.examine(name).uidvalidity
            rows = session.fetch_headers(session.search_all_uids())
        for row in rows:
            cache.execute(
                f"INSERT INTO server_messages (folder_id, uidvalidity, uid, {', '.join(columns)}) "  # noqa: S608
                f"SELECT ?, ?, ?, {', '.join(columns)} FROM server_messages WHERE gm_msgid = ? "
                "AND folder_id = (SELECT id FROM folders WHERE special_use = ?)",
                (folder_id, uidvalidity, row.uid, row.gm_msgid, "\\All"),
            )


def test_gmail_archives_a_message_in_inbox_and_a_label_once(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """One copy per X-GM-MSGID, from All Mail, with its labels in vault.db (D2).

    The cache holds the message in All Mail, INBOX and its label, as a sync of every folder
    would leave it, so that taking it from INBOX or the label, or more than once, would show.
    """
    server = gmail_server()
    sync(server, cache)
    _as_if_every_folder_were_swept(server, cache)
    counted = cache.execute("SELECT count(*) FROM server_messages WHERE gm_msgid = 101")
    assert counted.fetchone() == (3,)  # All Mail, INBOX and Receipts.

    result = archive(server, cache, vault, vault_db)

    assert result is not None and result.archived == 2
    assert sorted(vault_files(vault)) == [
        f"{ACCOUNT}/[Gmail]/All Mail/cur/1700000003-1:2,.eml",
        f"{ACCOUNT}/[Gmail]/All Mail/cur/1700000003-2:2,.eml",
    ]
    compact = {"separators": (",", ":")}
    assert rows(vault_db, "SELECT gm_msgid, labels, identity FROM messages ORDER BY gm_msgid") == [
        (101, json.dumps(["Receipts", "\\Inbox"], **compact), "gm:101"),
        (102, json.dumps(["\\Inbox"], **compact), "gm:102"),
    ]
    fetched_from = {call.folder for call in server.calls.matching("fetch_messages")}
    assert fetched_from == {"[Gmail]/All Mail"}  # Not INBOX, not the label, not Trash.


def test_gmail_finds_all_mail_by_its_flag_not_its_name(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """All Mail's name is localized, so it is found by \\All."""
    server = gmail_server()
    with server.connect() as session:

        class Localized:
            """Gmail in German: All Mail is Alle Nachrichten."""

            def __getattr__(self, name: str) -> object:
                return getattr(session, name)

            def list_folders(self) -> list:
                return [
                    dataclasses.replace(folder, name="[Gmail]/Alle Nachrichten")
                    if folder.special_use == "\\All"
                    else folder
                    for folder in session.list_folders()
                ]

            def status(self, folder: str) -> object:
                return session.status(_real(folder))

            def examine(self, folder: str) -> object:
                return session.examine(_real(folder))

        def _real(folder: str) -> str:
            return "[Gmail]/All Mail" if folder == "[Gmail]/Alle Nachrichten" else folder

        from mail_archive.core.sync import sync_account

        sync_account(Localized(), cache, ACCOUNT)  # type: ignore[arg-type]
        archive_with(Localized(), cache, vault, vault_db)
    assert sorted(vault_files(vault)) == [
        f"{ACCOUNT}/[Gmail]/Alle Nachrichten/cur/1700000003-1:2,.eml",
        f"{ACCOUNT}/[Gmail]/Alle Nachrichten/cur/1700000003-2:2,.eml",
    ]


def test_gmail_dedupes_on_x_gm_msgid_before_fetching_bodies(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """After All Mail is renumbered, its messages aren't fetched again: their ids are known."""
    server = gmail_server()
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    server.reset_uidvalidity("[Gmail]/All Mail")
    sync(server, cache)
    server.calls.clear()

    assert archive(server, cache, vault, vault_db) is None
    assert server.calls.count("fetch_messages") == 0
    assert len(vault_files(vault)) == 2


def test_gmail_dedupes_when_resuming_a_job_too(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A job's items whose X-GM-MSGID reached the vault meanwhile aren't fetched."""
    server = gmail_server()
    sync(server, cache)
    plan = start_archive(vault, vault_db, cache, ACCOUNT)
    assert plan.job is not None
    vault_db.execute("UPDATE jobs SET params = '{}' WHERE id = ?", (plan.job.id,))
    archive(server, cache, vault, vault_db)  # Another job archives everything.
    server.calls.clear()
    with server.connect() as session:
        result = run_archive(session, vault, vault_db, plan)  # The job, read again.
    assert (result.already, result.archived) == (2, 0)
    assert server.calls.count("fetch_messages") == 0


# --- Gmail's conversations, kept with the mail (#157) -----------------------------------------


def gmail_conversations() -> FakeImapServer:
    """A Gmail server with a conversation of two messages in INBOX, and a message of another
    conversation, which All Mail holds under UIDs 1, 2 and 3.

    Returns:
        The server.
    """
    server = FakeImapServer(gmail=True)
    for gm_msgid, gm_thrid, raw in ((101, 7, PLAIN), (102, 7, INVOICE), (103, 9, NEWSLETTER)):
        server.add_message(
            "[Gmail]/All Mail",
            raw,
            labels={"\\Inbox"},
            gm_msgid=gm_msgid,
            gm_thrid=gm_thrid,
            internal_date=WHEN,
        )
    return server


def leave_gmail(server: FakeImapServer, uid: int) -> None:
    """Delete a message from Gmail for good, by its UID in All Mail, as a delete and emptying
    Trash do; Trash holds nothing else."""
    server.expunge("[Gmail]/All Mail", [uid])  # Gmail's delete: to Trash.
    with server.connect() as session:
        session.examine("[Gmail]/Trash")
        in_trash = session.search_all_uids()
    server.expunge("[Gmail]/Trash", in_trash)  # Trash emptied: gone for good.


#: Each Gmail row's X-GM-MSGID and X-GM-THRID, as vault.db records them.
GMAIL_IDS = "SELECT gm_msgid, gm_thrid FROM messages ORDER BY gm_msgid"

#: What :func:`gmail_conversations` holds, by X-GM-MSGID and X-GM-THRID.
CONVERSATIONS = [(101, 7), (102, 7), (103, 9)]


def test_on_gmail_an_archive_records_each_messages_x_gm_thrid(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Each Gmail message's X-GM-THRID, its conversation, as sync cached it, goes into the
    journal with its item and into vault.db with its copy, since nothing can tell it once the
    message has left Gmail (#157); off Gmail neither holds one."""
    server = gmail_conversations()
    sync(server, cache)

    archive(server, cache, vault, vault_db)

    assert rows(vault_db, GMAIL_IDS) == CONVERSATIONS
    items = "SELECT gm_msgid, gm_thrid FROM job_items ORDER BY gm_msgid"
    assert rows(vault_db, items) == CONVERSATIONS
    plain = plain_server(2)
    sync(plain, cache, "home")
    archive(plain, cache, vault, vault_db, "home")
    assert rows(vault_db, "SELECT DISTINCT gm_thrid FROM messages WHERE account = 'home'") == [
        (None,)
    ]


def test_on_gmail_a_minimal_rows_x_gm_thrid_is_recorded_too(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A message whose header row sync couldn't read has the X-GM-THRID the minimal fetch read
    (#242), which its vault copy records as a header row's (#157)."""
    server = gmail_conversations()
    with server.connect() as session:
        reading = Unreadable(session, frozenset({2}))  # The invoice, in All Mail.
        assert sync_account(reading, cache, ACCOUNT).swept  # type: ignore[arg-type]
    held = "SELECT unreadable_headers, minimal_gm_thrid FROM server_messages WHERE gm_msgid = 102"
    assert rows(cache, held) == [(1, 7)]

    archive(server, cache, vault, vault_db)

    assert rows(vault_db, GMAIL_IDS) == CONVERSATIONS


def test_a_job_resumed_once_cache_db_is_gone_records_its_items_x_gm_thrid(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection, tmp_path: Path
) -> None:
    """A job resumed once cache.db is gone records each message's X-GM-THRID from its item,
    as it records the rest, since resuming never depends on the header cache (#157)."""
    server = gmail_conversations()
    sync(server, cache)
    plan = start_archive(vault, vault_db, cache, ACCOUNT)
    assert plan.job is not None and plan.pending == 3

    with closing(connect(tmp_path / "new-cache.db", CACHE)) as new:
        resumed = start_archive(vault, vault_db, new, ACCOUNT)
    assert resumed.resumed and resumed.job == plan.job
    with server.connect() as session:
        result = run_archive(session, vault, vault_db, resumed)

    assert result.archived == 3
    assert rows(vault_db, GMAIL_IDS) == CONVERSATIONS


@pytest.mark.parametrize("reset", [False, True], ids=["as-cached", "after-a-reset"])
def test_on_gmail_an_archive_fills_in_the_x_gm_thrid_of_rows_archived_before(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection, reset: bool
) -> None:
    """A Gmail row archived before vault.db kept its X-GM-THRID gets it at the start of an
    archive of the account, whatever it selects, from the header cache's rows of its message,
    found by its X-GM-MSGID, after All Mail's UIDVALIDITY changed too, which its row's numbers
    no longer find; with nothing fetched, and once. It counts apart from what rebuild-index
    couldn't restore, which no rebuild-index left here (#157)."""
    server = gmail_conversations()
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    vault_db.execute("UPDATE messages SET gm_thrid = NULL")  # As a vault.db from before 0012.
    if reset:
        server.reset_uidvalidity("[Gmail]/All Mail")
        sync(server, cache)
    server.calls.clear()

    plan = start_archive(vault, vault_db, cache, ACCOUNT, folder="[Gmail]/All Mail")

    assert (plan.job, plan.filled, plan.filled_threads) == (None, 0, 3)
    assert len(server.calls) == 0
    assert rows(vault_db, GMAIL_IDS) == CONVERSATIONS
    again = start_archive(vault, vault_db, cache, ACCOUNT)
    assert (again.filled, again.filled_threads) == (0, 0)  # Once is enough.


def test_a_gmail_row_whose_message_no_cache_db_left_has_keeps_no_x_gm_thrid(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection, tmp_path: Path
) -> None:
    """A Gmail row archived before vault.db kept its X-GM-THRID, whose message left Gmail before
    this cache.db was made, has none to get: it keeps none, and its copy threads by its own
    headers (#103), while the rows whose messages the cache has get theirs (#157)."""
    server = gmail_conversations()
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    vault_db.execute("UPDATE messages SET gm_thrid = NULL")  # As a vault.db from before 0012.
    leave_gmail(server, 3)  # The newsletter.

    with closing(connect(tmp_path / "new-cache.db", CACHE)) as new:
        sync(server, new)
        assert start_archive(vault, vault_db, new, ACCOUNT).filled_threads == 2
        assert start_archive(vault, vault_db, new, ACCOUNT).filled_threads == 0

    assert rows(vault_db, GMAIL_IDS) == [(101, 7), (102, 7), (103, None)]


def test_on_gmail_a_row_given_only_its_x_gm_thrid_by_its_place_counts_with_the_threads(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A row archived before vault.db kept its X-GM-THRID, of a message whose headers sync
    couldn't read, lacks its date and labels for good, so the fill-in by folder and UID takes
    it up; it takes only its X-GM-THRID there, which counts with the X-GM-THRIDs filled in,
    never with what rebuild-index couldn't restore (#157)."""
    server = gmail_conversations()
    with server.connect() as session:
        reading = Unreadable(session, frozenset({2}))  # The invoice, in All Mail.
        assert sync_account(reading, cache, ACCOUNT).swept  # type: ignore[arg-type]
    archive(server, cache, vault, vault_db)
    vault_db.execute("UPDATE messages SET gm_thrid = NULL")  # As a vault.db from before 0012.
    lacking = "SELECT gm_msgid FROM messages WHERE internal_date IS NULL AND labels IS NULL"
    assert rows(vault_db, lacking) == [(102,)]

    plan = start_archive(vault, vault_db, cache, ACCOUNT)

    assert (plan.job, plan.filled, plan.filled_threads) == (None, 0, 3)
    assert rows(vault_db, GMAIL_IDS) == CONVERSATIONS


def test_on_gmail_rebuild_index_keeps_what_the_files_cant_tell(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """rebuild-index keeps a Gmail row's X-GM-MSGID, X-GM-THRID and labels, which the file can't
    tell, even with no header cache to fill them in from (#157)."""
    server = gmail_conversations()
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    kept = "SELECT file_name, gm_msgid, gm_thrid, labels FROM messages ORDER BY gm_msgid"
    before = rows(vault_db, kept)
    assert [thrid for _, _, thrid, _ in before] == [7, 7, 9]

    report = rebuild_index(vault, vault_db)

    assert (report.files, report.added) == (3, 0)
    assert rows(vault_db, kept) == before


# --- What the server reports ------------------------------------------------------------------


def test_a_size_that_disagrees_with_the_bytes_means_a_second_fetch(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Bytes that come back the same are archived as sent, with a warning (docs/PLAN.md §10)."""
    server = plain_server(2)
    sync(server, cache)
    with server.connect() as session:
        doctored = Sizes(
            session,
            lambda raw, _: dataclasses.replace(raw, size=raw.size + 7) if raw.uid == 1 else raw,
        )
        with caplog.at_level(logging.WARNING, "mail_archive.core.jobs"):
            result = archive_with(doctored, cache, vault, vault_db)
    assert (result.archived, result.failed, result.size_mismatches) == (2, 0, 1)
    assert doctored.fetches == {1: 2, 2: 1}
    assert sorted(vault_files(vault).values()) == sorted(peek(server, "INBOX").values())
    assert "the same bytes both times" in caplog.text
    # The size recorded, and the one the identity embeds, is what the server reported.
    reported = rows(vault_db, "SELECT rfc822_size, size, identity FROM messages WHERE uid = 1")
    size = len(note(0)) + 7
    identity = message_identity(gm_msgid=None, message_id="<note-0@example.com>", size=size)
    assert reported == [(size, len(note(0)), identity)]


def test_a_second_fetch_whose_bytes_match_its_size_is_archived(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The first fetch came back short; the second, whole, is what's kept."""
    server = plain_server(1)
    sync(server, cache)
    with server.connect() as session:
        doctored = Sizes(
            session,
            lambda raw, count: dataclasses.replace(raw, data=raw.data[:10]) if count == 1 else raw,
        )
        result = archive_with(doctored, cache, vault, vault_db)
    assert result.archived == 1
    assert list(vault_files(vault).values()) == [note(0)]


def test_bytes_that_change_each_fetch_are_never_archived(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A size mismatch is neither a pass nor a failure; bytes that won't hold still fail, and
    the log and the reason both say that a later archive job tries the message again."""
    server = plain_server(1)
    sync(server, cache)
    with server.connect() as session:
        doctored = Sizes(
            session,
            lambda raw, count: dataclasses.replace(raw, data=raw.data + b"x" * count),
        )
        with caplog.at_level(logging.WARNING, "mail_archive.core.jobs"):
            result = archive_with(doctored, cache, vault, vault_db)
    assert (result.archived, result.failed) == (0, 1)
    assert "different bytes each time" in result.problems[0][2]
    assert "a later archive job tries it again" in result.problems[0][2]
    assert "it isn't archived now, and a later archive job tries it again" in caplog.text
    assert vault_files(vault) == {}
    assert archive(server, cache, vault, vault_db) is not None  # A later run tries it again.
    assert list(vault_files(vault).values()) == [note(0)]


def test_a_uidvalidity_change_since_the_sync_skips_the_folder(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Its UIDs may name other messages now, so nothing is fetched under them."""
    server = plain_server(2)
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    sync(server, cache)
    server.reset_uidvalidity("INBOX")
    server.calls.clear()

    result = archive(server, cache, vault, vault_db)

    assert result is not None
    assert result.folders["INBOX"].skipped == 2
    assert result.folders["Archive"].archived == 1
    assert all(call.folder != "INBOX" for call in server.calls.matching("fetch_messages"))
    assert "UIDVALIDITY changed" in result.problems[0][2]
    sync(server, cache)
    assert archive(server, cache, vault, vault_db) is not None
    assert len(vault_files(vault)) == 3


def test_a_uidvalidity_reset_never_duplicates_or_touches_vault_files(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Messages renumbered by a reset are known by their bytes, and their files stay as named."""
    server = plain_server(2)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    before = vault_files(vault)
    server.reset_uidvalidity("INBOX")
    server.add_message("INBOX", PLAIN, internal_date=WHEN)
    sync(server, cache)

    result = archive(server, cache, vault, vault_db)

    assert result is not None and (result.archived, result.already) == (1, 2)
    after = vault_files(vault)
    assert {name: after[name] for name in before} == before  # Not renamed, not changed.
    assert len(after) == 3
    server.calls.clear()
    assert archive(server, cache, vault, vault_db) is None  # And not fetched every time after.
    assert server.calls.count("fetch_messages") == 0


def test_mail_gone_since_the_sync_is_skipped_quietly(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Another client expunged it: it isn't a failure, and the rest archive."""
    server = plain_server(3)
    sync(server, cache)
    server.expunge("INBOX", [2])

    result = archive(server, cache, vault, vault_db)

    assert result is not None
    assert (result.archived, result.skipped, result.problems) == (2, 1, [])
    assert result.state is JobState.DONE


def test_a_folder_the_server_wont_open_fails_only_its_messages(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A NO for EXAMINE, or for a fetch, fails those messages and the job goes on."""
    server = plain_server(2)
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    server.add_message("Sent", PLAIN, internal_date=WHEN)
    sync(server, cache)
    server.fail("examine", folder="Archive", error=ImapCommandError("NO not today"))
    server.fail("fetch_messages", folder="Sent", error=ImapCommandError("NO busy"))

    result = archive(server, cache, vault, vault_db)

    assert result is not None
    assert (result.archived, result.failed) == (2, 2)
    assert {folder for folder, _, _ in result.problems} == {"Archive", "Sent"}
    assert result.state is JobState.DONE


class Scripted:
    """A fake session whose fetches the test answers, as no fake server does.

    Attributes:
        fetches: The UIDs of each fetch asked for, in order.
    """

    def __init__(
        self,
        session: object,
        *,
        refuse: Callable[[tuple[int, ...]], bool] = lambda uids: False,
        leave_out: frozenset[int] = frozenset(),
        search_refused: bool = False,
    ) -> None:
        """Wrap a session.

        Args:
            session: The session, or another wrapper.
            refuse: Says whether the server answers NO to a fetch of these UIDs.
            leave_out: UIDs that replies leave out, as an adapter does with one it can't read.
            search_refused: Whether the server answers NO to UID SEARCH.
        """
        self._session = session
        self._refuse = refuse
        self._leave_out = leave_out
        self._search_refused = search_refused
        self.fetches: list[tuple[int, ...]] = []

    def __getattr__(self, name: str) -> object:
        """Pass every other call to the wrapped session.

        Args:
            name: The attribute.

        Returns:
            The wrapped session's attribute.
        """
        return getattr(self._session, name)

    def fetch_messages(self, uids: Iterable[int]) -> list[RawMessage]:
        """Fetch, unless refused, leaving some out.

        Args:
            uids: The UIDs.

        Returns:
            The messages.

        Raises:
            ImapCommandError: If the fetch is refused.
        """
        wanted = tuple(uids)
        self.fetches.append(wanted)
        if self._refuse(wanted):
            raise ImapCommandError("NO Some messages could not be FETCHed (Failure)")
        replies = self._session.fetch_messages(wanted)  # type: ignore[attr-defined]
        return [raw for raw in replies if raw.uid not in self._leave_out]

    def search_all_uids(self) -> list[int]:
        """Search, unless refused.

        Returns:
            The UIDs.

        Raises:
            ImapCommandError: If the search is refused.
        """
        if self._search_refused:
            raise ImapCommandError("NO search failed")
        return self._session.search_all_uids()  # type: ignore[attr-defined]

    def search_uids(self, uids: Iterable[int]) -> list[int]:
        """Search for some UIDs, unless refused.

        Args:
            uids: The UIDs.

        Returns:
            Those the folder holds.

        Raises:
            ImapCommandError: If the search is refused.
        """
        if self._search_refused:
            raise ImapCommandError("NO search failed")
        return self._session.search_uids(uids)  # type: ignore[attr-defined]


def test_one_message_the_server_wont_send_fails_alone(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A NO for a fetch is split in halves, down to the message refused, which alone fails;
    a later job tries it again."""
    server = plain_server(5)
    sync(server, cache)
    with server.connect() as session:
        refusing = Scripted(session, refuse=lambda uids: 3 in uids)
        result = archive_with(refusing, cache, vault, vault_db)
    assert (result.archived, result.failed, result.state) == (4, 1, JobState.DONE)
    assert result.problems == [
        (
            "INBOX",
            3,
            "the server refused the fetch: NO Some messages could not be FETCHed (Failure)",
        )
    ]
    assert refusing.fetches == [(1, 2, 3, 4, 5), (1, 2), (3, 4, 5), (3,), (4, 5)]
    again = archive(server, cache, vault, vault_db)
    assert again is not None and again.archived == 1


def test_a_refused_second_fetch_fails_only_the_message_it_was_for(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The fetch that checks a size mismatch, refused, costs only the mismatched message."""
    server = plain_server(3)
    sync(server, cache)
    asked: list[tuple[int, ...]] = []

    def second_fetch_of_2(uids: tuple[int, ...]) -> bool:
        if 2 in uids:
            asked.append(uids)
        return 2 in uids and len(asked) > 1

    with server.connect() as session:
        doctored = Sizes(
            session,
            lambda raw, _: dataclasses.replace(raw, size=raw.size + 1) if raw.uid == 2 else raw,
        )
        result = archive_with(Scripted(doctored, refuse=second_fetch_of_2), cache, vault, vault_db)
    assert (result.archived, result.failed) == (2, 1)
    ((folder, uid, reason),) = result.problems
    assert (folder, uid) == ("INBOX", 2)
    assert "refused to send it again to check" in reason
    assert "a later archive job tries it again" in reason


def test_a_folder_that_refuses_every_fetch_is_split_only_once(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Once every message of a batch was refused, one by one, the folder's trouble isn't a
    message's, and the rest of it isn't split again."""
    server = plain_server(8)
    sync(server, cache)
    with server.connect() as session:
        refusing = Scripted(session, refuse=lambda uids: True)
        result = archive_with(refusing, cache, vault, vault_db, batch_size=4)
    assert (result.archived, result.failed) == (0, 8)
    assert len(refusing.fetches) == 7 + 1  # The first batch split down to single messages.


@pytest.mark.parametrize("search_refused", [False, True], ids=["still-there", "unknown"])
def test_a_message_the_server_leaves_out_fails_and_a_later_job_tries_again(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection, search_refused: bool
) -> None:
    """A message the reply leaves out is gone only if UID SEARCH says so; unknown is not gone."""
    server = plain_server(3)
    sync(server, cache)
    with server.connect() as session:
        dropping = Scripted(session, leave_out=frozenset({2}), search_refused=search_refused)
        result = archive_with(dropping, cache, vault, vault_db)
    assert (result.archived, result.failed, result.skipped) == (2, 1, 0)
    ((folder, uid, reason),) = result.problems
    assert (folder, uid) == ("INBOX", 2)
    expected = "couldn't say whether" if search_refused else "though the folder still holds it"
    assert expected in reason and "a later archive job tries it again" in reason
    again = archive(server, cache, vault, vault_db)
    assert again is not None and again.archived == 1


def test_a_folder_whose_directory_cant_be_made_fails_alone(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A file where Archive's directory would go fails Archive's messages; INBOX, after it,
    archives, and the job ends."""
    server = plain_server(2)
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    sync(server, cache)
    (vault.maildir / ACCOUNT).mkdir(parents=True)
    (vault.maildir / ACCOUNT / "Archive").write_text("in the way")
    result = archive(server, cache, vault, vault_db)
    assert result is not None
    assert (result.folders["Archive"].failed, result.folders["INBOX"].archived) == (1, 2)
    assert "in the way of a folder's directory" in result.problems[0][2]
    assert result.state is JobState.DONE


def test_a_folder_name_too_long_for_a_directory_fails_alone(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Sorted before INBOX, it used to stop every run before INBOX; now only its messages fail."""
    server = plain_server(2)
    long = "A" * 300
    server.add_folder(long)
    server.add_message(long, INVOICE, internal_date=WHEN)
    sync(server, cache)
    for _ in range(2):
        result = archive(server, cache, vault, vault_db)
        assert result is not None and result.state is JobState.DONE
        assert result.folders[long].failed == 1
        assert "too long to be a directory name" in result.problems[0][2]
    assert len(vault_files(vault)) == 2


def test_a_full_disk_stops_the_run_and_the_job_waits_for_the_next(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Writing can't go on with no space left, so the run stops rather than fail every message;
    once there is space, the same job finishes."""
    server = plain_server(2)
    sync(server, cache)
    with monkeypatch.context() as patched:

        def full(*args: object, **kwargs: object) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        patched.setattr(vault_module.os, "link", full)
        with pytest.raises(OSError, match="No space left"):
            archive(server, cache, vault, vault_db)
    assert load_job(vault_db, 1).state is JobState.ACTIVE
    assert rows(vault_db, "SELECT count(*) FROM job_items WHERE state = 'pending'") == [(2,)]
    result = archive(server, cache, vault, vault_db)
    assert result is not None and (result.job, result.archived) == (1, 2)


def test_a_job_object_gone_stale_can_t_run(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """run_archive reads the job again, so one cancelled since never archives; and vault.db
    refuses to move an item of a job that has finished."""
    server = plain_server(2)
    sync(server, cache)
    plan = start_archive(vault, vault_db, cache, ACCOUNT)
    assert plan.job is not None
    vault_db.execute("UPDATE jobs SET state = 'cancelled' WHERE id = ?", (plan.job.id,))
    server.calls.clear()
    with server.connect() as session, pytest.raises(ValueError, match="isn't an active"):
        run_archive(session, vault, vault_db, plan)
    assert server.calls.count("fetch_messages") == 0
    assert vault_files(vault) == {}
    with pytest.raises(sqlite3.IntegrityError, match="only while their job is active"):
        vault_db.execute("UPDATE job_items SET state = 'done' WHERE job_id = ?", (plan.job.id,))


@pytest.mark.parametrize("gmail", [False, True], ids=["imap", "gmail"])
def test_after_rebuild_index_an_archive_fills_in_what_it_couldnt_restore(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection, gmail: bool
) -> None:
    """From the header cache, with nothing fetched: X-GM-MSGID, X-GM-THRID (#157), RFC822.SIZE,
    INTERNALDATE, labels and so the identity, which the files can't tell."""
    server = gmail_server() if gmail else plain_server(2)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    columns = "uid, gm_msgid, gm_thrid, rfc822_size, identity, internal_date, labels"
    before = rows(vault_db, f"SELECT {columns} FROM messages ORDER BY uid")  # noqa: S608
    assert all((gm_thrid is not None) == gmail for _, _, gm_thrid, *_ in before)
    vault_db.close()
    vault.db_path.unlink()
    with closing(open_vault(vault.root, rebuilding=True).open_db()) as rebuilt:
        rebuild_index(vault, rebuilt)
        lost = rows(rebuilt, "SELECT DISTINCT rfc822_size, identity, internal_date FROM messages")
        assert lost == [(None, None, None)]
        server.calls.clear()

        plan = start_archive(vault, rebuilt, cache, ACCOUNT)

        assert (plan.job, plan.filled, plan.matched) == (None, len(before), len(before))
        assert plan.filled_threads == 0  # Each X-GM-THRID came with the rest (#157).
        assert len(server.calls) == 0
        assert rows(rebuilt, f"SELECT {columns} FROM messages ORDER BY uid") == before  # noqa: S608
        assert start_archive(vault, rebuilt, cache, ACCOUNT).filled == 0  # Once is enough.


def test_the_fill_in_prefers_the_cache_folder_with_the_rows_own_levels(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A rebuilt row's own levels name its folder best: with no Message-ID to tell two messages
    apart, it takes what the cache folder with exactly those levels has, never what a folder
    whose name only differs in case has under the same numbers."""
    first, second = b"Subject: one\r\n\r\nshort\r\n", b"Subject: two\r\n\r\na longer body\r\n"
    server = FakeImapServer()
    server.add_folder("work")
    server.add_message("work", first, internal_date=WHEN)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    (uidvalidity,) = vault_db.execute("SELECT uidvalidity FROM messages").fetchone()
    server._next_uidvalidity = uidvalidity  # The same numbers: the fake server has no other way.
    server.add_folder("Work")
    server.add_message("Work", second, internal_date=WHEN)
    sync(server, cache)
    vault_db.close()
    vault.db_path.unlink()
    with closing(open_vault(vault.root, rebuilding=True).open_db()) as rebuilt:
        rebuild_index(vault, rebuilt)
        assert rows(rebuilt, "SELECT message_id, rfc822_size FROM messages") == [(None, None)]

        assert start_archive(vault, rebuilt, cache, ACCOUNT, folder="INBOX").filled == 1

        assert rows(rebuilt, "SELECT rfc822_size FROM messages") == [(len(first),)]


@pytest.mark.parametrize("reset", [False, True], ids=["expunged", "expunged-at-a-reset"])
def test_the_fill_in_covers_mail_gone_from_the_server_and_every_folder_of_the_account(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection, reset: bool
) -> None:
    """Whatever the selection, each of the account's rows is filled from its message's row in
    the cache, which the cache keeps once the message is expunged or leaves at a reset: so the
    vault's only copies get their size, date and identity back too. After a reset the cache
    keeps no old row of a message it found again under a new UID; an archive of its folder
    finds that one by its bytes, and fills its row then."""
    server = plain_server(3)
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    server.expunge("INBOX", [2])
    if reset:
        server.reset_uidvalidity("INBOX")
    sync(server, cache)
    query = (
        "SELECT f.path, m.uid, m.rfc822_size, m.identity, m.internal_date FROM messages m "
        "JOIN folders f ON f.id = m.folder_id ORDER BY f.path, m.uid"
    )
    before = rows(vault_db, query)
    vault_db.close()
    vault.db_path.unlink()
    with closing(open_vault(vault.root, rebuilding=True).open_db()) as rebuilt:
        rebuild_index(vault, rebuilt)

        plan = start_archive(vault, rebuilt, cache, ACCOUNT, folder="Archive")

        assert plan.job is None
        unknown = [(path, uid, None, None, None) for path, uid, *_ in before]
        if not reset:
            assert (plan.filled, rows(rebuilt, query)) == (4, before)
            return
        assert plan.filled == 2
        assert rows(rebuilt, query) == [before[0], unknown[1], before[2], unknown[3]]
        archive(server, cache, vault, rebuilt, select={"folder": "INBOX"})
        assert rows(rebuilt, query) == before


def _lose_a_file(vault: Vault, vault_db: sqlite3.Connection) -> tuple[Path, tuple]:
    """Delete a vault file behind the vault's back, and let rebuild-index mark its row missing.

    Args:
        vault: The vault.
        vault_db: Its vault.db.

    Returns:
        The file, and its row as it was.
    """
    vault_db.execute("UPDATE messages SET archived_at = 99, server_gone_at = 7")
    lost = sorted((vault.maildir / ACCOUNT / "INBOX" / "cur").iterdir())[1]
    before = rows(vault_db, "SELECT * FROM messages WHERE file_name = ?", lost.name)[0]
    lost.unlink()
    assert len(rebuild_index(vault, vault_db).missing) == 1
    return lost, before


def test_a_missing_file_is_archived_again_into_its_own_record(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A row marked missing is no copy: the next archive fetches the message again, and the
    file written takes that row back, with all it recorded, rather than a second row."""
    server = plain_server(3)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    lost, before = _lose_a_file(vault, vault_db)

    result = archive(server, cache, vault, vault_db)

    assert result is not None and (result.archived, result.failed) == (1, 0)
    assert lost.read_bytes() == peek(server, "INBOX")[2]
    assert rows(vault_db, "SELECT * FROM messages WHERE id = ?", before[0]) == [before]
    assert rows(vault_db, "SELECT count(*) FROM messages") == [(3,)]
    assert doctor(vault, vault_db).problems == 0


def test_a_missing_file_whose_message_has_other_bytes_now_keeps_its_record(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The record of what the server sent is never replaced: when the bytes fetched again
    differ, nothing is written, the message fails, and the row stays as it was."""
    server = plain_server(3)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    lost, before = _lose_a_file(vault, vault_db)
    with server.connect() as session:
        changed = Sizes(
            session,
            lambda raw, _: (
                dataclasses.replace(raw, data=raw.data + b"\r\n", size=raw.size + 2)
                if raw.uid == 2
                else raw
            ),
        )
        result = archive_with(changed, cache, vault, vault_db)
    assert (result.archived, result.failed) == (0, 1)
    assert "nothing is written" in result.problems[0][2]
    assert "restore its file from a backup" in result.problems[0][2]
    assert not lost.exists()
    columns = [column for _, column, *_ in vault_db.execute("PRAGMA table_info(messages)")]
    missing = columns.index("missing_since")  # Set since: every other column is as it was.
    (after,) = rows(vault_db, "SELECT * FROM messages WHERE id = ?", before[0])
    assert after[:missing] + after[missing + 1 :] == before[:missing] + before[missing + 1 :]
    assert rows(
        vault_db, "SELECT missing_since IS NOT NULL FROM messages WHERE id = ?", before[0]
    ) == [(1,)]


def test_a_job_interrupted_after_its_last_batch_is_finished_by_the_next_start(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Every item ended, but the job didn't: the next start finishes it, and nothing runs."""
    server = plain_server(2)
    sync(server, cache)

    def interrupt(event: ArchiveProgress) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        archive(server, cache, vault, vault_db, progress=interrupt)
    assert load_job(vault_db, 1).state is JobState.ACTIVE
    plan = start_archive(vault, vault_db, cache, ACCOUNT)
    assert (plan.job, plan.matched) == (None, 2)
    assert load_job(vault_db, 1).state is JobState.DONE


def test_a_cancel_during_the_last_batch_still_finishes_the_job(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A job with nothing left pending is done, even if a cancel came while it finished."""
    server = plain_server(2)
    sync(server, cache)
    cancel = threading.Event()
    result = archive(
        server, cache, vault, vault_db, progress=lambda event: cancel.set(), cancel=cancel
    )
    assert result is not None and (result.archived, result.state) == (2, JobState.DONE)
    assert load_job(vault_db, result.job).state is JobState.DONE


def test_starting_an_archive_rolls_the_others_forward(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """An interrupted job whose messages another job archived is done at the next start, so
    jobs never asked for again don't stay active for good."""
    server = plain_server(2)
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    sync(server, cache)
    inbox = start_archive(vault, vault_db, cache, ACCOUNT, folder="INBOX")  # Then interrupted.
    assert inbox.job is not None
    archive(server, cache, vault, vault_db)  # The whole account, INBOX included.
    assert load_job(vault_db, inbox.job.id).state is JobState.ACTIVE

    assert start_archive(vault, vault_db, cache, ACCOUNT, folder="Archive").job is None

    assert load_job(vault_db, inbox.job.id).state is JobState.DONE
    states = rows(
        vault_db,
        "SELECT state, count(*) FROM job_items WHERE job_id = ? GROUP BY state",
        inbox.job.id,
    )
    assert states == [("done", 2)]


def test_an_empty_selection_is_told_apart_from_mail_already_archived(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The plan says how many messages the selection matched, archived or not."""
    server = plain_server(2)
    sync(server, cache)
    later = datetime(2030, 1, 1, tzinfo=UTC)
    assert start_archive(vault, vault_db, cache, ACCOUNT, after=later).matched == 0
    archive(server, cache, vault, vault_db)
    plan = start_archive(vault, vault_db, cache, ACCOUNT)
    assert (plan.job, plan.matched) == (None, 2)


# --- Never writing to the server --------------------------------------------------------------


def test_the_archive_job_sends_only_read_commands(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """It only opens folders read-only and fetches with BODY.PEEK[] (D9, invariant 7)."""
    server = plain_server(3)
    server.add_message("Archive", INVOICE, flags={"\\Flagged"}, internal_date=WHEN)
    sync(server, cache)
    flags_before = {
        (folder, raw.uid): raw.flags
        for folder in ("INBOX", "Archive")
        for raw in _all(server, folder)
    }
    server.calls.clear()

    archive(server, cache, vault, vault_db)

    assert {call.method for call in server.calls} <= {"examine", "fetch_messages", "logout"}
    assert {call.command for call in server.calls} <= {"EXAMINE", "UID FETCH", "LOGOUT"}
    flags_after = {
        (folder, raw.uid): raw.flags
        for folder in ("INBOX", "Archive")
        for raw in _all(server, folder)
    }
    assert flags_after == flags_before  # Not even \Seen.


def _all(server: FakeImapServer, folder: str) -> list[RawMessage]:
    """Fetch a folder's messages, flags and all."""
    with server.connect() as session:
        session.examine(folder)
        return session.fetch_messages(session.search_all_uids())


# --- The journal ------------------------------------------------------------------------------


def test_items_are_journaled_before_any_message_is_fetched(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Every item is in vault.db, pending, before the first fetch (D9, invariant 6)."""
    server = plain_server(3)
    sync(server, cache)
    plan = start_archive(vault, vault_db, cache, ACCOUNT)
    assert plan.job is not None and plan.pending == 3 and not plan.resumed
    seen: list[list[tuple]] = []

    def look() -> None:
        with closing(sqlite3.connect(vault.db_path)) as other:
            seen.append(other.execute("SELECT uid, state FROM job_items ORDER BY uid").fetchall())

    server.before("fetch_messages", look)
    with server.connect() as session:
        run_archive(session, vault, vault_db, plan)
    assert seen == [[(1, "pending"), (2, "pending"), (3, "pending")]]
    assert rows(vault_db, "SELECT state, message IS NOT NULL FROM job_items") == [("done", 1)] * 3
    assert rows(vault_db, "SELECT state, finished_at IS NOT NULL FROM jobs") == [("done", 1)]


def test_a_plan_journals_its_items_a_batch_at_a_time(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plan journals at most JOURNAL_BATCH new items a transaction, the first with the job, so
    that none outgrows vault.db's page cache, whose spill would keep readers out until its
    commit. A read between two of them finds the job active, with the items journaled so far
    pending, none fetched (#241)."""
    monkeypatch.setattr(jobs_module, "JOURNAL_BATCH", 2)
    server = plain_server(5)
    sync(server, cache)
    seen: list[list[tuple]] = []

    def look(statement: str) -> None:
        """As each transaction begins, read what the ones before it committed."""
        if statement == "BEGIN IMMEDIATE":
            seen.append(
                other.execute(
                    "SELECT j.state, i.state, count(*) FROM job_items i "
                    "JOIN jobs j ON j.id = i.job_id GROUP BY j.state, i.state"
                ).fetchall()
            )

    with closing(sqlite3.connect(vault.db_path, timeout=0)) as other:
        vault_db.set_trace_callback(look)
        try:
            plan = start_archive(vault, vault_db, cache, ACCOUNT)
        finally:
            vault_db.set_trace_callback(None)

    assert plan.job is not None and (plan.added, plan.pending) == (5, 5)
    assert seen == [
        [],
        [("active", "pending", 2)],
        [("active", "pending", 4)],
        [("active", "pending", 5)],
    ]


@pytest.mark.parametrize(
    ("folder", "labels", "gmail"),
    [
        pytest.param(
            "Archive/Projects/2024/Clients/Acme Corporation", None, False, id="long-folder-name"
        ),
        pytest.param(
            "[Gmail]/All Mail",
            json.dumps(["\\Inbox", "\\Important", "Work/Projects"]),
            True,
            id="gmail-with-labels",
        ),
    ],
)
def test_a_batch_of_the_journal_fits_vault_dbs_page_cache(
    vault: Vault, vault_db: sqlite3.Connection, folder: str, labels: str | None, gmail: bool
) -> None:
    """JOURNAL_BATCH items, of a folder with a long name or of Gmail's with labels, fit in
    vault.db's page cache, SQLite's default: journaled in one transaction, none is spilled to the
    file, which would take the EXCLUSIVE lock and keep readers out until the commit, so a read
    gets in right up to it. Probed with SQLite 3.53.1, about twice as many would (#241)."""
    job_id = vault_db.execute(
        "INSERT INTO jobs (kind, account, params, created_at, updated_at) "
        "VALUES ('archive', ?, '{}', 1, 1)",
        (ACCOUNT,),
    ).lastrowid
    assert job_id is not None
    gm_msgid = 1_600_000_000_000_000_000
    batch = [
        jobs_module._Candidate(
            folder=folder,
            delimiter="/",
            uidvalidity=1_700_000_001,
            uid=uid,
            gm_msgid=gm_msgid + uid if gmail else None,
            size=12_345,
            internal_date=int(WHEN.timestamp()) + uid,
            labels=labels,
            gm_thrid=gm_msgid + uid // 7 if gmail else None,
        )
        for uid in range(1, JOURNAL_BATCH + 1)
    ]
    with closing(sqlite3.connect(vault.db_path, timeout=0)) as other, transaction(vault_db):
        jobs_module._journal(vault_db, job_id, batch)
        # Spilled, the transaction would hold the EXCLUSIVE lock, and this read would raise.
        assert other.execute("SELECT count(*) FROM job_items").fetchone() == (0,)


def test_items_move_only_forward(vault_db: sqlite3.Connection) -> None:
    """vault.db's triggers refuse a step back, a finished item moving, and a finished job.

    The job is an archive & delete one, the only kind whose items may be verified and deleted,
    and each item's copy holds the bytes the server sent for it (vault migration 0016).
    """
    vault_db.execute(
        "INSERT INTO jobs (kind, account, params, created_at, updated_at) "
        "VALUES ('archive-delete', 'work', '{}', 1, 1)"
    )
    vault_db.execute(
        "INSERT INTO folders (account, segments, name, path, path_key) "
        """VALUES ('work', '["INBOX"]', 'INBOX', 'INBOX', 'inbox')"""
    )
    vault_db.execute(
        "INSERT INTO messages (account, folder_id, uidvalidity, uid, size, sha256, file_name, "
        "archived_at) VALUES ('work', 1, 1, 1, 10, 'ab', '1-1:2,.eml', 1)"
    )
    vault_db.execute(
        "INSERT INTO job_items (job_id, folder, uidvalidity, uid, size, internal_date, message, "
        "server_sha256) VALUES (1, 'INBOX', 1, 1, 10, 1, 1, 'ab'), (1, 'INBOX', 1, 2, 10, 1, 1, "
        "'ab')"
    )
    for state in ("fetched", "written", "verified", "deleted", "done"):
        vault_db.execute("UPDATE job_items SET state = ? WHERE uid = 1", (state,))
    vault_db.execute("UPDATE job_items SET state = 'verified' WHERE uid = 2")
    for uid, state in ((2, "written"), (2, "pending"), (1, "failed"), (1, "pending")):
        with pytest.raises(sqlite3.IntegrityError, match="only forward"):
            vault_db.execute("UPDATE job_items SET state = ? WHERE uid = ?", (state, uid))
    vault_db.execute("UPDATE job_items SET state = 'failed' WHERE uid = 2")
    vault_db.execute("UPDATE jobs SET state = 'done'")
    with pytest.raises(sqlite3.IntegrityError, match="stays finished"):
        vault_db.execute("UPDATE jobs SET state = 'active'")
    with pytest.raises(sqlite3.IntegrityError, match="active job"):
        vault_db.execute(
            "INSERT INTO job_items (job_id, folder, uidvalidity, uid, size, internal_date) "
            "VALUES (1, 'INBOX', 1, 3, 10, 1)"
        )
    with pytest.raises(sqlite3.IntegrityError):
        vault_db.execute("UPDATE job_items SET state = 'lost' WHERE uid = 1")


def test_messages_are_fetched_in_batches_bounded_by_count_and_size(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """At most BATCH_SIZE messages, and at most batch_bytes, unless one message is bigger."""
    server = plain_server(5)
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    sync(server, cache)
    archive(server, cache, vault, vault_db, batch_size=2, batch_bytes=len(note(0)) * 3)
    fetched = [call.uids for call in server.calls.matching("fetch_messages")]
    assert sorted(fetched) == [(1,), (1, 2), (3, 4), (5,)]  # INVOICE is bigger than the limit.
    assert BATCH_SIZE == 200


def test_after_and_before_select_by_internaldate(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Dates follow D18: INTERNALDATE, at or after --after and before --before."""
    server = plain_server()
    for year, raw in ((2023, note(1)), (2024, note(2)), (2025, note(3))):
        server.add_message("INBOX", raw, internal_date=datetime(year, 6, 1, tzinfo=UTC))
    server.add_message("INBOX", note(4), internal_date=datetime(2025, 1, 1, tzinfo=UTC))
    sync(server, cache)
    start, end = datetime(2024, 1, 1, tzinfo=UTC), datetime(2025, 1, 1, tzinfo=UTC)
    archive(server, cache, vault, vault_db, select={"after": start, "before": end})
    assert list(vault_files(vault).values()) == [note(2)]
    with pytest.raises(ValueError, match="time zone"):
        start_archive(vault, vault_db, cache, ACCOUNT, after=datetime(2024, 1, 1))


def test_one_folder_or_a_selection_can_be_archived(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """--folder takes one folder (INBOX in any case); the TUI passes the rows it selected."""
    server = plain_server(3)
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    sync(server, cache)
    archive(server, cache, vault, vault_db, select={"folder": "inbox"})
    assert len(vault_files(vault)) == 3
    (row_id,) = cache.execute(
        "SELECT m.id FROM server_messages m JOIN folders f ON f.id = m.folder_id "
        "WHERE f.name = 'Archive'"
    ).fetchone()
    archive(server, cache, vault, vault_db, select={"ids": [row_id]})
    assert len(vault_files(vault)) == 4


# --- Cancelling, resuming and crashing --------------------------------------------------------


def test_cancelling_stops_cleanly_and_a_rerun_finishes_without_duplicates(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Cancel stops between batches; what was archived stays, and the rest comes next time."""
    server = plain_server(5)
    sync(server, cache)
    cancel = threading.Event()
    seen: list[ArchiveProgress] = []

    def stop(event: ArchiveProgress) -> None:
        seen.append(event)
        cancel.set()

    result = archive(server, cache, vault, vault_db, batch_size=2, progress=stop, cancel=cancel)

    assert result is not None
    assert (result.state, result.archived) == (JobState.CANCELLED, 2)
    assert seen == [ArchiveProgress(1, ACCOUNT, "INBOX", 2, 5)]
    assert rows(vault_db, "SELECT state, count(*) FROM job_items GROUP BY state") == [
        ("done", 2),
        ("pending", 3),
    ]
    again = archive(server, cache, vault, vault_db)
    assert again is not None and again.job != result.job  # A cancelled job never resumes.
    assert again.archived == 3
    assert bases(vault) == [f"{ACCOUNT}/INBOX/1700000001-{uid}" for uid in range(1, 6)]


def test_ctrl_c_leaves_the_job_to_resume_where_it_stopped(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The same selection resumes the same job, with mail that arrived since added to it."""
    server = plain_server(4)
    sync(server, cache)

    def interrupt(event: ArchiveProgress) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        archive(server, cache, vault, vault_db, batch_size=2, progress=interrupt)
    server.add_message("INBOX", PLAIN, internal_date=WHEN)
    sync(server, cache)
    stray = vault.maildir / ACCOUNT / "INBOX" / "tmp" / "0badc0de-1700000001-3:2,.eml"
    stray.write_bytes(note(2)[:30])  # As a kill -9 mid-write would leave.

    plan = start_archive(vault, vault_db, cache, ACCOUNT)
    assert plan.job is not None
    assert (plan.job.id, plan.resumed, plan.added, plan.pending) == (1, True, 1, 3)
    with server.connect() as session:
        result = run_archive(session, vault, vault_db, plan)

    assert (result.archived, result.temporary_removed, result.state) == (3, 1, JobState.DONE)
    assert temporary_files(vault) == []
    assert bases(vault) == [f"{ACCOUNT}/INBOX/1700000001-{uid}" for uid in range(1, 6)]
    assert load_job(vault_db, 1).state is JobState.DONE


def test_a_lost_connection_leaves_the_job_active_with_its_progress_kept(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The error is reported, not raised, and the next run finishes the job."""
    server = plain_server(4)
    sync(server, cache)
    server.fail("fetch_messages", nth=2)

    result = archive(server, cache, vault, vault_db, batch_size=2)

    assert result is not None
    assert (result.archived, result.state) == (2, JobState.ACTIVE)
    assert result.error == "injected failure in fetch_messages"
    assert archive(server, cache, vault, vault_db) is not None
    assert bases(vault) == [f"{ACCOUNT}/INBOX/1700000001-{uid}" for uid in range(1, 5)]
    assert pending_items(vault_db, load_job(vault_db, 1)) == []


class Crash(BaseException):
    """An exception raised at one step of an archive, which nothing in the archive catches.

    It unwinds as Ctrl-C would: no ``except Exception`` clause catches it, but ``finally``
    blocks, ``with`` exits and ``except BaseException`` clauses run, so a transaction rolls
    back and the writer removes its temporary file. That is closer to Ctrl-C than to a kill.
    The kill -9 tests below show what a real kill leaves.
    """


class Tripwire:
    """Counts the steps an archive takes, and crashes at one of them.

    The steps are each write, flush, link, rename and directory flush, each re-read, each fetch
    and each commit. A crash in a write puts half the bytes in the temporary file first, but
    the writer removes that file as the crash unwinds; only a real kill leaves it behind, as
    the kill -9 test's mid-write point shows.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, at: int | None) -> None:
        """Arm it.

        Args:
            monkeypatch: To patch the steps with.
            at: The step to crash at, counting from 1; None never crashes, only counts.
        """
        self.at = at
        self.count = 0
        for module, name in (
            (vault_module, "full_fsync"),
            (vault_module, "fsync_directory"),
            (vault_module, "sha256_file"),
            (vault_module.os, "link"),
            (vault_module.os, "rename"),
            (vault_module.os, "unlink"),
        ):
            monkeypatch.setattr(module, name, self._wrap(getattr(module, name)))
        real_fdopen = vault_module.os.fdopen
        monkeypatch.setattr(
            vault_module.os, "fdopen", lambda *a, **k: _Torn(real_fdopen(*a, **k), self)
        )
        real_transaction = jobs_module.transaction
        monkeypatch.setattr(
            jobs_module, "transaction", lambda c: _CrashingCommit(real_transaction(c), self)
        )

    def step(self) -> None:
        """Count one step, and crash if it is the one.

        Raises:
            Crash: At the step chosen.
        """
        self.count += 1
        if self.count == self.at:
            raise Crash

    def _wrap(self, function: Callable) -> Callable:
        def wrapped(*args: object, **kwargs: object) -> object:
            self.step()
            return function(*args, **kwargs)

        return wrapped


class _Torn:
    """A file whose write puts half its bytes on disk before a crash."""

    def __init__(self, file: object, tripwire: Tripwire) -> None:
        self._file = file
        self._tripwire = tripwire

    def __getattr__(self, name: str) -> object:
        return getattr(self._file, name)

    def __enter__(self) -> _Torn:
        self._file.__enter__()  # type: ignore[attr-defined]
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._file.__exit__(*exc_info)  # type: ignore[attr-defined]

    def write(self, data: bytes) -> int:
        try:
            self._tripwire.step()
        except Crash:
            self._file.write(data[: len(data) // 2])  # type: ignore[attr-defined]
            self._file.flush()  # type: ignore[attr-defined]
            raise
        return self._file.write(data)  # type: ignore[attr-defined]


class _CrashingCommit:
    """A transaction that can crash just before it commits."""

    def __init__(self, inner: object, tripwire: Tripwire) -> None:
        self._inner = inner
        self._tripwire = tripwire

    def __enter__(self) -> object:
        return self._inner.__enter__()  # type: ignore[attr-defined]

    def __exit__(self, exc_type: object, exc: BaseException | None, traceback: object) -> object:
        if exc is None:
            try:
                self._tripwire.step()
            except Crash as crash:
                self._inner.__exit__(Crash, crash, None)  # type: ignore[attr-defined]
                raise
        return self._inner.__exit__(exc_type, exc, traceback)  # type: ignore[attr-defined]


def _crash_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: int | None) -> tuple[int, Path]:
    """Sync four messages in two folders, then archive them with a crash at one step.

    Args:
        tmp_path: Where this run's files go.
        monkeypatch: To patch the steps with.
        at: The step to crash at, or None.

    Returns:
        How many steps were counted, and the run's directory.
    """
    root = tmp_path / f"run-{at}"
    root.mkdir()
    server = plain_server(3)
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    with closing(connect(root / "cache.db", CACHE)) as cache:
        sync(server, cache)
        vault = open_vault(root / "vault", create=True)
        with monkeypatch.context() as patched:
            tripwire = Tripwire(patched, at)
            server.before("fetch_messages", tripwire.step, nth=1)
            server.before("fetch_messages", tripwire.step, nth=2)
            connection = vault.open_db()
            try:
                archive(server, cache, vault, connection, batch_size=2)
            except Crash:
                pass
            finally:
                connection.close()
        return tripwire.count, root


@pytest.mark.parametrize(
    "journal_batch", [None, 1], ids=["plan-in-one-transaction", "plan-an-item-a-transaction"]
)
def test_a_crash_at_any_step_leaves_no_partial_file_and_a_rerun_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, journal_batch: int | None
) -> None:
    """At every step of an archive, cur/ holds only whole messages; reruns archive each once.

    Every step is tried in turn, so "random points" are all of them. What a crash leaves
    depends on the order of the steps, not on whether a flush reaches the disk itself, so the
    flushes here are plain fsync() calls, each still a step to crash at; that keeps a hundred
    runs fast on macOS, where F_FULLFSYNC takes milliseconds. The tests in test_vault.py check
    that the real writer uses F_FULLFSYNC. A plan that journals an item a transaction, as a big
    plan journals a batch, is cut short before each of its commits too, and the rerun takes up
    its job (#241).
    """
    if journal_batch is not None:
        monkeypatch.setattr(jobs_module, "JOURNAL_BATCH", journal_batch)
    monkeypatch.setattr(vault_module, "full_fsync", os.fsync)
    real_connect = vault_module.connect

    def without_full_fsync(path: Path, schema: object) -> sqlite3.Connection:
        connection = real_connect(path, schema)  # type: ignore[arg-type]
        connection.execute("PRAGMA fullfsync = OFF")
        return connection

    monkeypatch.setattr(vault_module, "connect", without_full_fsync)
    total, _ = _crash_run(tmp_path, monkeypatch, None)
    assert total > 40
    expected = sorted([note(0), note(1), note(2), INVOICE])
    for at in range(1, total + 1):
        _, root = _crash_run(tmp_path, monkeypatch, at)
        vault = open_vault(root / "vault")
        whole = set(expected)
        for name, data in vault_files(vault).items():
            assert data in whole, f"crash at step {at} left a partial file: {name}"
        server = plain_server(3)  # The same server again: the fake one is deterministic.
        server.add_message("Archive", INVOICE, internal_date=WHEN)
        with (
            closing(connect(root / "cache.db", CACHE)) as cache,
            closing(vault.open_db()) as vault_db,
        ):
            archive(server, cache, vault, vault_db)
            assert sorted(vault_files(vault).values()) == expected, f"step {at}"
            assert len(bases(vault)) == 4, f"step {at}: archived twice"
            report = doctor(vault, vault_db)
            assert report.problems == 0, f"step {at}: {report}"
            assert temporary_files(vault) == []
            assert rows(vault_db, "SELECT count(*) FROM jobs WHERE state = 'active'") == [(0,)]


def _cut_short(
    monkeypatch: pytest.MonkeyPatch,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    **select: object,
) -> None:
    """Plan an archive that a crash cuts short between its first transaction and its second.

    Args:
        monkeypatch: To patch the journal with.
        cache: The cache, synced.
        vault: The vault.
        vault_db: vault.db.
        **select: Passed to start_archive, such as ``folder="INBOX"``.
    """
    journal = jobs_module._journal
    batches = 0

    def crashing(*args: object) -> None:
        nonlocal batches
        batches += 1
        if batches == 2:
            raise Crash
        journal(*args)  # type: ignore[arg-type]

    with monkeypatch.context() as patched:
        patched.setattr(jobs_module, "_journal", crashing)
        with pytest.raises(Crash):
            start_archive(vault, vault_db, cache, ACCOUNT, **select)  # type: ignore[arg-type]


def test_a_plan_cut_short_is_taken_up_by_the_same_selection_with_nothing_archived_twice(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crash between two of a plan's transactions leaves its job active, with the items it
    journaled pending and nothing archived. The same selection, asked for again, resumes the
    job, journals the rest before any is fetched, and archives each message once (#241; D9,
    invariant 6)."""
    monkeypatch.setattr(jobs_module, "JOURNAL_BATCH", 2)
    server = plain_server(5)
    sync(server, cache)
    _cut_short(monkeypatch, cache, vault, vault_db, folder="INBOX")
    assert rows(vault_db, "SELECT id, state FROM jobs") == [(1, "active")]
    assert rows(vault_db, "SELECT uid, state FROM job_items ORDER BY uid") == [
        (1, "pending"),
        (2, "pending"),
    ]

    plan = start_archive(vault, vault_db, cache, ACCOUNT, folder="INBOX")

    assert plan.job is not None
    assert (plan.job.id, plan.resumed, plan.added, plan.pending) == (1, True, 3, 5)
    with server.connect() as session:
        result = run_archive(session, vault, vault_db, plan)
    assert (result.archived, result.state) == (5, JobState.DONE)
    assert bases(vault) == [f"{ACCOUNT}/INBOX/1700000001-{uid}" for uid in range(1, 6)]


def test_a_plan_cut_short_ends_once_another_archive_has_its_mail(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another selection's archive, after a plan was cut short, journals that plan's mail in a
    job of its own and archives each message once; the next start of any archive finds the
    cut-short job's messages in the vault, and ends it (#241)."""
    monkeypatch.setattr(jobs_module, "JOURNAL_BATCH", 2)
    server = plain_server(5)
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    sync(server, cache)
    _cut_short(monkeypatch, cache, vault, vault_db, folder="INBOX")

    result = archive(server, cache, vault, vault_db)  # The whole account.

    assert result is not None and (result.job, result.archived) == (2, 6)
    assert load_job(vault_db, 1).state is JobState.ACTIVE
    assert start_archive(vault, vault_db, cache, ACCOUNT, folder="Archive").job is None
    assert load_job(vault_db, 1).state is JobState.DONE
    assert rows(
        vault_db, "SELECT state, count(*) FROM job_items WHERE job_id = 1 GROUP BY state"
    ) == [("done", 2)]
    assert len(bases(vault)) == 6  # Each message once.
    assert rows(vault_db, "SELECT count(*) FROM messages") == [(6,)]


def _crash_before_the_first_rows(
    server: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Archive, and crash once the first batch's files are in cur/, before its rows are written.

    Args:
        server: The server.
        cache: The cache, synced.
        vault: The vault.
        vault_db: Its vault.db.
        monkeypatch: To patch the recording step with.
    """

    def crash(*args: object) -> None:
        raise Crash

    with monkeypatch.context() as patched:
        patched.setattr(jobs_module._ArchiveRun, "_record", crash)
        with pytest.raises(Crash):
            archive(server, cache, vault, vault_db)
    assert rows(vault_db, "SELECT count(*) FROM messages") == [(0,)]
    assert len(vault_files(vault)) == 3


def test_a_crash_before_the_rows_then_mail_gone_from_the_server_still_records_its_file(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The file of a message deleted from another client meanwhile is its only copy, so the
    rerun records it, rather than leave a vault file that vault.db says was never archived."""
    server = plain_server(3)
    sync(server, cache)
    _crash_before_the_first_rows(server, cache, vault, vault_db, monkeypatch)
    server.expunge("INBOX", [2])

    result = archive(server, cache, vault, vault_db)

    assert result is not None and result.job == 1
    assert (result.archived, result.skipped, result.problems) == (3, 0, [])
    assert rows(vault_db, "SELECT uid, rfc822_size FROM messages ORDER BY uid") == [
        (1, len(note(0))),
        (2, len(note(1))),
        (3, len(note(2))),
    ]
    assert doctor(vault, vault_db).problems == 0
    assert result.state is JobState.DONE


@pytest.mark.parametrize("selection", [{}, {"folder": "INBOX"}], ids=["same-job", "new-job"])
def test_a_crash_before_the_rows_then_a_uidvalidity_reset_never_saves_a_message_twice(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    selection: dict[str, object],
) -> None:
    """The renumbered messages come back under new UIDs; their files, from before, are their
    copies, found by name for the job that had them and by bytes for any other."""
    server = plain_server(3)
    sync(server, cache)
    _crash_before_the_first_rows(server, cache, vault, vault_db, monkeypatch)
    server.reset_uidvalidity("INBOX")
    sync(server, cache)

    result = archive(server, cache, vault, vault_db, select=selection)

    assert result is not None and result.failed == 0
    assert len(vault_files(vault)) == 3
    assert rows(vault_db, "SELECT count(*) FROM messages") == [(3,)]
    assert doctor(vault, vault_db).problems == 0
    assert archive(server, cache, vault, vault_db) is None
    assert rows(vault_db, "SELECT state FROM jobs WHERE state = 'active'") == []


KILLER = """
import os, signal, sys
from contextlib import closing
from pathlib import Path
from mail_archive.core import vault as vault_module
from mail_archive.core.db import CACHE, connect
from mail_archive.core.vault import open_vault
from tests.archiving import archive, sync
from tests.core.test_jobs import plain_server, WHEN
from tests.messages import INVOICE

root, point = Path(sys.argv[1]), sys.argv[2]
# As tests/conftest.py's fixture has it, which a child doesn't inherit: no fstab, so the
# machine's own never decides whether the vault can be made.
vault_module._FSTAB = root / "etc" / "fstab"
server = plain_server(3)
server.add_message("Archive", INVOICE, internal_date=WHEN)
count = 0

def kill():
    os.kill(os.getpid(), signal.SIGKILL)

real_fdopen, real_link = vault_module.os.fdopen, vault_module.os.link

class Torn:
    def __init__(self, file):
        self.file = file
    def __enter__(self):
        return self
    def __exit__(self, *exc):
        self.file.__exit__(*exc)
    def __getattr__(self, name):
        return getattr(self.file, name)
    def write(self, data):
        global count
        count += 1
        if point == "mid-write" and count == 2:
            self.file.write(data[: len(data) // 2])
            self.file.flush()
            kill()
        return self.file.write(data)

def link(source, target, **kwargs):
    real_link(source, target, **kwargs)
    if point == "after-link" and target.name.startswith("1700000001-2"):
        kill()

vault_module.os.fdopen = lambda *a, **k: Torn(real_fdopen(*a, **k))
vault_module.os.link = link
with closing(connect(root / "cache.db", CACHE)) as cache:
    sync(server, cache)
    vault = open_vault(root / "vault", create=True)
    with closing(vault.open_db()) as vault_db:
        def progress(event):
            if point == "after-commit":
                kill()
        archive(server, cache, vault, vault_db, batch_size=2, progress=progress)
"""


@pytest.mark.parametrize("point", ["mid-write", "after-link", "after-commit"])
def test_kill_9_during_an_archive_leaves_no_partial_file_and_the_next_run_resumes(
    tmp_path: Path, point: str
) -> None:
    """A real kill -9 of the process, at three points; then a new process finishes the job."""
    child = subprocess.run(  # noqa: S603 - this interpreter, on a fixed script
        [sys.executable, "-c", textwrap.dedent(KILLER), str(tmp_path), point],
        cwd=Path(__file__).parents[2],
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert child.returncode == -signal.SIGKILL, child.stderr.decode()
    vault = open_vault(tmp_path / "vault")
    expected = sorted([note(0), note(1), note(2), INVOICE])
    for name, data in vault_files(vault).items():
        assert data in expected, f"a partial file in cur/: {name}"
    if point == "mid-write":
        assert len(temporary_files(vault)) == 1  # Half a message, left in tmp/.
    server = plain_server(3)
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    with (
        closing(connect(tmp_path / "cache.db", CACHE)) as cache,
        closing(vault.open_db()) as vault_db,
    ):
        plan = start_archive(vault, vault_db, cache, ACCOUNT)
        assert plan.job is not None and plan.resumed
        with server.connect() as session:
            result = run_archive(session, vault, vault_db, plan)
        assert result.state is JobState.DONE
        assert sorted(vault_files(vault).values()) == expected
        assert len(bases(vault)) == 4
        assert doctor(vault, vault_db).problems == 0
    assert temporary_files(vault) == []
    assert os.listdir(vault.maildir) == [ACCOUNT]
    assert (tmp_path / "vault" / MAILDIR).is_dir()


# --- From the re-check of #64's archive fixes -------------------------------------------------


def test_a_missing_row_is_never_taken_by_another_message_with_the_same_bytes(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Two messages can hold the same bytes. A row marked missing goes back only to its own
    message, so each keeps what it records. The first, archived again, isn't lost: it is linked
    to the second's file, which holds its bytes, and its own row stays missing (D2, #100)."""
    first = datetime(2020, 1, 1, tzinfo=UTC)
    server = FakeImapServer()
    server.add_message("INBOX", PLAIN, internal_date=first)
    server.add_message("INBOX", PLAIN, internal_date=WHEN)
    sync(server, cache)
    ids = dict(cache.execute("SELECT uid, id FROM server_messages").fetchall())
    archive(server, cache, vault, vault_db, select={"ids": [ids[1]]})
    (lost,) = (vault.maildir / ACCOUNT / "INBOX" / "cur").iterdir()
    lost.unlink()
    assert len(rebuild_index(vault, vault_db).missing) == 1

    archive(server, cache, vault, vault_db, select={"ids": [ids[2]]})

    columns = "uid, internal_date, missing_since IS NOT NULL"
    assert rows(vault_db, f"SELECT {columns} FROM messages ORDER BY id") == [  # noqa: S608
        (1, int(first.timestamp()), 1),
        (2, int(WHEN.timestamp()), 0),
    ]
    again = archive(server, cache, vault, vault_db, select={"ids": [ids[1]]})
    assert again is not None and (again.archived, again.already) == (0, 1)
    assert rows(vault_db, f"SELECT {columns} FROM messages ORDER BY id") == [  # noqa: S608
        (1, int(first.timestamp()), 1),
        (2, int(WHEN.timestamp()), 0),
    ]
    ((second,),) = rows(vault_db, "SELECT id FROM messages WHERE uid = 2")
    assert last_items(vault_db) == [("INBOX", 1, "done", second)]
    assert len(vault_files(vault)) == 1
    assert doctor(vault, vault_db).problems == 1


def test_a_missing_file_on_gmail_is_fetched_again(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A row marked missing is no copy by its X-GM-MSGID either, when the archive is planned
    or when it runs: the message is fetched from All Mail again, and takes its row back."""
    server = gmail_server()
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    vault_db.execute("UPDATE messages SET archived_at = 99")
    lost = sorted((vault.maildir / ACCOUNT / "[Gmail]" / "All Mail" / "cur").iterdir())[0]
    data = lost.read_bytes()
    lost.unlink()
    assert len(rebuild_index(vault, vault_db).missing) == 1

    result = archive(server, cache, vault, vault_db)

    assert result is not None and (result.archived, result.failed) == (1, 0)
    assert lost.read_bytes() == data
    assert rows(vault_db, "SELECT count(*), sum(missing_since IS NULL) FROM messages") == [(2, 2)]
    assert rows(vault_db, "SELECT DISTINCT archived_at FROM messages") == [(99,)]
    assert doctor(vault, vault_db).problems == 0


def test_a_missing_file_is_fetched_again_after_a_uidvalidity_reset(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A row marked missing is no copy by its bytes either: after a reset, the others are known
    by their bytes, and the lost one is written again under its new UIDVALIDITY, taking its row
    back."""
    server = plain_server(3)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    lost, before = _lose_a_file(vault, vault_db)
    server.reset_uidvalidity("INBOX")
    sync(server, cache)

    result = archive(server, cache, vault, vault_db)

    assert result is not None and (result.archived, result.already) == (1, 2)
    assert not lost.exists()  # Its old name stays free; the new file has the new UIDVALIDITY.
    assert len(vault_files(vault)) == 3
    revived = rows(
        vault_db, "SELECT archived_at, missing_since FROM messages WHERE id = ?", before[0]
    )
    assert revived == [(99, None)]
    assert rows(vault_db, "SELECT count(*) FROM messages") == [(3,)]
    assert doctor(vault, vault_db).problems == 0


def test_a_crash_then_mail_renumbered_and_expunged_before_a_sync_records_its_files(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run sees the reset that the cache hasn't: none of its messages can be fetched under
    their UIDs, not even the one expunged, so each is recorded from the file the crash left."""
    server = plain_server(3)
    sync(server, cache)
    _crash_before_the_first_rows(server, cache, vault, vault_db, monkeypatch)
    server.expunge("INBOX", [2])
    server.reset_uidvalidity("INBOX")

    result = archive(server, cache, vault, vault_db)

    assert result is not None and result.job == 1
    assert (result.archived, result.skipped, result.problems) == (3, 0, [])
    assert rows(vault_db, "SELECT uid FROM messages ORDER BY uid") == [(1,), (2,), (3,)]
    assert doctor(vault, vault_db).problems == 0


@pytest.mark.parametrize("reset", [False, True], ids=["expunged", "expunged-and-reset"])
@pytest.mark.parametrize("selection", ["folder", "ids"])
def test_after_a_crash_any_selection_records_the_file_of_mail_that_left(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    reset: bool,
    selection: str,
) -> None:
    """Once a sync has seen the message leave, the next start of any archive records its file,
    and the job that wrote it ends, rather than wait for its own selection again."""
    server = plain_server(3)
    sync(server, cache)
    _crash_before_the_first_rows(server, cache, vault, vault_db, monkeypatch)
    server.expunge("INBOX", [2])
    if reset:
        server.reset_uidvalidity("INBOX")
    sync(server, cache)
    select: dict[str, object] = {"folder": "INBOX"}
    if selection == "ids":
        select = {"ids": [row_id for (row_id,) in cache.execute("SELECT id FROM server_messages")]}

    archive(server, cache, vault, vault_db, select=select)

    report = doctor(vault, vault_db)
    assert (report.orphans, report.problems) == ([], 0)
    assert len(vault_files(vault)) == 3
    assert rows(vault_db, "SELECT count(*) FROM messages") == [(3,)]
    assert start_archive(vault, vault_db, cache, ACCOUNT, folder="Archive").job is None
    assert rows(vault_db, "SELECT count(*) FROM jobs WHERE state = 'active'") == [(0,)]


def test_a_job_whose_message_left_before_it_was_fetched_ends_with_any_selection(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Its item is skipped as gone at the next start, so the job ends once the rest are in."""
    server = plain_server(3)
    sync(server, cache)
    interrupted = start_archive(vault, vault_db, cache, ACCOUNT)  # Journaled, never run.
    assert interrupted.job is not None
    server.expunge("INBOX", [2])
    sync(server, cache)

    archive(server, cache, vault, vault_db, select={"folder": "INBOX"})
    assert start_archive(vault, vault_db, cache, ACCOUNT, folder="Archive").job is None

    assert load_job(vault_db, interrupted.job.id).state is JobState.DONE
    states = rows(
        vault_db,
        "SELECT uid, state, error FROM job_items WHERE job_id = ? ORDER BY uid",
        interrupted.job.id,
    )
    assert states == [(1, "done", None), (2, "skipped", jobs_module._GONE), (3, "done", None)]


def test_after_a_reset_the_old_items_are_skipped_quietly_once_a_sync_has_the_new_uids(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The same selection, after the reset and a sync, archives the messages under their new
    UIDs; the items under the old ones end at the start, without a warning, and the run
    reports no problem, so the command exits 0 rather than 2."""
    server = plain_server(2)
    sync(server, cache)
    plan = start_archive(vault, vault_db, cache, ACCOUNT)  # Journaled, never run.
    assert plan.job is not None
    server.reset_uidvalidity("INBOX")
    sync(server, cache)

    result = archive(server, cache, vault, vault_db)

    assert result is not None and (result.archived, result.skipped, result.problems) == (2, 0, [])
    assert load_job(vault_db, plan.job.id).state is JobState.DONE
    skipped = rows(
        vault_db, "SELECT job_id, count(*), error FROM job_items WHERE state = 'skipped'"
    )
    assert skipped == [(plan.job.id, 2, jobs_module._SUPERSEDED)]
    assert len(vault_files(vault)) == 2


def test_a_job_of_only_renumbered_items_ends_whatever_archives_their_mail(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A job journaled for INBOX, then INBOX reset and synced, and its mail archived by another
    selection: the cache has dropped the old rows, and has INBOX under another UIDVALIDITY, so
    the next start of any archive ends the job, rather than only --folder INBOX again."""
    server = plain_server(2)
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    sync(server, cache)
    inbox = start_archive(vault, vault_db, cache, ACCOUNT, folder="INBOX")  # Never run.
    assert inbox.job is not None
    server.reset_uidvalidity("INBOX")
    sync(server, cache)

    archive(server, cache, vault, vault_db)  # The whole account, under the new UIDs.

    assert load_job(vault_db, inbox.job.id).state is JobState.DONE
    assert rows(vault_db, "SELECT count(*) FROM jobs WHERE state = 'active'") == [(0,)]
    assert len(vault_files(vault)) == 3


def test_the_run_skips_old_items_quietly_once_the_job_has_the_new_uids(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """When the cache can't tell the folder was renumbered, as with no UIDVALIDITY of its own
    yet, the run still knows the job holds the folder's messages under their new UIDs, and
    skips the old items without calling them a problem."""
    server = plain_server(2)
    sync(server, cache)
    plan = start_archive(vault, vault_db, cache, ACCOUNT)  # Journaled, never run.
    assert plan.job is not None
    server.reset_uidvalidity("INBOX")
    sync(server, cache)
    cache.execute("UPDATE folders SET uidvalidity = NULL WHERE name = 'INBOX'")

    result = archive(server, cache, vault, vault_db)

    assert result is not None and result.job == plan.job.id
    assert (result.archived, result.skipped, result.problems) == (2, 2, [])
    skipped = rows(vault_db, "SELECT count(*), error FROM job_items WHERE state = 'skipped'")
    assert skipped == [(2, jobs_module._SUPERSEDED)]


def test_the_split_breaker_comes_back_on_once_the_server_sends_again(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A batch refused message by message stops the splitting, but only until a fetch comes
    back: a later batch with one message the server won't send still fails only that one."""
    server = plain_server(12)
    sync(server, cache)

    def refuse(uids: tuple[int, ...]) -> bool:
        return set(uids) <= {1, 2, 3, 4} or 10 in uids

    with server.connect() as session:
        result = archive_with(
            Scripted(session, refuse=refuse), cache, vault, vault_db, batch_size=4
        )

    assert (result.archived, result.failed) == (7, 5)
    assert sorted(uid for _, uid, _ in result.problems) == [1, 2, 3, 4, 10]


def test_the_log_counts_one_message_as_one(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The roll-forward's summary and a refused search's warning say "1 message", not "1
    messages"."""
    server = plain_server(1)
    sync(server, cache)
    assert start_archive(vault, vault_db, cache, ACCOUNT, folder="INBOX").job is not None
    caplog.set_level(logging.INFO, logger="mail_archive.core.jobs")
    with server.connect() as session:
        refusing = Scripted(session, leave_out=frozenset({1}), search_refused=True)
        archive_with(refusing, cache, vault, vault_db)
    archive(server, cache, vault, vault_db)
    start_archive(vault, vault_db, cache, ACCOUNT, folder="Archive")  # Rolls the first job on.
    lines = [record.getMessage() for record in caplog.records]
    assert "couldn't tell whether 1 message of INBOX is still there: NO search failed" in lines
    assert any(
        line.startswith("rolled work's archive jobs forward: 1 message found in the vault")
        and line.endswith(", 1 job done")
        for line in lines
    ), lines


def test_the_log_names_each_message_that_failed_or_was_skipped(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The CLI prints the first problems and says the log has them all, so it has, by UID."""
    server = plain_server(3)
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    sync(server, cache)
    server.fail("examine", folder="Archive", error=ImapCommandError("NO not today"))
    server.expunge("INBOX", [3])
    caplog.set_level(logging.INFO, logger="mail_archive.core.jobs")
    with server.connect() as session:
        refusing = Scripted(session, refuse=lambda uids: 2 in uids)
        result = archive_with(refusing, cache, vault, vault_db)
    assert (result.archived, result.failed, result.skipped) == (1, 2, 1)
    lines = [record.getMessage() for record in caplog.records]
    for expected in (
        "1 message of Archive, UIDs 1, failed: the server won't open it: NO not today",
        "UID 2 of INBOX failed: the server refused the fetch",
        "1 message of INBOX, UIDs 3, skipped: it is no longer on the server",
    ):
        assert any(line.startswith(expected) for line in lines), expected
    assert jobs_module._uid_set([7, 1, 2, 3, 5, 6, 9]) == "1:3,5:7,9"


def test_one_search_a_folder_tells_what_left_for_every_batch(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A reply that leaves messages out costs one UID SEARCH ALL a run, not one a batch; a later
    batch asks again only about the UIDs it lacks that the search found, with UID SEARCH UID."""
    server = plain_server(6)
    sync(server, cache)
    server.calls.clear()
    with server.connect() as session:
        dropping = Scripted(session, leave_out=frozenset({1, 3, 5}))
        result = archive_with(dropping, cache, vault, vault_db, batch_size=2)
    assert (result.archived, result.failed) == (3, 3)
    assert server.calls.count("search_all_uids") == 1
    assert [call.uids for call in server.calls.matching("search_uids")] == [(3,), (5,)]


@pytest.mark.parametrize("left", [False, True], ids=["no-file", "a-file-a-crash-left"])
def test_a_message_that_leaves_after_the_folders_search_isnt_failed_as_still_there(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    left: bool,
) -> None:
    """The folder's one search is trusted only for what it didn't find: a message expunged
    since, before its own batch, is asked about again, and is gone, not failed for a later job
    that no sync would give it. And a file a crash left for a message left out of a reply is
    recorded, whether the message is still there or not, so no such file stays unrecorded."""
    server = plain_server(3)
    sync(server, cache)
    if left:
        _crash_before_the_first_rows(server, cache, vault, vault_db, monkeypatch)
    server.before("fetch_messages", lambda: server.expunge("INBOX", [3]), folder="INBOX", nth=3)
    server.calls.clear()
    with server.connect() as session:
        dropping = Scripted(session, leave_out=frozenset({1}))
        result = archive_with(dropping, cache, vault, vault_db, batch_size=1)

    assert server.calls.count("search_all_uids") == 1  # In batch 1, which UID 3 was still in.
    if left:
        assert (result.archived, result.failed, result.skipped, result.problems) == (3, 0, 0, [])
        assert doctor(vault, vault_db).problems == 0
    else:
        assert (result.archived, result.failed, result.skipped) == (1, 1, 1)
        assert [(uid, reason) for _, uid, reason in result.problems] == [(1, jobs_module._LEFT_OUT)]
    assert result.state is JobState.DONE


@pytest.mark.parametrize("where", ["directory", "write", "read-back"])
def test_a_file_error_that_isnt_the_whole_vaults_costs_only_what_it_concerns(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    where: str,
) -> None:
    """Permission denied on one folder's directory, or one file, or its read-back, fails only
    that folder's messages, or that message; the rest archive and the job ends."""
    server = plain_server(3)
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    sync(server, cache)
    denied = PermissionError(errno.EACCES, "Permission denied")
    if where == "directory":
        real_init = vault_module.FolderWriter.__init__

        def init(self: vault_module.FolderWriter, vault: Vault, folder: object) -> None:
            if folder.path == "Archive":  # type: ignore[attr-defined]
                raise denied
            real_init(self, vault, folder)  # type: ignore[arg-type]

        monkeypatch.setattr(vault_module.FolderWriter, "__init__", init)
        expected = ("Archive", 1, "its directory in the vault can't be made: Permission denied")
    else:
        method = "write" if where == "write" else "verify"
        real = getattr(vault_module.FolderWriter, method)

        def failing(self: vault_module.FolderWriter, *args: object) -> object:
            name = args[0] if method == "write" else args[0].name  # type: ignore[attr-defined]
            if str(name).startswith("1700000001-2:"):
                raise denied
            return real(self, *args)

        monkeypatch.setattr(vault_module.FolderWriter, method, failing)
        what = "written" if where == "write" else "read back"
        expected = ("INBOX", 2, f"its file can't be {what}: Permission denied")

    result = archive(server, cache, vault, vault_db)

    assert result is not None and result.state is JobState.DONE
    assert (result.archived, result.failed, result.problems) == (3, 1, [expected])


@pytest.mark.parametrize("when", ["between-folders", "between-batches"])
def test_a_vault_pulled_out_between_batches_stops_the_run_as_gone(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    tmp_path: Path,
    when: str,
) -> None:
    """Not as a database error, such as the one vault.db gives once its directory is gone, and
    before anything more is fetched: the run stops with VaultGone, the job stays active, and
    once the drive is back the next run finishes, with nothing archived twice."""
    server = plain_server(2)
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    sync(server, cache)
    away = tmp_path / "unplugged"

    def pull(event: ArchiveProgress) -> None:
        if not away.exists() and (when == "between-folders" or event.folder == "INBOX"):
            vault.root.rename(away)

    server.calls.clear()
    with pytest.raises(jobs_module.VaultGone, match="is gone; is its drive connected"):
        archive(server, cache, vault, vault_db, batch_size=1, progress=pull)
    away.rename(vault.root)
    fetched = [call.folder for call in server.calls.matching("fetch_messages")]
    assert fetched == (["Archive"] if when == "between-folders" else ["Archive", "INBOX"])
    assert load_job(vault_db, 1).state is JobState.ACTIVE
    done = len(fetched)
    assert rows(vault_db, "SELECT count(*) FROM messages") == [(done,)]
    result = archive(server, cache, vault, vault_db)
    assert result is not None and (result.job, result.archived) == (1, 3 - done)
    assert len(vault_files(vault)) == 3


def test_a_vault_pulled_out_mid_batch_stops_the_run_as_gone(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file that can't be written because the vault's directory went is no file's failure."""
    server = plain_server(2)
    sync(server, cache)
    away = tmp_path / "unplugged"

    def gone(self: vault_module.FolderWriter, *args: object) -> object:
        vault.root.rename(away)
        raise FileNotFoundError(errno.ENOENT, "No such file or directory")

    monkeypatch.setattr(vault_module.FolderWriter, "write", gone)
    with pytest.raises(jobs_module.VaultGone):
        archive(server, cache, vault, vault_db)
    away.rename(vault.root)
    assert rows(vault_db, "SELECT count(*) FROM job_items WHERE state = 'pending'") == [(2,)]


def test_a_vault_pulled_out_before_the_run_or_after_its_last_batch_is_told_as_gone(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection, tmp_path: Path
) -> None:
    """Starting an archive writes vault.db, and so does a run's end: with the vault's directory
    gone, both say so with VaultGone rather than vault.db's error, as #29 needs to tell them."""
    server = plain_server(2)
    sync(server, cache)
    away = tmp_path / "unplugged"
    vault.root.rename(away)
    with pytest.raises(jobs_module.VaultGone, match="is gone; is its drive connected"):
        start_archive(vault, vault_db, cache, ACCOUNT)
    away.rename(vault.root)
    assert rows(vault_db, "SELECT count(*) FROM jobs") == [(0,)]

    def pull(event: ArchiveProgress) -> None:
        vault.root.rename(away)

    with pytest.raises(jobs_module.VaultGone):
        archive(server, cache, vault, vault_db, progress=pull)  # One batch: then the end.
    away.rename(vault.root)
    assert load_job(vault_db, 1).state is JobState.ACTIVE
    assert archive(server, cache, vault, vault_db) is None  # Nothing left: it finishes.
    assert load_job(vault_db, 1).state is JobState.DONE


@pytest.mark.parametrize("when", ["between-folders", "between-batches"])
def test_a_vault_at_a_drives_top_unmounted_mid_run_stops_it_with_nothing_made_below(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    tmp_path: Path,
    when: str,
) -> None:
    """A lazy unmount (umount -l) keeps vault.db open on the drive, and leaves the drive's mount
    point behind: for a vault at the drive's top, its directory, there still but empty, on the
    disk below. The run stops with VaultGone, its marker gone, before a folder whose directory
    and row were made by an earlier job gets its Maildir/ directories made again there, and
    its mail written there (#66). Once the drive is back, the next run finishes, with nothing
    archived twice."""
    server = plain_server(1)
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    sync(server, cache)
    archive(server, cache, vault, vault_db)  # Both folders have their rows and directories.
    for folder, number in (("Archive", 3), ("INBOX", 1), ("INBOX", 2)):
        server.add_message(folder, note(number), internal_date=WHEN)
    sync(server, cache)
    drive = tmp_path / "drive"

    def unmount(event: ArchiveProgress) -> None:
        if not drive.exists() and (when == "between-folders" or event.folder == "INBOX"):
            vault.root.rename(drive)  # The drive goes, vault.db still open on it,
            vault.root.mkdir()  # and its mount point stays, empty.

    server.calls.clear()
    with pytest.raises(jobs_module.VaultGone, match="marker, .* is gone, as when the vault's"):
        archive(server, cache, vault, vault_db, batch_size=1, progress=unmount)
    assert list(vault.root.iterdir()) == []  # Nothing made on the disk below.
    vault.root.rmdir()
    drive.rename(vault.root)
    fetched = [call.folder for call in server.calls.matching("fetch_messages")]
    assert fetched == (["Archive"] if when == "between-folders" else ["Archive", "INBOX"])
    assert load_job(vault_db, 2).state is JobState.ACTIVE
    done = len(fetched)
    assert rows(vault_db, "SELECT count(*) FROM messages") == [(2 + done,)]
    result = archive(server, cache, vault, vault_db)
    assert result is not None and (result.job, result.archived) == (2, 3 - done)
    assert len(vault_files(vault)) == 5


def test_a_new_file_that_reads_back_other_bytes_fails_and_is_left_as_it_is(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file whose bytes on disk aren't the ones fetched fails its message, with no record,
    and stays where it is for someone to look at; the next archive won't write over it."""
    server = plain_server(2)
    sync(server, cache)
    real_write = vault_module.FolderWriter.write

    def write(self: vault_module.FolderWriter, name: str, data: bytes, sha256: str) -> object:
        written = real_write(self, name, data, sha256)
        if name.startswith("1700000001-2:"):
            (self.directory / "cur" / name).write_bytes(data + b"changed")  # As a failing disk.
        return written

    monkeypatch.setattr(vault_module.FolderWriter, "write", write)
    result = archive(server, cache, vault, vault_db)

    assert result is not None and (result.archived, result.failed) == (1, 1)
    ((folder, uid, reason),) = result.problems
    assert (folder, uid) == ("INBOX", 2)
    assert "reads back with sha256" in reason and "the file is left as it is" in reason
    assert rows(vault_db, "SELECT uid FROM messages") == [(1,)]
    assert len(vault_files(vault)) == 2
    monkeypatch.undo()
    again = archive(server, cache, vault, vault_db)
    assert again is not None and again.failed == 1
    assert "holding different bytes; it is left as it is" in again.problems[0][2]


def test_the_start_names_a_temporary_file_it_leaves_beside_a_file_a_crash_left(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Recording a crash's file when its message has left, the start of an archive opens the
    folder's writer, which keeps a tmp/ file whose name is in cur/; the log says so, as a run's
    does."""
    server = plain_server(3)
    sync(server, cache)
    _crash_before_the_first_rows(server, cache, vault, vault_db, monkeypatch)
    folder = vault.maildir / ACCOUNT / "INBOX"
    (name,) = [path.name for path in (folder / "cur").iterdir() if "-1:" in path.name]
    (folder / "tmp" / f"0123456789abcdef-{name}").write_bytes(b"half a message")
    server.expunge("INBOX", [1])
    sync(server, cache)
    caplog.set_level(logging.WARNING, logger="mail_archive.core.jobs")

    start_archive(vault, vault_db, cache, ACCOUNT, folder="Archive")

    assert any(
        record.getMessage().startswith(f"left {MAILDIR}/{ACCOUNT}/INBOX/tmp/0123456789abcdef-")
        for record in caplog.records
    )
    assert (folder / "tmp" / f"0123456789abcdef-{name}").exists()


def test_a_new_file_is_verified_right_after_its_write_and_a_found_one_isnt_read_again(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each new file is read back before the next is written; a file found in cur/ was hashed
    as it was read, so it isn't read again."""
    server = plain_server(3)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    (vault.maildir / ACCOUNT / "INBOX" / "cur" / "1700000001-2:2,.eml").unlink()
    for table in ("job_items", "jobs", "messages"):  # 1 and 3 are files without rows now.
        vault_db.execute(f"DELETE FROM {table}")  # noqa: S608
    vault_db.commit()
    calls: list[str] = []
    real_write, real_verify = vault_module.FolderWriter.write, vault_module.FolderWriter.verify

    def write(self: vault_module.FolderWriter, name: str, data: bytes, sha256: str) -> object:
        calls.append(f"write {name}")
        return real_write(self, name, data, sha256)

    def verify(self: vault_module.FolderWriter, written: vault_module.Written) -> None:
        calls.append(f"verify {written.name}")
        real_verify(self, written)

    monkeypatch.setattr(vault_module.FolderWriter, "write", write)
    monkeypatch.setattr(vault_module.FolderWriter, "verify", verify)

    result = archive(server, cache, vault, vault_db)

    assert result is not None and (result.archived, result.failed) == (3, 0)
    assert calls == [
        "write 1700000001-1:2,.eml",
        "write 1700000001-2:2,.eml",
        "verify 1700000001-2:2,.eml",
        "write 1700000001-3:2,.eml",
    ]


# --- Messages whose headers sync couldn't read (#56's minimal rows) ---------------------------


class Unreadable:
    """A session whose header rows for some messages can't be read, as the adapter leaves out a
    reply it can't parse, so that sync gives those messages minimal rows (#56)."""

    def __init__(self, session: object, uids: frozenset[int]) -> None:
        """Wrap a session.

        Args:
            session: The session.
            uids: The UIDs whose header rows can't be read.
        """
        self._session = session
        self._uids = uids

    def __getattr__(self, name: str) -> object:
        """Pass every other call to the wrapped session.

        Args:
            name: The attribute.

        Returns:
            The wrapped session's attribute.
        """
        return getattr(self._session, name)

    def fetch_headers(self, uids: Iterable[int]) -> list:
        """Fetch header rows, leaving out the unreadable ones.

        Args:
            uids: The UIDs.

        Returns:
            The rows.
        """
        rows = self._session.fetch_headers(uids)  # type: ignore[attr-defined]
        return [row for row in rows if row.uid not in self._uids]


@pytest.mark.parametrize("gmail", [False, True], ids=["imap", "gmail"])
def test_a_message_whose_headers_cant_be_read_is_archived_without_a_date(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection, gmail: bool
) -> None:
    """Its minimal row has no INTERNALDATE, so a date range leaves it out, and the account or its
    folder saves it: its vault row has no date, nor on Gmail its labels, and the minimal row's
    identity, so the next archive finds it in the vault, and so does rebuild-index's fill-in."""
    if gmail:
        server = FakeImapServer(gmail=True)
        for gm_msgid, message in ((101, PLAIN), (102, INVOICE), (103, NEWSLETTER)):
            server.add_message("INBOX", message, gm_msgid=gm_msgid, internal_date=WHEN)
        folder = "[Gmail]/All Mail"
    else:
        server = plain_server(3)
        folder = "INBOX"
    with server.connect() as session:
        assert sync_account(Unreadable(session, frozenset({2})), cache, ACCOUNT).swept
    ((identity, size),) = cache.execute(
        "SELECT m.identity, m.size FROM server_messages m JOIN folders f ON f.id = m.folder_id "
        "WHERE f.name = ? AND m.unreadable_headers = 1 AND m.internal_date IS NULL",
        (folder,),
    ).fetchall()

    dated = start_archive(vault, vault_db, cache, ACCOUNT, after=WHEN - timedelta(days=1))
    assert dated.matched == 2  # Left out: it has no date to compare.
    result = archive(server, cache, vault, vault_db)

    assert result is not None and (result.archived, result.failed) == (3, 0)
    row = rows(
        vault_db, "SELECT internal_date, labels, identity, rfc822_size FROM messages WHERE uid = 2"
    )
    assert row == [(None, None, identity, size)]
    again = start_archive(vault, vault_db, cache, ACCOUNT)
    assert (again.job, again.matched, again.filled) == (None, 3, 0)
    assert rows(vault_db, "SELECT count(*) FROM jobs WHERE state = 'active'") == [(0,)]
    columns = "uid, gm_msgid, rfc822_size, identity, internal_date, labels"
    before = rows(vault_db, f"SELECT {columns} FROM messages ORDER BY uid")  # noqa: S608
    vault_db.close()
    vault.db_path.unlink()
    with closing(open_vault(vault.root, rebuilding=True).open_db()) as rebuilt:
        rebuild_index(vault, rebuilt)
        assert start_archive(vault, rebuilt, cache, ACCOUNT).filled == 3
        assert rows(rebuilt, f"SELECT {columns} FROM messages ORDER BY uid") == before  # noqa: S608
        assert start_archive(vault, rebuilt, cache, ACCOUNT).filled == 0
        assert doctor(vault, rebuilt).problems == 0


# --- Bytes the vault holds already, in any folder (#90) ---------------------------------------


def without_message_id(raw: bytes) -> bytes:
    """Take a message's Message-ID field out, as some mail has none.

    Args:
        raw: The message, whose Message-ID field takes one line.

    Returns:
        Its bytes without that line.
    """
    lines = raw.split(b"\r\n")
    return b"\r\n".join(line for line in lines if not line.startswith(b"Message-ID:"))


def last_items(vault_db: sqlite3.Connection) -> list[tuple]:
    """Read the items of the newest job: each one's folder, UID, state and vault row."""
    return rows(
        vault_db,
        "SELECT folder, uid, state, message FROM job_items "
        "WHERE job_id = (SELECT max(id) FROM jobs) ORDER BY id",
    )


@pytest.mark.parametrize("message_id", [True, False], ids=["message-id", "no-message-id"])
@pytest.mark.parametrize("where", ["another-folder", "another-uid", "same-batch"])
def test_bytes_a_vault_file_holds_in_any_folder_are_linked_with_no_second_file(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    where: str,
    message_id: bool,
) -> None:
    """A message whose bytes a file of the account holds, with or without a Message-ID, gets no
    file of its own: the file is in another folder, as for a copy another client made, under
    another UID of its own folder, or written for another message of the same batch. Its item
    is done with that file's row, which stays as it was, and nothing is left to archive."""
    raw = note(1) if message_id else without_message_id(note(1))
    server = plain_server()
    server.add_message("INBOX", raw, internal_date=WHEN)
    if where != "same-batch":
        sync(server, cache)
        archive(server, cache, vault, vault_db)
    folder = "Archive" if where == "another-folder" else "INBOX"
    uid = server.add_message(folder, raw, internal_date=WHEN + timedelta(days=1))
    sync(server, cache)
    files = vault_files(vault)
    before = rows(vault_db, "SELECT * FROM messages")

    result = archive(server, cache, vault, vault_db)

    assert result is not None and result.failed == 0
    assert (result.archived, result.already) == ((1, 1) if where == "same-batch" else (0, 1))
    ((copy, kept),) = rows(vault_db, "SELECT id, file_name FROM messages")
    assert [path.rpartition("/")[2] for path in vault_files(vault)] == [kept]
    if where != "same-batch":
        assert vault_files(vault) == files
        assert rows(vault_db, "SELECT * FROM messages") == before
    assert last_items(vault_db)[-1] == (folder, uid, "done", copy)
    assert start_archive(vault, vault_db, cache, ACCOUNT).job is None
    assert doctor(vault, vault_db).problems == 0


def test_a_message_that_shares_only_a_message_id_or_a_size_gets_a_file_of_its_own(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Proof is the bytes, never a Message-ID or a size: a message with an archived one's
    Message-ID, its size, or both, but other bytes, is archived to a file of its own."""
    raw = note(1)
    server = plain_server()
    server.add_message("INBOX", raw, internal_date=WHEN)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    same_id = raw.replace(b"This is note 1.", b"This is note one.")
    same_size = note(2)
    both = raw.replace(b"This is note 1.", b"This is note I.")
    assert len(same_size) == len(both) == len(raw) != len(same_id)
    for other in (same_id, same_size, both):
        server.add_message("Archive", other, internal_date=WHEN)
    sync(server, cache)

    result = archive(server, cache, vault, vault_db)

    assert result is not None and (result.archived, result.already) == (3, 0)
    assert sorted(vault_files(vault).values()) == sorted([raw, same_id, same_size, both])


def test_another_accounts_files_never_count(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The same bytes in another account's vault files are that account's: this one's message
    is archived to a file of its own, under its own account."""
    home, work = plain_server(), plain_server()
    for server in (home, work):
        server.add_message("INBOX", PLAIN, internal_date=WHEN)
    sync(home, cache, "home")
    archive(home, cache, vault, vault_db, "home")
    sync(work, cache)

    result = archive(work, cache, vault, vault_db)

    assert result is not None and (result.archived, result.already) == (1, 0)
    assert [path.partition("/")[0] for path in vault_files(vault)] == ["home", ACCOUNT]
    assert rows(vault_db, "SELECT account FROM messages ORDER BY id") == [("home",), (ACCOUNT,)]


def _lose_the_file_of_a_copy(
    server: FakeImapServer, cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> Path:
    """Archive PLAIN from INBOX, lose its file, and copy it to Archive, as another client would.

    Args:
        server: A plain server, with nothing in it yet.
        cache: The cache.
        vault: The vault.
        vault_db: Its vault.db.

    Returns:
        The lost file, whose row rebuild-index marked missing.
    """
    server.add_message("INBOX", PLAIN, internal_date=WHEN)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    (lost,) = (vault.maildir / ACCOUNT / "INBOX" / "cur").iterdir()
    lost.unlink()
    assert len(rebuild_index(vault, vault_db).missing) == 1
    server.add_message("Archive", PLAIN, internal_date=WHEN)
    sync(server, cache)
    return lost


def test_a_file_rebuild_index_found_missing_never_counts(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A row whose file is gone is no copy: a message with its bytes in another folder gets a
    file of its own."""
    server = plain_server()
    _lose_the_file_of_a_copy(server, cache, vault, vault_db)

    result = archive(server, cache, vault, vault_db, select={"folder": "Archive"})

    assert result is not None and (result.archived, result.already) == (1, 0)
    assert [path.partition("/cur/")[0] for path in vault_files(vault)] == [f"{ACCOUNT}/Archive"]


def test_a_message_whose_own_file_went_missing_is_linked_to_another_folders_copy(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A message whose own row rebuild-index found missing, archived again while another
    folder's file of the account holds its bytes, is linked to that file like any other copy
    (D2, #100): no file is written, and its own row stays marked missing, for doctor."""
    server = plain_server()
    lost = _lose_the_file_of_a_copy(server, cache, vault, vault_db)
    archive(server, cache, vault, vault_db, select={"folder": "Archive"})
    files = vault_files(vault)
    ((own,),) = rows(vault_db, "SELECT id FROM messages WHERE missing_since IS NOT NULL")
    ((other,),) = rows(vault_db, "SELECT id FROM messages WHERE missing_since IS NULL")

    result = archive(server, cache, vault, vault_db)

    assert result is not None and (result.archived, result.already, result.failed) == (0, 1, 0)
    assert vault_files(vault) == files
    assert not lost.exists()
    assert last_items(vault_db) == [("INBOX", 1, "done", other)]
    assert rows(vault_db, "SELECT id FROM messages WHERE missing_since IS NOT NULL") == [(own,)]
    assert doctor(vault, vault_db).problems == 1
    assert start_archive(vault, vault_db, cache, ACCOUNT).job is None


@pytest.mark.parametrize("runs", [1, 2], ids=["one-batch", "two-runs"])
def test_on_gmail_a_file_of_another_x_gm_msgid_never_counts(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection, runs: int
) -> None:
    """On Gmail a copy is keyed by its X-GM-MSGID, with its labels (D2): two messages with the
    same bytes but X-GM-MSGIDs of their own each get a file and a row, in one batch or two."""
    server = FakeImapServer(gmail=True)
    server.add_message("INBOX", PLAIN, gm_msgid=101, internal_date=WHEN)
    if runs == 2:
        sync(server, cache)
        archive(server, cache, vault, vault_db)
    server.add_message("INBOX", PLAIN, labels={"Receipts"}, gm_msgid=102, internal_date=WHEN)
    sync(server, cache)

    archive(server, cache, vault, vault_db)

    assert rows(vault_db, "SELECT gm_msgid FROM messages ORDER BY gm_msgid") == [(101,), (102,)]
    assert list(vault_files(vault).values()) == [PLAIN, PLAIN]


def test_a_message_whose_twin_in_the_batch_isnt_recorded_fails_and_is_tried_again(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two messages of a batch hold the same bytes, so the second is linked to the file written
    for the first. When vault.db won't record that file, both fail, and the next archive records
    the file and links the second to it, with no second file."""
    server = plain_server()
    for _ in range(2):
        server.add_message("INBOX", PLAIN, internal_date=WHEN)
    sync(server, cache)
    with monkeypatch.context() as patch:
        patch.setattr(jobs_module, "_store", lambda *_, **__: (None, "refused"))
        result = archive(server, cache, vault, vault_db)
    assert result is not None and (result.archived, result.failed) == (0, 2)
    assert [why for _, _, why in result.problems] == ["refused", jobs_module._TWIN_FAILED]

    again = archive(server, cache, vault, vault_db)

    assert again is not None and (again.archived, again.already, again.failed) == (1, 1, 0)
    ((copy,),) = rows(vault_db, "SELECT id FROM messages")
    assert last_items(vault_db) == [("INBOX", 1, "done", copy), ("INBOX", 2, "done", copy)]
    assert len(vault_files(vault)) == 1


def test_the_lookup_of_bytes_in_any_folder_uses_its_index(vault_db: sqlite3.Connection) -> None:
    """The archive looks a fetched message's bytes up through messages_by_account_sha256, from
    vault migration 0005, reading only the rows with them, already in order."""
    plan = " ".join(
        row[-1]
        for row in vault_db.execute(
            f"EXPLAIN QUERY PLAN {jobs_module._HELD}", (ACCOUNT, "ab" * 32, 101, 101)
        )
    )
    assert "USING INDEX messages_by_account_sha256 (account=? AND sha256=?)" in plan, plan
    assert "TEMP B-TREE" not in plan, plan


# --- Mail removed from the vault (#124) -------------------------------------------------------


def vault_row(vault_db: sqlite3.Connection, uid: int) -> int:
    """The vault row of the copy with a UID."""
    ((row,),) = rows(vault_db, "SELECT id FROM messages WHERE uid = ?", uid)
    return row


def cache_ids(cache: sqlite3.Connection) -> dict[int, int]:
    """The header cache's row of each INBOX copy, by UID, as the TUI names them to archive."""
    return dict(
        cache.execute(
            "SELECT m.uid, m.id FROM server_messages m JOIN folders f ON f.id = m.folder_id "
            "WHERE f.name = 'INBOX'"
        ).fetchall()
    )


def removal_records(vault_db: sqlite3.Connection) -> list[tuple]:
    """Each record of mail removed from the vault: its folder's levels and UID."""
    return rows(vault_db, "SELECT segments, uid FROM removed_mail ORDER BY id")


def items_of(vault_db: sqlite3.Connection, job_id: int) -> list[tuple]:
    """A job's items: each one's folder, UID and state."""
    return rows(
        vault_db, "SELECT folder, uid, state FROM job_items WHERE job_id = ? ORDER BY id", job_id
    )


@pytest.mark.parametrize(
    "select",
    [
        {"folder": "INBOX"},
        {},
        {"after": WHEN - timedelta(days=1), "before": WHEN + timedelta(days=1)},
    ],
    ids=["folder", "account", "dates"],
)
def test_an_archive_doesnt_save_mail_removed_from_the_vault_again(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    select: dict[str, object],
) -> None:
    """A folder's archive, an account's and a date range's leave the message the user removed
    from the vault alone while the server has it: no file is written for it, and the plan says
    how many were skipped so."""
    server = plain_server(3)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    kept = [name for name in bases(vault) if not name.endswith("-2")]
    assert len(kept) == 2
    vault_bin.remove(vault, vault_db, vault_row(vault_db, 2))
    assert len(removal_records(vault_db)) == 1

    plan = start_archive(vault, vault_db, cache, ACCOUNT, **select)  # type: ignore[arg-type]

    assert plan.job is None
    assert (plan.matched, plan.removed) == (3, 1)
    assert bases(vault) == kept
    assert temporary_files(vault) == []


def test_mail_removed_from_the_vault_is_skipped_once_the_bin_has_purged_its_entry(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The record outlives the entry: once the bin has purged it, with nothing of the file
    left, an archive of its folder still doesn't save the message again."""
    server = plain_server(2)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    entry = vault_bin.remove(vault, vault_db, vault_row(vault_db, 1))
    report = vault_bin.purge(vault, vault_db, older_than=timedelta(0))
    assert [each.id for each in report.purged] == [entry.id]
    assert vault_bin.entries(vault_db) == []

    plan = start_archive(vault, vault_db, cache, ACCOUNT, folder="INBOX")

    assert plan.job is None and plan.removed == 1
    assert len(vault_files(vault)) == 1


@pytest.mark.parametrize("names", ["itself", "a-selection"])
def test_archiving_it_by_hand_saves_it_again_byte_for_byte_and_drops_the_record(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection, names: str
) -> None:
    """An archive that names the message by id, by itself or in a selection, saves it again,
    with the same bytes; the record of its removal goes, so a folder's archive after that
    treats it as any archived message."""
    server = plain_server(3)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    ((path, data),) = [(name, raw) for name, raw in vault_files(vault).items() if "-2:2," in name]
    vault_bin.remove(vault, vault_db, vault_row(vault_db, 2))
    ids = cache_ids(cache)
    chosen = [ids[2]] if names == "itself" else sorted(ids.values())

    result = archive(server, cache, vault, vault_db, select={"ids": chosen})

    assert result is not None and (result.archived, result.failed) == (1, 0)
    assert vault_files(vault)[path] == data
    assert removal_records(vault_db) == []

    plan = start_archive(vault, vault_db, cache, ACCOUNT, folder="INBOX")

    assert plan.job is None
    assert (plan.matched, plan.removed) == (3, 0)
    assert len(vault_files(vault)) == 3


def test_an_archive_by_a_folders_rows_is_no_archive_by_hand(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A Gmail label folder's archive names its rows by id, since the folder is a view over All
    Mail (D2), and is a folder's archive all the same: it skips the mail the user removed from
    the vault, which an archive by hand of the same rows saves again."""
    server = gmail_server()
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    ((row,),) = rows(vault_db, "SELECT id FROM messages WHERE gm_msgid = 101")
    vault_bin.remove(vault, vault_db, row)
    chosen = [
        found for (found,) in cache.execute("SELECT id FROM server_messages WHERE gm_msgid = 101")
    ]
    assert chosen

    as_folder = start_archive(vault, vault_db, cache, ACCOUNT, ids=chosen, by_hand=False)

    assert as_folder.job is None and as_folder.removed == 1
    assert len(removal_records(vault_db)) == 1

    by_hand = start_archive(vault, vault_db, cache, ACCOUNT, ids=chosen)

    assert by_hand.job is not None and (by_hand.pending, by_hand.removed) == (1, 0)
    assert removal_records(vault_db) == []


def test_an_item_journaled_before_a_removal_is_skipped_rather_than_archived_again(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A job a crash left active holds items journaled before the removal. Starting an archive
    of the folder rolls them forward, so the removed message's item is skipped: resuming the
    job can't save it again, and only the other message is archived."""
    server = plain_server(2)
    sync(server, cache)
    first = start_archive(vault, vault_db, cache, ACCOUNT, folder="INBOX")
    assert first.job is not None and first.pending == 2
    archive(server, cache, vault, vault_db, select={"ids": [cache_ids(cache)[1]]})
    vault_bin.remove(vault, vault_db, vault_row(vault_db, 1))

    plan = start_archive(vault, vault_db, cache, ACCOUNT, folder="INBOX")

    assert plan.job is not None and plan.job.id == first.job.id
    assert (plan.pending, plan.removed) == (1, 1)
    assert items_of(vault_db, first.job.id) == [("INBOX", 1, "skipped"), ("INBOX", 2, "pending")]

    with server.connect() as session:
        result = run_archive(session, vault, vault_db, plan)

    assert (result.archived, result.failed) == (1, 0)
    assert [name.endswith("-2") for name in bases(vault)] == [True]
