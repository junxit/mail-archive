"""The archive job against the fake server: byte-exact copies, Gmail, resumes, crashes, the journal.

Every vault file must hold exactly the bytes ``BODY.PEEK[]`` returned, appear once, and never
be partial in ``cur/``, however the run ends (decisions D2 and D9).
"""

import dataclasses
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

from mail_archive.core import jobs as jobs_module
from mail_archive.core import vault as vault_module
from mail_archive.core.db import CACHE, connect
from mail_archive.core.identity import message_identity
from mail_archive.core.imap import ImapCommandError
from mail_archive.core.jobs import (
    BATCH_SIZE,
    ArchiveProgress,
    JobState,
    load_job,
    pending_items,
    run_archive,
    start_archive,
)
from mail_archive.core.models import RawMessage
from mail_archive.core.vault import MAILDIR, Vault, doctor, open_vault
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
from tests.messages import INVOICE, NEWSLETTER, PLAIN, note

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
    plan = start_archive(vault_db, cache, ACCOUNT)
    assert plan.job is not None
    return run_archive(session, vault, vault_db, plan.job, **options)  # type: ignore[arg-type]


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


def test_gmail_archives_a_message_in_inbox_and_a_label_once(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """One copy per X-GM-MSGID, from All Mail, with its labels in vault.db (D2)."""
    server = gmail_server()
    sync(server, cache)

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
    plan = start_archive(vault_db, cache, ACCOUNT)
    assert plan.job is not None
    vault_db.execute("UPDATE jobs SET params = '{}' WHERE id = ?", (plan.job.id,))
    archive(server, cache, vault, vault_db)  # Another job archives everything.
    server.calls.clear()
    with server.connect() as session:
        result = run_archive(session, vault, vault_db, load_job(vault_db, plan.job.id))
    assert (result.already, result.archived) == (2, 0)
    assert server.calls.count("fetch_messages") == 0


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
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A size mismatch is neither a pass nor a failure; bytes that won't hold still fail."""
    server = plain_server(1)
    sync(server, cache)
    with server.connect() as session:
        doctored = Sizes(
            session,
            lambda raw, count: dataclasses.replace(raw, data=raw.data + b"x" * count),
        )
        result = archive_with(doctored, cache, vault, vault_db)
    assert (result.archived, result.failed) == (0, 1)
    assert "different bytes each time" in result.problems[0][2]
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
    plan = start_archive(vault_db, cache, ACCOUNT)
    assert plan.job is not None and plan.pending == 3 and not plan.resumed
    seen: list[list[tuple]] = []

    def look() -> None:
        with closing(sqlite3.connect(vault.db_path)) as other:
            seen.append(other.execute("SELECT uid, state FROM job_items ORDER BY uid").fetchall())

    server.before("fetch_messages", look)
    with server.connect() as session:
        run_archive(session, vault, vault_db, plan.job)
    assert seen == [[(1, "pending"), (2, "pending"), (3, "pending")]]
    assert rows(vault_db, "SELECT state, message IS NOT NULL FROM job_items") == [("done", 1)] * 3
    assert rows(vault_db, "SELECT state, finished_at IS NOT NULL FROM jobs") == [("done", 1)]


def test_items_move_only_forward(vault_db: sqlite3.Connection) -> None:
    """vault.db's triggers refuse a step back, a finished item moving, and a finished job."""
    vault_db.execute(
        "INSERT INTO jobs (kind, account, params, created_at, updated_at) "
        "VALUES ('archive', 'work', '{}', 1, 1)"
    )
    vault_db.execute(
        "INSERT INTO job_items (job_id, folder, uidvalidity, uid, size, internal_date) "
        "VALUES (1, 'INBOX', 1, 1, 10, 1), (1, 'INBOX', 1, 2, 10, 1)"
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
        start_archive(vault_db, cache, ACCOUNT, after=datetime(2024, 1, 1))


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

    plan = start_archive(vault_db, cache, ACCOUNT)
    assert plan.job is not None
    assert (plan.job.id, plan.resumed, plan.added, plan.pending) == (1, True, 1, 3)
    with server.connect() as session:
        result = run_archive(session, vault, vault_db, plan.job)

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
    """A process killed at some point: nothing after it runs, not even an except clause."""


class Tripwire:
    """Counts the steps an archive takes, and crashes at one of them.

    The steps are each write, flush, link, rename and directory flush, each re-read, each fetch
    and each commit. A crash in a write leaves half the bytes behind, as a kill would.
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


def test_a_crash_at_any_step_leaves_no_partial_file_and_a_rerun_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At every step of an archive, cur/ holds only whole messages; reruns archive each once.

    Every step is tried in turn, so "random points" are all of them. What a crash leaves
    depends on the order of the steps, not on whether a flush reaches the disk itself, so the
    flushes here are plain fsync() calls, each still a step to crash at; that keeps a hundred
    runs fast on macOS, where F_FULLFSYNC takes milliseconds. The tests in test_vault.py check
    that the real writer uses F_FULLFSYNC.
    """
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
        plan = start_archive(vault_db, cache, ACCOUNT)
        assert plan.job is not None and plan.resumed
        with server.connect() as session:
            result = run_archive(session, vault, vault_db, plan.job)
        assert result.state is JobState.DONE
        assert sorted(vault_files(vault).values()) == expected
        assert len(bases(vault)) == 4
        assert doctor(vault, vault_db).problems == 0
    assert temporary_files(vault) == []
    assert os.listdir(vault.maildir) == [ACCOUNT]
    assert (tmp_path / "vault" / MAILDIR).is_dir()
