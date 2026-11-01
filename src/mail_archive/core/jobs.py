"""Jobs: multi-message work, journaled in ``vault.db`` before it starts (decisions D9, invariant 6).

A job is a row in ``vault.db``'s ``jobs`` table, and every message it works on is a row in
``job_items``, written before any work on it starts. An item's state moves only forward
(:class:`ItemState`): ``pending``, ``fetched``, ``written``, ``verified``, ``deleted``, ``done``;
or ``failed`` or ``skipped``, which also end it. ``vault.db``'s triggers refuse any other move,
and any move at all once the job has finished, so no bug can send an item back to redo a step.
A job stays ``active`` until every item has ended, then it is ``done``; or it is ``cancelled``,
which leaves the rest pending for good.

A crash, Ctrl-C or a dropped connection leaves the job active. Running it again carries on with
its pending items, and never redoes one that ended. Starting any archive also rolls the
account's active archive jobs forward: a pending item whose message reached the vault since,
through another job, is done, and a job with nothing left pending is done too.

**Archiving**, the first kind of job, saves messages from a server to the vault:

1. :func:`start_archive` picks the messages from the header cache: on the server at the last
   sync, in the account, folder and dates asked for, and not yet in the vault. On Gmail it takes
   only All Mail, found by its ``\\All`` flag since its name is localized, and each X-GM-MSGID
   once: INBOX and labels are views of All Mail (D2). The same selection, asked for again,
   resumes the active job that has it, adding any messages that match since. A vault row that
   lacks what rebuild-index couldn't restore, such as RFC822.SIZE, is filled in from the header
   cache's row for its message, with no fetch.
2. :func:`run_archive` works through the pending items, folder by folder. It opens each folder
   with ``EXAMINE`` and skips the items whose UIDVALIDITY no longer matches, since their UIDs
   may now name other messages. Then, in batches of :data:`BATCH_SIZE` messages and at most
   :data:`BATCH_BYTES`: ``UID FETCH BODY.PEEK[]``, split in halves down to single messages when
   the server refuses it, so that a message it won't send costs only that message; a second
   fetch of any message whose RFC822.SIZE disagrees with its bytes; the files written and
   verified (:class:`~mail_archive.core.vault.FolderWriter`); and one transaction that records
   them and ends their items. A message the fetch leaves out is looked for with ``UID SEARCH``:
   one still in the folder fails, to be tried again later, and one gone has left the server.

**After a crash.** A crash can leave a batch's files in ``cur/`` without their rows. A run never
writes such a message again: one that has since left the server, or been renumbered by a
UIDVALIDITY change, is recorded from its file; one fetched under a new UIDVALIDITY is matched to
its file by its bytes. A row whose file rebuild-index found missing is no copy: the message is
fetched again, and the file written takes that row back, provided it holds the bytes the row
records.

**Errors** cost what they concern: a folder whose directory can't be made, its messages; a
message that can't be written, that message. A full, read-only or failing disk, or a vault
whose directory is gone, stops the run, with the job left active.

It reads the server only through the read-only session, so it can't change it (D9, invariant 7).

**For #14** (archive & delete): a job kind of its own, whose items go through the same archive
steps to ``verified``, then through its delete steps to ``deleted`` and ``done``. An item that
archiving finds already in the vault, or records from a file a crash left, is done without its
file being compared with the server's bytes, so the delete steps must verify that file in the
same job before deleting anything (D9, invariant 1).

**For #29** (the TUI): :func:`start_archive` takes the ids of the header cache's rows, for a
message or a selection, and :func:`run_archive` reports :class:`ArchiveProgress` and stops
between batches when its ``cancel`` event is set. Both belong in a thread worker (D6).

Typical usage example:

    with vault_lock(lock_dir, vault):
        plan = start_archive(vault_db, cache, "work", folder="INBOX")
        if plan.job is not None:
            with open_session(account) as session:
                result = run_archive(session, vault, vault_db, plan.job)
"""

import errno
import hashlib
import itertools
import json
import logging
import sqlite3
import threading
from collections import defaultdict
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

from mail_archive.core.db import transaction
from mail_archive.core.imap import ImapCommandError, ImapConnectionError, ImapSession
from mail_archive.core.models import RawMessage
from mail_archive.core.text import safe_line
from mail_archive.core.vault import (
    FolderWriter,
    Vault,
    VaultError,
    VaultFolder,
    VaultGone,
    VerificationError,
    WriteConflict,
    Written,
    find_vault_folder,
    folder_segments,
    message_file_name,
    message_id_of,
    parse_file_name,
    vault_folder,
    vault_identity,
)

#: The kind of an archive job.
ARCHIVE = "archive"

#: The most messages one ``UID FETCH BODY.PEEK[]`` asks for.
BATCH_SIZE = 200

#: The most bytes, by RFC822.SIZE, one fetch asks for, so a batch of large messages stays small
#: in memory. A message larger than this is fetched alone.
BATCH_BYTES = 32 * 2**20

#: The errors that mean the vault can't be written at all, rather than one folder or file:
#: a full disk or quota, a read-only one, or one failing. They stop a run.
_VAULT_WIDE = frozenset(
    {errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EIO, errno.ENXIO, errno.ENODEV}
)

logger = logging.getLogger(__name__)


class JobState(StrEnum):
    """Where a job is.

    Attributes:
        ACTIVE: Running, or stopped by a crash, Ctrl-C or a lost connection: it resumes.
        DONE: Every item has ended.
        CANCELLED: Stopped on request; its pending items stay pending, and it never resumes.
    """

    ACTIVE = "active"
    DONE = "done"
    CANCELLED = "cancelled"


class ItemState(StrEnum):
    """Where an item is. It moves only forward, in this order; the last three end it.

    Archiving takes an item from PENDING to DONE in one step, once its file is written,
    verified and recorded. The states between are for #14's delete steps.
    """

    PENDING = "pending"
    FETCHED = "fetched"
    WRITTEN = "written"
    VERIFIED = "verified"
    DELETED = "deleted"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class Job:
    """A job, as ``vault.db`` records it.

    Attributes:
        id: Its row id.
        kind: What it does, such as :data:`ARCHIVE`.
        account: The account id.
        params: What it was asked to do, such as ``{"folder": "INBOX"}``.
        state: Where it is.
        created_at: When it was made, in Unix seconds.
    """

    id: int
    kind: str
    account: str
    params: dict[str, object]
    state: JobState
    created_at: int


@dataclass(frozen=True, slots=True)
class Item:
    """One message a job works on, with all it needs to do so.

    Attributes:
        id: Its row id.
        folder: The server folder, as sync lists it. Untrusted text (D20).
        delimiter: The server's hierarchy delimiter, or None.
        uidvalidity: The folder's UIDVALIDITY when the message was synced.
        uid: The message's UID then.
        gm_msgid: Its X-GM-MSGID on Gmail, else None.
        size: Its RFC822.SIZE, as sync cached it.
        internal_date: Its INTERNALDATE, in Unix seconds, or None when sync couldn't read it.
        labels: Its Gmail labels as a JSON array, as sync cached them, or None off Gmail.
    """

    id: int
    folder: str
    delimiter: str | None
    uidvalidity: int
    uid: int
    gm_msgid: int | None
    size: int
    internal_date: int | None
    labels: str | None


@dataclass(frozen=True, slots=True)
class ArchivePlan:
    """What :func:`start_archive` found to do.

    Attributes:
        job: The job to run, or None when there's nothing to archive.
        resumed: Whether it is an active job resumed, rather than a new one.
        added: How many messages were added to it now.
        pending: How many of its messages are still to archive.
        pending_bytes: Their total RFC822.SIZE.
        matched: How many messages in the header cache the selection matched, whether in the
            vault already or not.
        filled: How many vault rows it filled in from the header cache: what rebuild-index
            couldn't restore from the files, for messages already in the vault.
    """

    job: Job | None
    resumed: bool = False
    added: int = 0
    pending: int = 0
    pending_bytes: int = 0
    matched: int = 0
    filled: int = 0


@dataclass(frozen=True, slots=True)
class ArchiveProgress:
    """Progress through an archive run, reported after each batch.

    Attributes:
        job: The job's id.
        account: The account id.
        folder: The folder the batch came from. Untrusted text (D20).
        done: How many of the run's items have ended, whatever their outcome.
        total: How many the run started with.
    """

    job: int
    account: str
    folder: str
    done: int
    total: int


@dataclass(slots=True)
class FolderCounts:
    """What an archive run did in one folder.

    Attributes:
        archived: Messages saved to the vault, a file an interrupted run wrote included.
        already: Messages found already in the vault.
        skipped: Messages left alone: gone from the server, or renumbered by a UIDVALIDITY change.
        failed: Messages that couldn't be saved.
        bytes: The size of the files saved.
    """

    archived: int = 0
    already: int = 0
    skipped: int = 0
    failed: int = 0
    bytes: int = 0


@dataclass(slots=True)
class ArchiveResult:
    """What an archive run did.

    Attributes:
        job: The job's id.
        account: The account id.
        total: How many items were pending when the run began.
        folders: What it did in each folder, by name. Names are untrusted text (D20).
        problems: Each item that failed or was skipped for a reason other than leaving the
            server: its folder, UID and why. Untrusted text, since it can quote the server.
        size_mismatches: Messages whose RFC822.SIZE disagreed with their bytes, so they were
            fetched twice.
        temporary_removed: Files that interrupted writes had left in ``tmp/``, removed.
        temporary_kept: Files that interrupted writes had left in ``tmp/``, left in place since
            the folder's ``cur/`` holds a file of the same name: their paths under the vault's
            directory. Untrusted text.
        state: Where the job is now.
        error: Why the run stopped early, such as a lost connection, or None. Untrusted text.
    """

    job: int
    account: str
    total: int = 0
    folders: dict[str, FolderCounts] = field(default_factory=dict)
    problems: list[tuple[str, int, str]] = field(default_factory=list)
    size_mismatches: int = 0
    temporary_removed: int = 0
    temporary_kept: list[str] = field(default_factory=list)
    state: JobState = JobState.ACTIVE
    error: str | None = None

    @property
    def archived(self) -> int:
        """Messages saved to the vault, in every folder."""
        return sum(counts.archived for counts in self.folders.values())

    @property
    def already(self) -> int:
        """Messages found already in the vault."""
        return sum(counts.already for counts in self.folders.values())

    @property
    def skipped(self) -> int:
        """Messages left alone."""
        return sum(counts.skipped for counts in self.folders.values())

    @property
    def failed(self) -> int:
        """Messages that couldn't be saved."""
        return sum(counts.failed for counts in self.folders.values())

    @property
    def bytes(self) -> int:
        """The size of the files saved."""
        return sum(counts.bytes for counts in self.folders.values())


def _now() -> datetime:
    """Tell the time.

    Returns:
        The current time, in UTC.
    """
    return datetime.now(UTC)


def _canonical(params: dict[str, object]) -> str:
    """Write a job's parameters as the one JSON text that two equal selections share.

    Args:
        params: The parameters.

    Returns:
        Compact JSON with sorted keys.
    """
    return json.dumps(params, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _segments_key(folder: str, delimiter: str | None) -> str | None:
    """Key a server folder by its name's levels, as ``vault.db`` stores them.

    Args:
        folder: The folder's name.
        delimiter: The server's hierarchy delimiter.

    Returns:
        The levels as JSON, or None for a name with an empty level, which can't be archived.
    """
    try:
        segments = folder_segments(folder, delimiter)
    except ValueError:
        return None
    return json.dumps(list(segments), ensure_ascii=False, separators=(",", ":"))


def _seconds(moment: datetime | None) -> int | None:
    """Turn a time into Unix seconds.

    Args:
        moment: A time with a time zone, or None.

    Returns:
        Its Unix seconds, or None.

    Raises:
        ValueError: If it has no time zone.
    """
    if moment is None:
        return None
    if moment.utcoffset() is None:
        raise ValueError(f"a date range needs a time zone: {moment!r}")
    return int(moment.timestamp())


@dataclass(frozen=True, slots=True)
class _Candidate:
    """A cached message that could be archived."""

    folder: str
    delimiter: str | None
    uidvalidity: int
    uid: int
    gm_msgid: int | None
    size: int
    internal_date: int | None
    labels: str | None


class _Archived:
    """What the vault holds of an account, to tell which messages are in it already.

    A message is in the vault when a file there came from it (the same folder, UIDVALIDITY and
    UID), when a past job found its bytes there already, or, on Gmail, when a file has its
    X-GM-MSGID. A row whose file rebuild-index found missing doesn't count, and nothing here
    compares Message-IDs: two different messages can share one.
    """

    def __init__(self, vault_db: sqlite3.Connection, account: str) -> None:
        """Read what the vault holds of the account.

        Args:
            vault_db: ``vault.db``.
            account: The account id.
        """
        self._db = vault_db
        self._account = account
        self._folders: dict[tuple[str, str | None], int | None] = {}
        self._by_uid = {
            (folder_id, uidvalidity, uid): row_id
            for row_id, folder_id, uidvalidity, uid in vault_db.execute(
                "SELECT id, folder_id, uidvalidity, uid FROM messages "
                "WHERE account = ? AND uid IS NOT NULL AND missing_since IS NULL",
                (account,),
            )
        }
        self.by_gm_msgid: dict[int, int] = dict(
            vault_db.execute(
                "SELECT gm_msgid, id FROM messages "
                "WHERE account = ? AND gm_msgid IS NOT NULL AND missing_since IS NULL",
                (account,),
            ).fetchall()
        )
        self._by_job = {
            (_segments_key(name, delimiter), uidvalidity, uid): message
            for name, delimiter, uidvalidity, uid, message in vault_db.execute(
                "SELECT i.folder, i.delimiter, i.uidvalidity, i.uid, i.message FROM job_items i "
                "JOIN jobs j ON j.id = i.job_id JOIN messages m ON m.id = i.message "
                "WHERE j.account = ? AND i.state = ? AND m.missing_since IS NULL",
                (account, ItemState.DONE),
            )
        }

    def folder(self, name: str, delimiter: str | None) -> int | None:
        """Find a server folder's row in ``vault.db``.

        Args:
            name: The folder's name.
            delimiter: Its hierarchy delimiter.

        Returns:
            The row's id, or None if the vault has no directory for it yet.
        """
        key = (name, delimiter)
        if key not in self._folders:
            self._folders[key] = find_vault_folder(self._db, self._account, name, delimiter)
        return self._folders[key]

    def row(
        self,
        name: str,
        delimiter: str | None,
        uidvalidity: int,
        uid: int,
        gm_msgid: int | None,
    ) -> int | None:
        """Find the vault row of a server message, if the vault holds it.

        Args:
            name: Its folder's name.
            delimiter: That folder's hierarchy delimiter.
            uidvalidity: The folder's UIDVALIDITY.
            uid: The message's UID.
            gm_msgid: Its X-GM-MSGID on Gmail, else None.

        Returns:
            The row's id, or None.
        """
        folder_id = self.folder(name, delimiter)
        row = None if folder_id is None else self._by_uid.get((folder_id, uidvalidity, uid))
        if row is None and gm_msgid is not None:
            row = self.by_gm_msgid.get(gm_msgid)
        if row is None:
            row = self._by_job.get((_segments_key(name, delimiter), uidvalidity, uid))
        return row


@dataclass(slots=True)
class _Selection:
    """What a selection matched in the header cache.

    Attributes:
        matched: How many messages it matched, in the vault or not.
        candidates: The ones not in the vault, to archive.
        fill: Vault rows that lack what rebuild-index couldn't restore, each with the cached
            message it is the copy of.
    """

    matched: int = 0
    candidates: list[_Candidate] = field(default_factory=list)
    fill: list[tuple[int, _Candidate]] = field(default_factory=list)


def start_archive(
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    account: str,
    *,
    folder: str | None = None,
    after: datetime | None = None,
    before: datetime | None = None,
    ids: Collection[int] | None = None,
    clock: Callable[[], datetime] = _now,
) -> ArchivePlan:
    """Pick the messages to archive, and journal them in an archive job before any is fetched.

    The messages come from the header cache: on the server at the last sync, in a folder sync
    sweeps, matching what is asked, and not yet in the vault. On Gmail that means All Mail
    only, once per X-GM-MSGID. If an active archive job of the account has the same selection,
    it is resumed, and messages that match since it began join it; otherwise a new job starts.

    Before that, the account's active archive jobs are rolled forward, so a job whose messages
    all reached the vault since, through other jobs, is done. And a vault row for a message
    the selection matched is filled in from the cache where it lacks what rebuild-index
    couldn't restore: X-GM-MSGID, RFC822.SIZE, INTERNALDATE, labels and so the identity.

    Args:
        vault_db: ``vault.db``.
        cache: The header cache.
        account: The account id.
        folder: Only this folder, as sync lists it; ``INBOX`` in any case. On Gmail, only All
            Mail can be named, by its own name.
        after: Only messages whose INTERNALDATE is at or after this (D18).
        before: Only messages whose INTERNALDATE is before this.
        ids: Only these rows of the header cache's ``server_messages``, as the TUI selects them.
        clock: Tells the time, for the journal.

    Returns:
        The job and what is left in it, or no job when there's nothing to archive.

    Raises:
        ValueError: If ``after`` or ``before`` has no time zone.
    """
    if folder is not None and folder.upper() == "INBOX":
        folder = "INBOX"
    params: dict[str, object] = {
        "folder": folder,
        "after": _seconds(after),
        "before": _seconds(before),
    }
    if ids is not None:
        params["ids"] = sorted(set(ids))
    now = int(clock().timestamp())
    with transaction(vault_db):
        archived = _Archived(vault_db, account)
        _roll_forward(vault_db, account, archived, now)
        selection = _select(vault_db, cache, account, params, archived)
        filled = sum(
            _fill_in(
                vault_db,
                row_id,
                gm_msgid=candidate.gm_msgid,
                rfc822_size=candidate.size,
                internal_date=candidate.internal_date,
                labels=candidate.labels,
            )
            for row_id, candidate in selection.fill
        )
        row = vault_db.execute(
            "SELECT id FROM jobs WHERE kind = ? AND account = ? AND params = ? AND state = ? "
            "ORDER BY id DESC LIMIT 1",
            (ARCHIVE, account, _canonical(params), JobState.ACTIVE),
        ).fetchone()
        resumed = row is not None
        if row is None:
            if not selection.candidates:
                return ArchivePlan(job=None, matched=selection.matched, filled=filled)
            job_id = vault_db.execute(
                "INSERT INTO jobs (kind, account, params, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (ARCHIVE, account, _canonical(params), now, now),
            ).lastrowid
        else:
            job_id = row[0]
        journaled = {
            (name, uidvalidity, uid)
            for name, uidvalidity, uid in vault_db.execute(
                "SELECT folder, uidvalidity, uid FROM job_items WHERE job_id = ?", (job_id,)
            )
        }
        new = [c for c in selection.candidates if (c.folder, c.uidvalidity, c.uid) not in journaled]
        vault_db.executemany(
            "INSERT INTO job_items (job_id, folder, delimiter, uidvalidity, uid, gm_msgid, size, "
            "internal_date, labels) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    job_id,
                    c.folder,
                    c.delimiter,
                    c.uidvalidity,
                    c.uid,
                    c.gm_msgid,
                    c.size,
                    c.internal_date,
                    c.labels,
                )
                for c in new
            ],
        )
        vault_db.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (now, job_id))
        pending, pending_bytes = vault_db.execute(
            "SELECT count(*), coalesce(sum(size), 0) FROM job_items WHERE job_id = ? AND state = ?",
            (job_id, ItemState.PENDING),
        ).fetchone()
        if not pending:
            # Every item has ended, as when a run stopped after its last batch: it is done.
            vault_db.execute(
                "UPDATE jobs SET state = ?, updated_at = ?, finished_at = ? WHERE id = ?",
                (JobState.DONE, now, now, job_id),
            )
            return ArchivePlan(job=None, matched=selection.matched, filled=filled)
    return ArchivePlan(
        job=load_job(vault_db, job_id),
        resumed=resumed,
        added=len(new),
        pending=pending,
        pending_bytes=pending_bytes,
        matched=selection.matched,
        filled=filled,
    )


def _select(
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    account: str,
    params: dict[str, object],
    archived: _Archived,
) -> _Selection:
    """Find the cached messages that match a selection, and which of them aren't in the vault.

    Args:
        vault_db: ``vault.db``.
        cache: The header cache.
        account: The account id.
        params: The selection.
        archived: What the vault holds of the account.

    Returns:
        What it matched: the messages to archive, by folder and UID, and the vault rows to
        fill in.
    """
    ids = params.get("ids")
    rows = cache.execute(
        """
        SELECT f.name, f.delimiter, m.uidvalidity, m.uid, m.gm_msgid, m.size, m.internal_date,
            m.labels
        FROM server_messages m JOIN folders f ON f.id = m.folder_id
        WHERE m.account = :account AND m.present = 1 AND m.superseded = 0
            AND f.listed = 1 AND f.swept = 1 AND f.selectable = 1
            AND (m.gm_msgid IS NULL OR f.special_use = :all)
            AND (:folder IS NULL OR f.name = :folder)
            AND (:after IS NULL OR m.internal_date >= :after)
            AND (:before IS NULL OR m.internal_date < :before)
            AND (:ids IS NULL OR m.id IN (SELECT value FROM json_each(:ids)))
        ORDER BY f.name, m.uid
        """,
        {
            "account": account,
            "all": "\\All",
            "folder": params["folder"],
            "after": params["after"],
            "before": params["before"],
            "ids": None if ids is None else json.dumps(ids),
        },
    ).fetchall()
    unfinished = {
        row_id
        for (row_id,) in vault_db.execute(
            "SELECT id FROM messages WHERE account = ? AND missing_since IS NULL "
            "AND (rfc822_size IS NULL OR internal_date IS NULL OR identity IS NULL)",
            (account,),
        )
    }
    selection = _Selection(matched=len(rows))
    gmail_ids: set[int] = set()
    for values in rows:
        candidate = _Candidate(*values)
        row = archived.row(
            candidate.folder,
            candidate.delimiter,
            candidate.uidvalidity,
            candidate.uid,
            candidate.gm_msgid,
        )
        if row is not None:
            if row in unfinished:
                selection.fill.append((row, candidate))
            continue
        if candidate.gm_msgid is not None:
            if candidate.gm_msgid in gmail_ids:
                continue  # Once per X-GM-MSGID, even within the selection.
            gmail_ids.add(candidate.gm_msgid)
        selection.candidates.append(candidate)
    return selection


def _roll_forward(
    vault_db: sqlite3.Connection, account: str, archived: _Archived, now: int
) -> None:
    """Carry an account's active archive jobs forward to where the vault is now.

    An item still pending whose message reached the vault since, through another job, is done,
    and a job left with nothing pending is done. Nothing is fetched, and an item whose message
    isn't in the vault stays pending, even if it left the server: its run may find a file that
    a crash left, and record it.

    Args:
        vault_db: ``vault.db``, in a transaction.
        account: The account id.
        archived: What the vault holds of the account.
        now: The time, in Unix seconds.
    """
    rows = vault_db.execute(
        "SELECT i.id, i.folder, i.delimiter, i.uidvalidity, i.uid, i.gm_msgid, i.size, "
        "i.internal_date, i.labels FROM job_items i JOIN jobs j ON j.id = i.job_id "
        "WHERE j.kind = ? AND j.account = ? AND j.state = ? AND i.state = ?",
        (ARCHIVE, account, JobState.ACTIVE, ItemState.PENDING),
    ).fetchall()
    ended = []
    for values in rows:
        item = Item(*values)
        row = archived.row(item.folder, item.delimiter, item.uidvalidity, item.uid, item.gm_msgid)
        if row is not None:
            _fill_in(
                vault_db,
                row,
                gm_msgid=item.gm_msgid,
                rfc822_size=item.size,
                internal_date=item.internal_date,
                labels=item.labels,
            )
            ended.append((ItemState.DONE, row, item.id))
    vault_db.executemany("UPDATE job_items SET state = ?, message = ? WHERE id = ?", ended)
    finished = vault_db.execute(
        "UPDATE jobs SET state = ?, updated_at = ?, finished_at = ? "
        "WHERE kind = ? AND account = ? AND state = ? "
        "AND NOT EXISTS (SELECT 1 FROM job_items WHERE job_id = jobs.id AND state = ?)",
        (JobState.DONE, now, now, ARCHIVE, account, JobState.ACTIVE, ItemState.PENDING),
    ).rowcount
    if ended or finished:
        logger.info(
            "rolled %s's archive jobs forward: %d messages found in the vault, %d jobs done",
            account,
            len(ended),
            finished,
        )


def _fill_in(
    vault_db: sqlite3.Connection,
    message: int,
    *,
    gm_msgid: int | None,
    rfc822_size: int | None,
    internal_date: int | None,
    labels: str | None,
) -> bool:
    """Fill in what a vault row lacks, from what the server reports for its message.

    A row that rebuild-index restored doesn't know the X-GM-MSGID, RFC822.SIZE, INTERNALDATE
    or labels, nor so the identity. Nothing the row has changes.

    Args:
        vault_db: ``vault.db``, in a transaction.
        message: The vault row.
        gm_msgid: The message's X-GM-MSGID on Gmail, else None.
        rfc822_size: Its RFC822.SIZE.
        internal_date: Its INTERNALDATE, if known.
        labels: Its Gmail labels as a JSON array, or None.

    Returns:
        True if the row changed.
    """
    row = vault_db.execute(
        "SELECT gm_msgid, message_id, rfc822_size, identity, internal_date, labels "
        "FROM messages WHERE id = ?",
        (message,),
    ).fetchone()
    if row is None:
        return False
    old_gm, message_id, old_size, old_identity, old_date, old_labels = row
    size = old_size if old_size is not None else rfc822_size
    date = old_date if old_date is not None else internal_date
    kept = old_labels if old_labels is not None else labels
    for gm in (old_gm if old_gm is not None else gm_msgid, old_gm):
        identity = old_identity or vault_identity(gm, message_id, size)
        values = (gm, size, identity, date, kept)
        if values == (old_gm, old_size, old_identity, old_date, old_labels):
            return False
        try:
            vault_db.execute(
                "UPDATE messages SET gm_msgid = ?, rfc822_size = ?, identity = ?, "
                "internal_date = ?, labels = ? WHERE id = ?",
                (*values, message),
            )
        except sqlite3.IntegrityError:
            continue  # Its X-GM-MSGID is another row's; that row stands, and this one keeps none.
        return True
    return False


def load_job(vault_db: sqlite3.Connection, job_id: int) -> Job:
    """Read a job from the journal.

    Args:
        vault_db: ``vault.db``.
        job_id: The job's id.

    Returns:
        The job.

    Raises:
        KeyError: If there's no such job.
    """
    row = vault_db.execute(
        "SELECT id, kind, account, params, state, created_at FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()
    if row is None:
        raise KeyError(f"there's no job {job_id}")
    return Job(row[0], row[1], row[2], json.loads(row[3]), JobState(row[4]), row[5])


def pending_items(vault_db: sqlite3.Connection, job: Job) -> list[Item]:
    """List a job's items that haven't started, by folder and UID.

    Args:
        vault_db: ``vault.db``.
        job: The job.

    Returns:
        The items.
    """
    return [
        Item(*row)
        for row in vault_db.execute(
            "SELECT id, folder, delimiter, uidvalidity, uid, gm_msgid, size, internal_date, "
            "labels FROM job_items WHERE job_id = ? AND state = ? ORDER BY folder, uid",
            (job.id, ItemState.PENDING),
        )
    ]


def run_archive(
    session: ImapSession,
    vault: Vault,
    vault_db: sqlite3.Connection,
    job: Job,
    *,
    progress: Callable[[ArchiveProgress], object] | None = None,
    cancel: threading.Event | None = None,
    batch_size: int = BATCH_SIZE,
    batch_bytes: int = BATCH_BYTES,
    clock: Callable[[], datetime] = _now,
) -> ArchiveResult:
    """Archive a job's pending messages, and record each in ``vault.db`` once verified.

    The job is read again from ``vault.db``, so a job object that has gone stale, such as one
    cancelled since, can't run. The caller holds :func:`~mail_archive.core.vault.vault_lock`,
    and owns the session and the connection. Server errors don't raise: a folder the server
    won't open, or a message it won't send, fails those items, and a lost connection stops the
    run, with the job left active, in :attr:`ArchiveResult.error`. Ctrl-C leaves it active too,
    and everything consistent: what was recorded stays, and a file written but not yet
    recorded is found and recorded by the next run.

    Args:
        session: A logged-in, read-only session on the account's server.
        vault: The vault.
        vault_db: ``vault.db``.
        job: An active archive job, from :func:`start_archive`.
        progress: Called with an :class:`ArchiveProgress` after each batch, outside any
            transaction.
        cancel: Set it to stop between batches. The job is then cancelled, and what it had
            archived stays archived.
        batch_size: The most messages one fetch asks for.
        batch_bytes: The most bytes one fetch asks for, by RFC822.SIZE.
        clock: Tells the time, for ``archived_at``.

    Returns:
        What the run did.

    Raises:
        ValueError: If ``vault.db`` doesn't record the job as an active archive job, or a
            batch limit is below 1.
        VaultGone: If the vault's directory is gone.
        OSError: If the vault can't be written at all, as when its disk is full or read-only.
        sqlite3.Error: If ``vault.db`` can't be written.
    """
    try:
        current = load_job(vault_db, job.id)
    except KeyError:
        raise ValueError(f"vault.db records no job {job.id}") from None
    if current.kind != ARCHIVE or current.state is not JobState.ACTIVE:
        raise ValueError(f"job {job.id} isn't an active archive job")
    if batch_size < 1 or batch_bytes < 1:
        raise ValueError("a batch holds at least one message and one byte")
    run = _ArchiveRun(session, vault, vault_db, current, progress, cancel, clock)
    return run.go(batch_size, batch_bytes)


@dataclass(frozen=True, slots=True)
class _Outcome:
    """How one item ended, before it is recorded.

    Attributes:
        state: DONE, FAILED or SKIPPED.
        reason: Why it failed or was skipped.
        message: The vault row it was found in, for one already archived.
        written: Its file, for one archived now, or found in ``cur/`` without a row.
        message_id: That file's Message-ID, normalized.
        rfc822_size: The RFC822.SIZE the server reports for it.
    """

    state: ItemState
    reason: str | None = None
    message: int | None = None
    written: Written | None = None
    message_id: str | None = None
    rfc822_size: int | None = None


@dataclass(slots=True)
class _Place:
    """A folder as a run works on it.

    Attributes:
        folder: Its name on the server. Untrusted text (D20).
        vault_folder: Its place in the vault.
        writer: Its writer.
        counts: What the run did in it.
        initial: The message files in its ``cur/`` when the run reached it, by base.
        unrecorded: Those that ``vault.db`` doesn't record, by sha256, with the UIDVALIDITY
            in each one's name; worked out the first time it's needed.
        claimed: The files a message has taken, so that no other takes them too.
    """

    folder: str
    vault_folder: VaultFolder
    writer: FolderWriter
    counts: FolderCounts
    initial: dict[str, str]
    unrecorded: dict[str, list[tuple[Written, int | None]]] | None = None
    claimed: set[str] = field(default_factory=set)


#: Why an item that left the server is skipped.
_GONE = "it is no longer on the server"

#: Why an item that the server left out of a fetch's reply failed.
_LEFT_OUT = (
    "the server left it out of its reply, though the folder still holds it; a later archive "
    "job tries it again"
)

#: Why an item failed that the server left out, when it couldn't say whether it still has it.
_UNKNOWN = (
    "the server left it out of its reply, and couldn't say whether the folder still holds "
    "it; a later archive job tries it again"
)

#: Why the items of a folder that sync saw under another UIDVALIDITY are skipped.
_RENUMBERED = (
    "the folder's UIDVALIDITY changed since the last sync, so its UIDs may now name other "
    "messages; sync, then archive again"
)


def _why(error: OSError) -> str:
    """Say what went wrong in a file operation, without the paths it names.

    Args:
        error: The error.

    Returns:
        Its description, such as ``File name too long``.
    """
    return error.strerror or str(error)


class _ArchiveRun:
    """One run of an archive job: its folders, one after another, batch by batch."""

    def __init__(
        self,
        session: ImapSession,
        vault: Vault,
        vault_db: sqlite3.Connection,
        job: Job,
        progress: Callable[[ArchiveProgress], object] | None,
        cancel: threading.Event | None,
        clock: Callable[[], datetime],
    ) -> None:
        """Set up the run.

        Args:
            session: The session.
            vault: The vault.
            vault_db: ``vault.db``.
            job: The job.
            progress: The progress callback, if any.
            cancel: The cancel event, if any.
            clock: The clock.
        """
        self.session = session
        self.vault = vault
        self.db = vault_db
        self.job = job
        self.progress = progress
        self.cancel = cancel
        self.clock = clock
        self.result = ArchiveResult(job.id, job.account)
        self.done = 0
        # Whether a refused fetch is split in halves, to find the messages refused. It stops for
        # the rest of a folder once every message of a batch was refused, one by one.
        self._splitting = True
        self._sent_any = False

    def go(self, batch_size: int, batch_bytes: int) -> ArchiveResult:
        """Run the job until its items have ended, it is cancelled, or the connection is lost.

        Args:
            batch_size: The most messages per fetch.
            batch_bytes: The most bytes per fetch.

        Returns:
            What the run did.
        """
        items = pending_items(self.db, self.job)
        self.result.total = len(items)
        groups = itertools.groupby(items, key=lambda item: (item.folder, item.delimiter))
        try:
            for (folder, delimiter), group in groups:
                if self._cancelled():
                    break
                self._folder(folder, delimiter, list(group), batch_size, batch_bytes)
        except ImapConnectionError as error:
            # Nothing more can be read. The job stays active, and the next run carries on.
            self.result.error = str(error)
            logger.warning(
                "archive job %d of %s stopped: %s",
                self.job.id,
                self.job.account,
                safe_line(str(error)),
            )
            return self.result
        self._finish()
        return self.result

    def _cancelled(self) -> bool:
        """Say whether the run was asked to stop.

        Returns:
            True once the cancel event is set.
        """
        return self.cancel is not None and self.cancel.is_set()

    def _finish(self) -> None:
        """End the job: done once no item is pending, cancelled if asked, else left active.

        A job whose last batch ended every item is done, even if a cancel came during it.
        """
        now = int(self.clock().timestamp())
        (pending,) = self.db.execute(
            "SELECT count(*) FROM job_items WHERE job_id = ? AND state = ?",
            (self.job.id, ItemState.PENDING),
        ).fetchone()
        if not pending:
            state = JobState.DONE
        elif self._cancelled():
            state = JobState.CANCELLED
        else:
            state = JobState.ACTIVE
        if state is not JobState.ACTIVE:
            with transaction(self.db):
                self.db.execute(
                    "UPDATE jobs SET state = ?, updated_at = ?, finished_at = ? WHERE id = ?",
                    (state, now, now, self.job.id),
                )
        self.result.state = state

    def _stop_if_vault_wide(self, error: OSError) -> None:
        """Stop the run if a file error means the vault can't be written at all.

        Call it in the handler of the error.

        Args:
            error: The error.

        Raises:
            VaultGone: If the vault's directory is gone.
            OSError: ``error`` again, if it is a full, read-only or failing disk.
        """
        if not self.vault.root.is_dir():
            raise VaultGone(
                f"the vault's directory, {self.vault.root}, is gone; is its drive connected?"
            ) from error
        if error.errno in _VAULT_WIDE:
            raise error

    def _folder(
        self,
        folder: str,
        delimiter: str | None,
        items: list[Item],
        batch_size: int,
        batch_bytes: int,
    ) -> None:
        """Archive one folder's pending items.

        Args:
            folder: The folder.
            delimiter: Its hierarchy delimiter.
            items: Its pending items, by UID.
            batch_size: The most messages per fetch.
            batch_bytes: The most bytes per fetch.

        Raises:
            ImapConnectionError: If the connection is lost.
            VaultGone: If the vault's directory is gone.
            OSError: If the vault can't be written at all.
        """
        counts = self.result.folders.setdefault(folder, FolderCounts())
        try:
            place = vault_folder(self.db, self.vault, self.job.account, folder, delimiter)
            writer = FolderWriter(self.vault, place)
        except VaultGone:
            raise
        except (ValueError, VaultError) as error:
            self._end_all(folder, items, ItemState.FAILED, str(error), counts)
            return
        except OSError as error:
            self._stop_if_vault_wide(error)
            reason = f"its directory in the vault can't be made: {_why(error)}"
            self._end_all(folder, items, ItemState.FAILED, reason, counts)
            return
        self.result.temporary_removed += writer.removed
        self.result.temporary_kept += [
            path.relative_to(self.vault.root).as_posix() for path in writer.kept
        ]
        here = _Place(folder, place, writer, counts, writer.files())
        try:
            select = self.session.examine(folder)
        except ImapCommandError as error:
            self._end_all(
                folder, items, ItemState.FAILED, f"the server won't open it: {error}", counts
            )
            return
        renumbered = [item for item in items if item.uidvalidity != select.uidvalidity]
        if renumbered:
            self._renumbered(here, renumbered)
        live = [item for item in items if item.uidvalidity == select.uidvalidity]
        self._splitting = True
        for batch in _batches(live, batch_size, batch_bytes):
            if self._cancelled():
                return
            outcomes = self._batch(here, batch)
            self._record(here, batch, outcomes)
            self._report(folder)
        logger.info(
            "archived %s of %s: %d new, %d already in the vault, %d skipped, %d failed",
            safe_line(folder),
            self.job.account,
            counts.archived,
            counts.already,
            counts.skipped,
            counts.failed,
        )

    def _renumbered(self, here: _Place, items: list[Item]) -> None:
        """End the items of a folder renumbered since the sync, recording any a crash wrote.

        Their UIDs may now name other messages, so nothing is fetched under them. A message
        already in the vault is done; one whose file an interrupted run left in ``cur/`` is
        recorded from that file; the rest are skipped.

        Args:
            here: The folder.
            items: Its items under the old UIDVALIDITY.
        """
        outcomes = {
            item.id: _Outcome(ItemState.DONE, message=row)
            for item, row in self._known(here.vault_folder, items)
        }
        for item in items:
            if item.id not in outcomes:
                found = self._from_file(here, item)
                outcomes[item.id] = found or _Outcome(ItemState.SKIPPED, _RENUMBERED)
        here.writer.sync()
        skipped = sum(outcome.state is ItemState.SKIPPED for outcome in outcomes.values())
        if skipped:
            logger.warning("%d messages of %s: %s", skipped, safe_line(here.folder), _RENUMBERED)
        self._record(here, items, outcomes)
        self._report(here.folder)

    def _batch(self, here: _Place, batch: Sequence[Item]) -> dict[int, _Outcome]:
        """Fetch, write and verify one batch, without recording anything yet.

        Args:
            here: The folder.
            batch: The items.

        Returns:
            Each item's outcome, by item id.

        Raises:
            ImapConnectionError: If the connection is lost.
            VaultGone: If the vault's directory is gone.
            OSError: If the vault can't be written at all, or ``cur/`` flushed.
        """
        outcomes = {
            item.id: _Outcome(ItemState.DONE, message=row)
            for item, row in self._known(here.vault_folder, batch)
        }
        wanted = [item for item in batch if item.id not in outcomes]
        if not wanted:
            return outcomes
        fetched = self._fetch(here.folder, [item.uid for item in wanted])
        absent = [item.uid for item in wanted if item.uid not in fetched]
        still_there = self._still_there(here.folder, absent) if absent else {}
        for item in wanted:
            raw = fetched.get(item.uid)
            if raw is None and item.uid in still_there:
                outcomes[item.id] = _Outcome(ItemState.FAILED, still_there[item.uid])
            elif raw is None:
                found = self._from_file(here, item)
                outcomes[item.id] = found or _Outcome(ItemState.SKIPPED, _GONE)
            elif isinstance(raw, str):
                outcomes[item.id] = _Outcome(ItemState.FAILED, raw)
            else:
                outcomes[item.id] = self._write(here, item, raw)
        here.writer.sync()
        for item in wanted:
            file = outcomes[item.id].written
            if file is None:
                continue
            try:
                here.writer.verify(file)
            except VerificationError as error:
                logger.error("UID %d of %s: %s", item.uid, safe_line(here.folder), error)
                outcomes[item.id] = _Outcome(ItemState.FAILED, str(error))
            except OSError as error:
                self._stop_if_vault_wide(error)
                outcomes[item.id] = _Outcome(
                    ItemState.FAILED, f"its file can't be read back: {_why(error)}"
                )
        return outcomes

    def _write(self, here: _Place, item: Item, raw: RawMessage) -> _Outcome:
        """Put a fetched message in the vault, unless a file there holds it already.

        Args:
            here: The folder.
            item: Its item.
            raw: What the server sent.

        Returns:
            Its outcome: done, with its file or the row of the copy the vault has; or failed.

        Raises:
            VaultGone: If the vault's directory is gone.
            OSError: If the vault can't be written at all.
        """
        digest = hashlib.sha256(raw.data).hexdigest()
        copy = self._same_bytes(here.vault_folder, digest, item.uidvalidity)
        if copy is not None:
            return _Outcome(ItemState.DONE, message=copy)
        conflict = self._conflict(here.vault_folder, item, digest)
        if conflict is not None:
            logger.warning("UID %d of %s: %s", item.uid, safe_line(here.folder), conflict)
            return _Outcome(ItemState.FAILED, conflict)
        message_id = message_id_of(raw.data)
        found = self._unrecorded_copy(here, digest, item.uidvalidity)
        if found is not None:
            logger.info(
                "UID %d of %s: recorded %s, which an interrupted run had written",
                item.uid,
                safe_line(here.folder),
                found.name,
            )
            return _Outcome(
                ItemState.DONE, written=found, message_id=message_id, rfc822_size=raw.size
            )
        name = message_file_name(item.uidvalidity, item.uid, raw.flags)
        try:
            file = here.writer.write(name, raw.data, digest)
        except WriteConflict as error:
            logger.warning(
                "couldn't archive UID %d of %s: %s", item.uid, safe_line(here.folder), error
            )
            return _Outcome(ItemState.FAILED, str(error))
        except OSError as error:
            self._stop_if_vault_wide(error)
            reason = f"its file can't be written: {_why(error)}"
            logger.warning(
                "couldn't archive UID %d of %s: %s", item.uid, safe_line(here.folder), reason
            )
            return _Outcome(ItemState.FAILED, reason)
        here.claimed.add(file.name)
        return _Outcome(ItemState.DONE, written=file, message_id=message_id, rfc822_size=raw.size)

    def _from_file(self, here: _Place, item: Item) -> _Outcome | None:
        """Record a message that can't be fetched from the file an interrupted run wrote for it.

        A crash between a batch's files reaching ``cur/`` and their rows being written leaves
        files that only their names tie to their messages. When such a message has left the
        server, or been renumbered, its file is the copy; it is read again for its sha256.

        Args:
            here: The folder.
            item: The item, gone from the server or renumbered.

        Returns:
            Its outcome, done with the file; or None if there's no such file to record.

        Raises:
            VaultGone: If the vault's directory is gone.
            OSError: If the vault can't be read at all.
        """
        name = here.writer.existing(f"{item.uidvalidity}-{item.uid}")
        if name is None or name in here.claimed:
            return None
        try:
            data = here.writer.read(name)
        except OSError as error:
            self._stop_if_vault_wide(error)
            logger.warning("UID %d of %s: %s", item.uid, safe_line(here.folder), _why(error))
            return None
        written = here.writer.accept(name, data)
        conflict = self._conflict(here.vault_folder, item, written.sha256)
        if conflict is not None:
            logger.warning("UID %d of %s: %s", item.uid, safe_line(here.folder), conflict)
            return None
        here.claimed.add(name)
        logger.info(
            "UID %d of %s: recorded %s, which an interrupted run had written, from the file",
            item.uid,
            safe_line(here.folder),
            name,
        )
        return _Outcome(
            ItemState.DONE, written=written, message_id=message_id_of(data), rfc822_size=item.size
        )

    def _unrecorded_copy(self, here: _Place, digest: str, uidvalidity: int) -> Written | None:
        """Find a file an interrupted run wrote under another UIDVALIDITY, with these bytes.

        A crash before a batch's rows were written, then a UIDVALIDITY change and a sync, leaves
        files whose names no message has now: the same messages come back under new UIDs, and
        only their bytes show that the vault has them.

        Args:
            here: The folder.
            digest: The fetched bytes' sha256.
            uidvalidity: The UIDVALIDITY they were fetched under.

        Returns:
            The file, taken for this message; or None.
        """
        if here.unrecorded is None:
            here.unrecorded = self._unrecorded(here)
        for written, named in here.unrecorded.get(digest, []):
            if written.name not in here.claimed and named != uidvalidity:
                here.claimed.add(written.name)
                return written
        return None

    def _unrecorded(self, here: _Place) -> dict[str, list[tuple[Written, int | None]]]:
        """Hash the message files that were in ``cur/`` when the run began, without a row.

        Args:
            here: The folder.

        Returns:
            Each one, by sha256, with the UIDVALIDITY in its name.

        Raises:
            VaultGone: If the vault's directory is gone.
            OSError: If the vault can't be read at all.
        """
        recorded = set()
        for (file_name,) in self.db.execute(
            "SELECT file_name FROM messages WHERE folder_id = ?", (here.vault_folder.id,)
        ):
            parsed = parse_file_name(file_name)
            if parsed is not None:
                recorded.add(parsed.base)
        found: dict[str, list[tuple[Written, int | None]]] = defaultdict(list)
        for base, name in here.initial.items():
            if base in recorded or name in here.claimed:
                continue
            try:
                data = here.writer.read(name)
            except OSError as error:
                self._stop_if_vault_wide(error)
                continue
            written = here.writer.accept(name, data)
            parsed = parse_file_name(name)
            found[written.sha256].append((written, None if parsed is None else parsed.uidvalidity))
        return found

    def _known(self, place: VaultFolder, batch: Sequence[Item]) -> Iterator[tuple[Item, int]]:
        """Find the items already in the vault, so that their bodies aren't fetched again.

        Args:
            place: The folder's place in the vault.
            batch: The items.

        Yields:
            Each item in the vault, with its vault row: the file that came from the same
            folder, UIDVALIDITY and UID, or on Gmail the one with its X-GM-MSGID. A row whose
            file rebuild-index found missing is no copy.
        """
        by_uid = {
            (uidvalidity, uid): row
            for row, uidvalidity, uid in self.db.execute(
                "SELECT id, uidvalidity, uid FROM messages WHERE folder_id = ? "
                "AND missing_since IS NULL AND uid IN (SELECT value FROM json_each(?))",
                (place.id, json.dumps([item.uid for item in batch])),
            )
        }
        gmail = [item.gm_msgid for item in batch if item.gm_msgid is not None]
        by_gm_msgid = dict(
            self.db.execute(
                "SELECT gm_msgid, id FROM messages WHERE account = ? AND missing_since IS NULL "
                "AND gm_msgid IN (SELECT value FROM json_each(?))",
                (self.job.account, json.dumps(gmail)),
            ).fetchall()
        )
        for item in batch:
            row = by_uid.get((item.uidvalidity, item.uid))
            if row is None and item.gm_msgid is not None:
                row = by_gm_msgid.get(item.gm_msgid)
            if row is not None:
                yield item, row

    def _same_bytes(self, place: VaultFolder, digest: str, uidvalidity: int) -> int | None:
        """Find a file this folder had before a UIDVALIDITY change, holding the same bytes.

        A reset renumbers a folder's messages, so the same message comes back under a new
        UIDVALIDITY. Its bytes are what show it is already in the vault.

        Args:
            place: The folder's place in the vault.
            digest: The fetched bytes' sha256.
            uidvalidity: The UIDVALIDITY they were fetched under.

        Returns:
            That file's vault row, or None.
        """
        row = self.db.execute(
            "SELECT id FROM messages WHERE folder_id = ? AND sha256 = ? AND uidvalidity IS NOT ? "
            "AND missing_since IS NULL ORDER BY id LIMIT 1",
            (place.id, digest, uidvalidity),
        ).fetchone()
        return None if row is None else row[0]

    def _conflict(self, place: VaultFolder, item: Item, digest: str) -> str | None:
        """Say why a message's bytes can't take back the row whose file went missing, if so.

        A row rebuild-index found missing records what the server sent when the message was
        archived. Bytes that differ from those never replace that record.

        Args:
            place: The folder's place in the vault.
            item: The item.
            digest: The sha256 of the bytes in hand.

        Returns:
            The reason, or None if no such row records other bytes for the message.
        """
        row = self.db.execute(
            "SELECT 1 FROM messages WHERE missing_since IS NOT NULL AND sha256 IS NOT ? AND ("
            "(folder_id = ? AND uidvalidity = ? AND uid = ?) OR (account = ? AND gm_msgid = ?)) "
            "LIMIT 1",
            (digest, place.id, item.uidvalidity, item.uid, self.job.account, item.gm_msgid),
        ).fetchone()
        if row is None:
            return None
        return (
            "its file is missing from the vault, and the server now sends other bytes than "
            "vault.db records for it, so its record is kept as it is and nothing is written"
        )

    def _fetch(self, folder: str, uids: list[int]) -> dict[int, RawMessage | str]:
        """Fetch messages, and fetch again any whose RFC822.SIZE disagrees with its bytes.

        A fetch the server refuses is split in halves, and so on down to single messages, so
        that a message the server won't send fails alone. Some servers, Gmail among them,
        report sizes that differ from the bytes, so a mismatch is neither a pass nor a failure:
        it calls for a second fetch (docs/PLAN.md §10). Bytes that come back the same are
        archived as sent, with a warning in the log. Otherwise a second fetch whose bytes match
        its size is archived, and one that matches neither the first nor its size isn't: the
        message fails, and a later archive job tries it again. So does one whose second fetch
        the server refuses.

        Args:
            folder: The folder's name, for the log.
            uids: The UIDs.

        Returns:
            Each UID the server sent, mapped to what to archive, or to why it can't be. A UID
            missing from it wasn't sent.

        Raises:
            ImapConnectionError: If the connection is lost.
        """
        self._sent_any = False
        fetched: dict[int, RawMessage | str] = {}
        for uid, reply in self._fetch_split(uids).items():
            if isinstance(reply, RawMessage):
                fetched[uid] = reply
            else:
                fetched[uid] = f"the server refused the fetch: {reply}"
        if not self._sent_any and len(uids) > 1:
            # Every message was refused, one by one: the trouble is the folder's, not theirs,
            # so the rest of it isn't split again.
            self._splitting = False
        mismatched = sorted(
            uid
            for uid, raw in fetched.items()
            if isinstance(raw, RawMessage) and raw.size != len(raw.data)
        )
        if not mismatched:
            return fetched
        self.result.size_mismatches += len(mismatched)
        again = self._fetch_split(mismatched)
        for uid in mismatched:
            first, second = fetched[uid], again.get(uid)
            if not isinstance(first, RawMessage):
                continue
            if isinstance(second, ImapCommandError):
                logger.warning(
                    "UID %d of %s: the server reports RFC822.SIZE %d but sent %d bytes, and "
                    "refused to send it again to check; it isn't archived now, and a later "
                    "archive job tries it again",
                    uid,
                    safe_line(folder),
                    first.size,
                    len(first.data),
                )
                fetched[uid] = (
                    f"the server reports RFC822.SIZE {first.size} but sent {len(first.data)} "
                    f"bytes, and refused to send it again to check ({second}); a later archive "
                    "job tries it again"
                )
            elif second is None:
                del fetched[uid]  # Gone between the two fetches, or left out: the search tells.
            elif second.data == first.data:
                logger.warning(
                    "UID %d of %s: the server reports RFC822.SIZE %d but sent %d bytes, the "
                    "same bytes both times it was asked; archiving them as sent",
                    uid,
                    safe_line(folder),
                    first.size,
                    len(first.data),
                )
            elif second.size == len(second.data):
                logger.warning(
                    "UID %d of %s: the first fetch's %d bytes didn't match its RFC822.SIZE, "
                    "and the second fetch's did; archiving the second",
                    uid,
                    safe_line(folder),
                    len(first.data),
                )
                fetched[uid] = second
            else:
                logger.warning(
                    "UID %d of %s: the server sent different bytes each time it was asked, and "
                    "neither matched its RFC822.SIZE; it isn't archived now, and a later "
                    "archive job tries it again",
                    uid,
                    safe_line(folder),
                )
                fetched[uid] = (
                    "the server sent different bytes each time it was asked, and neither "
                    f"matched the RFC822.SIZE it reports ({second.size}); a later archive job "
                    "tries it again"
                )
        return fetched

    def _fetch_split(self, uids: list[int]) -> dict[int, RawMessage | ImapCommandError]:
        """Fetch messages; when the server refuses, fetch each half, down to single messages.

        Args:
            uids: The UIDs.

        Returns:
            Each UID the server sent, mapped to its message, or to the refusal of the fetch
            of it alone.

        Raises:
            ImapConnectionError: If the connection is lost.
        """
        try:
            replies = self.session.fetch_messages(uids)
        except ImapCommandError as error:
            if len(uids) == 1 or not self._splitting:
                return dict.fromkeys(uids, error)
            middle = len(uids) // 2
            return self._fetch_split(uids[:middle]) | self._fetch_split(uids[middle:])
        self._sent_any = True
        wanted = set(uids)
        return {raw.uid: raw for raw in replies if raw.uid in wanted}

    def _still_there(self, folder: str, uids: list[int]) -> dict[int, str]:
        """Find out which of the messages a fetch left out the folder still holds.

        Args:
            folder: The folder's name, for the log.
            uids: The UIDs left out.

        Returns:
            Each UID not shown to have left the server, mapped to why it failed. Unknown never
            counts as gone.

        Raises:
            ImapConnectionError: If the connection is lost.
        """
        try:
            on_server = set(self.session.search_all_uids())
        except ImapCommandError as error:
            logger.warning(
                "couldn't tell whether %d messages of %s are still there: %s",
                len(uids),
                safe_line(folder),
                safe_line(str(error)),
            )
            return dict.fromkeys(uids, _UNKNOWN)
        return {uid: _LEFT_OUT for uid in uids if uid in on_server}

    def _record(
        self,
        here: _Place,
        batch: Sequence[Item],
        outcomes: dict[int, _Outcome],
    ) -> None:
        """Record a batch in one transaction: the new vault rows, and every item's end.

        Args:
            here: The folder.
            batch: The items.
            outcomes: How each ended.
        """
        now = int(self.clock().timestamp())
        tally: list[tuple[Item, _Outcome]] = []
        with transaction(self.db):
            for item in batch:
                outcome = outcomes[item.id]
                if outcome.state is ItemState.DONE and outcome.written is not None:
                    outcome = self._store(here.vault_folder, item, outcome, now)
                elif outcome.message is not None:
                    _fill_in(
                        self.db,
                        outcome.message,
                        gm_msgid=item.gm_msgid,
                        rfc822_size=item.size,
                        internal_date=item.internal_date,
                        labels=item.labels,
                    )
                self.db.execute(
                    "UPDATE job_items SET state = ?, message = ?, error = ? WHERE id = ?",
                    (outcome.state, outcome.message, outcome.reason, item.id),
                )
                tally.append((item, outcome))
            self.db.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (now, self.job.id))
        counts = here.counts
        for item, outcome in tally:  # Counted only once committed.
            if outcome.state is ItemState.FAILED:
                counts.failed += 1
            elif outcome.state is ItemState.SKIPPED:
                counts.skipped += 1
            elif outcome.written is not None:
                counts.archived += 1
                counts.bytes += outcome.written.size
            else:
                counts.already += 1
            if outcome.reason is not None and outcome.reason != _GONE:
                self.result.problems.append((here.folder, item.uid, outcome.reason))
        self.done += len(batch)

    def _store(self, place: VaultFolder, item: Item, outcome: _Outcome, now: int) -> _Outcome:
        """Add a verified file's row to ``vault.db``, or give it the row whose file went missing.

        The row's UIDVALIDITY and UID are the file's, from its name: a file an interrupted run
        wrote before a UIDVALIDITY change keeps the numbers it was fetched under. A row that
        rebuild-index found missing, with the same bytes, in this folder or on Gmail with the
        same X-GM-MSGID, takes the file back, keeping all it records.

        Args:
            place: The folder's place in the vault.
            item: Its item.
            outcome: Its file, and what the server reports for it.
            now: The time, in Unix seconds.

        Returns:
            The outcome, with the row; or failed, if ``vault.db`` refuses the row.
        """
        written = outcome.written
        if written is None:
            return outcome
        parsed = parse_file_name(written.name)
        uidvalidity, uid = (
            (item.uidvalidity, item.uid)
            if parsed is None or parsed.uid is None
            else (parsed.uidvalidity, parsed.uid)
        )
        missing = self.db.execute(
            "SELECT id FROM messages WHERE missing_since IS NOT NULL AND sha256 = ? "
            "AND (folder_id = ? OR (account = ? AND gm_msgid = ?)) "
            "ORDER BY (folder_id = ? AND uidvalidity IS ? AND uid IS ?) DESC, id LIMIT 1",
            (written.sha256, place.id, self.job.account, item.gm_msgid, place.id, uidvalidity, uid),
        ).fetchone()
        try:
            if missing is not None:
                message = missing[0]
                self.db.execute(
                    "UPDATE messages SET folder_id = ?, uidvalidity = ?, uid = ?, file_name = ?, "
                    "missing_since = NULL WHERE id = ?",
                    (place.id, uidvalidity, uid, written.name, message),
                )
                _fill_in(
                    self.db,
                    message,
                    gm_msgid=item.gm_msgid,
                    rfc822_size=outcome.rfc822_size,
                    internal_date=item.internal_date,
                    labels=item.labels,
                )
            else:
                message = self.db.execute(
                    "INSERT INTO messages (account, folder_id, uidvalidity, uid, gm_msgid, "
                    "message_id, identity, rfc822_size, size, sha256, file_name, internal_date, "
                    "labels, archived_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        self.job.account,
                        place.id,
                        uidvalidity,
                        uid,
                        item.gm_msgid,
                        outcome.message_id,
                        vault_identity(item.gm_msgid, outcome.message_id, outcome.rfc822_size),
                        outcome.rfc822_size,
                        written.size,
                        written.sha256,
                        written.name,
                        item.internal_date,
                        item.labels,
                        now,
                    ),
                ).lastrowid
        except sqlite3.IntegrityError as error:
            reason = f"vault.db already records another file for it ({error})"
            logger.error("UID %d: %s", item.uid, reason)
            return _Outcome(ItemState.FAILED, reason)
        return _Outcome(ItemState.DONE, message=message, written=written)

    def _end_all(
        self,
        folder: str,
        items: Sequence[Item],
        state: ItemState,
        reason: str,
        counts: FolderCounts,
    ) -> None:
        """End some items the same way, in one transaction.

        Args:
            folder: Their folder.
            items: The items.
            state: FAILED or SKIPPED.
            reason: Why.
            counts: The folder's counts, to add to.
        """
        self._record_all(items, state, reason)
        if state is ItemState.FAILED:
            counts.failed += len(items)
        else:
            counts.skipped += len(items)
        self.result.problems.extend((folder, item.uid, reason) for item in items)
        logger.warning("%d messages of %s: %s", len(items), safe_line(folder), safe_line(reason))
        self.done += len(items)
        self._report(folder)

    def _record_all(self, items: Sequence[Item], state: ItemState, reason: str) -> None:
        """Write the same end for some items.

        Args:
            items: The items.
            state: Their state.
            reason: Why.
        """
        with transaction(self.db):
            self.db.executemany(
                "UPDATE job_items SET state = ?, error = ? WHERE id = ?",
                [(state, reason, item.id) for item in items],
            )

    def _report(self, folder: str) -> None:
        """Report progress, if anyone is listening.

        Args:
            folder: The folder in hand.
        """
        if self.progress is not None:
            self.progress(
                ArchiveProgress(self.job.id, self.job.account, folder, self.done, self.result.total)
            )


def _batches(items: Sequence[Item], size: int, limit: int) -> Iterator[list[Item]]:
    """Split items into fetches of at most ``size`` messages and ``limit`` bytes.

    Args:
        items: The items, in order.
        size: The most messages in one.
        limit: The most bytes in one, by RFC822.SIZE; a larger message goes alone.

    Yields:
        Each batch, in order.
    """
    batch: list[Item] = []
    total = 0
    for item in items:
        if batch and (len(batch) == size or total + item.size > limit):
            yield batch
            batch, total = [], 0
        batch.append(item)
        total += item.size
    if batch:
        yield batch
