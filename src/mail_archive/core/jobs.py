"""Jobs: multi-message work, journaled in ``vault.db`` before it starts (decisions D9, invariant 6).

A job is a row in ``vault.db``'s ``jobs`` table, and every message it works on is a row in
``job_items``, written before any work on it starts. An item's state moves only forward
(:class:`ItemState`): ``pending``, ``fetched``, ``written``, ``verified``, ``deleted``, ``done``;
or ``failed`` or ``skipped``, which also end it. ``vault.db``'s triggers refuse any other move,
so no bug can send an item back to redo a step. A job stays ``active`` until every item has
ended, then it is ``done``; or it is ``cancelled``, which leaves the rest pending for good.

A crash, Ctrl-C or a dropped connection leaves the job active. Running it again carries on with
its pending items, and never redoes one that ended.

**Archiving**, the first kind of job, saves messages from a server to the vault:

1. :func:`start_archive` picks the messages from the header cache: on the server at the last
   sync, in the account, folder and dates asked for, and not yet in the vault. On Gmail it takes
   only All Mail, found by its ``\\All`` flag since its name is localized, and each X-GM-MSGID
   once: INBOX and labels are views of All Mail (D2). The same selection, asked for again,
   resumes the active job that has it, adding any messages that match since.
2. :func:`run_archive` works through the pending items, folder by folder. It opens each folder
   with ``EXAMINE`` and skips the items whose UIDVALIDITY no longer matches, since their UIDs
   may now name other messages. Then, in batches of :data:`BATCH_SIZE` messages and at most
   :data:`BATCH_BYTES`: ``UID FETCH BODY.PEEK[]``; a second fetch of any message whose
   RFC822.SIZE disagrees with its bytes; the files written and verified
   (:class:`~mail_archive.core.vault.FolderWriter`); and one transaction that records them and
   ends their items.

It reads the server only through the read-only session, so it can't change it (D9, invariant 7).

**For #14** (archive & delete): a job kind of its own, whose items go through the same archive
steps to ``verified``, then through its delete steps to ``deleted`` and ``done``. An item that
archiving finds already in the vault is done without its file being read again, so the delete
steps must verify that file in the same job before deleting anything (D9, invariant 1).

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

import hashlib
import itertools
import json
import logging
import sqlite3
import threading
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
    VaultFolder,
    VerificationError,
    WriteConflict,
    Written,
    folder_segments,
    message_file_name,
    message_id_of,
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
        internal_date: Its INTERNALDATE, in Unix seconds.
        labels: Its Gmail labels as a JSON array, as sync cached them, or None off Gmail.
    """

    id: int
    folder: str
    delimiter: str | None
    uidvalidity: int
    uid: int
    gm_msgid: int | None
    size: int
    internal_date: int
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
    """

    job: Job | None
    resumed: bool = False
    added: int = 0
    pending: int = 0
    pending_bytes: int = 0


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
        archived: Messages saved to the vault.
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
    internal_date: int
    labels: str | None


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
    candidates = _candidates(vault_db, cache, account, params)
    now = int(clock().timestamp())
    with transaction(vault_db):
        row = vault_db.execute(
            "SELECT id FROM jobs WHERE kind = ? AND account = ? AND params = ? AND state = ? "
            "ORDER BY id DESC LIMIT 1",
            (ARCHIVE, account, _canonical(params), JobState.ACTIVE),
        ).fetchone()
        resumed = row is not None
        if row is None:
            if not candidates:
                return ArchivePlan(job=None)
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
        new = [c for c in candidates if (c.folder, c.uidvalidity, c.uid) not in journaled]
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
    return ArchivePlan(
        job=load_job(vault_db, job_id),
        resumed=resumed,
        added=len(new),
        pending=pending,
        pending_bytes=pending_bytes,
    )


def _candidates(
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    account: str,
    params: dict[str, object],
) -> list[_Candidate]:
    """Find the cached messages that match a selection and aren't in the vault yet.

    A message is in the vault when a vault file came from it (the same folder, UIDVALIDITY and
    UID), when a past job found its bytes there already, or, on Gmail, when a vault file has its
    X-GM-MSGID. Nothing here compares Message-IDs: two different messages can share one.

    Args:
        vault_db: ``vault.db``.
        cache: The header cache.
        account: The account id.
        params: The selection.

    Returns:
        The messages, by folder and UID.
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
    archived = {
        (segments, uidvalidity, uid)
        for segments, uidvalidity, uid in vault_db.execute(
            "SELECT f.segments, m.uidvalidity, m.uid FROM messages m "
            "JOIN folders f ON f.id = m.folder_id WHERE m.account = ? AND m.uid IS NOT NULL",
            (account,),
        )
    }
    archived |= {
        (_segments_key(name, delimiter), uidvalidity, uid)
        for name, delimiter, uidvalidity, uid in vault_db.execute(
            "SELECT i.folder, i.delimiter, i.uidvalidity, i.uid FROM job_items i "
            "JOIN jobs j ON j.id = i.job_id "
            "WHERE j.account = ? AND i.state = ? AND i.message IS NOT NULL",
            (account, ItemState.DONE),
        )
    }
    gmail_ids = {
        gm_msgid
        for (gm_msgid,) in vault_db.execute(
            "SELECT gm_msgid FROM messages WHERE account = ? AND gm_msgid IS NOT NULL", (account,)
        )
    }
    candidates = []
    for row in rows:
        candidate = _Candidate(*row)
        key = _segments_key(candidate.folder, candidate.delimiter)
        if key is not None and (key, candidate.uidvalidity, candidate.uid) in archived:
            continue
        if candidate.gm_msgid is not None:
            if candidate.gm_msgid in gmail_ids:
                continue
            gmail_ids.add(candidate.gm_msgid)  # Once per X-GM-MSGID, even within the selection.
        candidates.append(candidate)
    return candidates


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

    The caller holds :func:`~mail_archive.core.vault.vault_lock`, and owns the session and the
    connection. Server errors don't raise: a folder the server won't open, or a fetch it
    refuses, fails those items, and a lost connection stops the run, with the job left active,
    in :attr:`ArchiveResult.error`. Ctrl-C leaves it active too, and everything consistent: what
    was recorded stays, and a file written but not yet recorded is found and recorded by the
    next run.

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
        ValueError: If the job isn't an active archive job, or a batch limit is below 1.
        VaultError: If the vault's directory is gone.
        OSError: If the vault can't be written.
        sqlite3.Error: If ``vault.db`` can't be written.
    """
    if job.kind != ARCHIVE or job.state is not JobState.ACTIVE:
        raise ValueError(f"job {job.id} isn't an active archive job")
    if batch_size < 1 or batch_bytes < 1:
        raise ValueError("a batch holds at least one message and one byte")
    run = _ArchiveRun(session, vault, vault_db, job, progress, cancel, clock)
    return run.go(batch_size, batch_bytes)


@dataclass(frozen=True, slots=True)
class _Outcome:
    """How one item ended, before it is recorded.

    Attributes:
        state: DONE, FAILED or SKIPPED.
        reason: Why it failed or was skipped.
        message: The vault row it was found in, for one already archived.
        written: Its file, for one archived now.
        raw: What the server sent, for one archived now.
    """

    state: ItemState
    reason: str | None = None
    message: int | None = None
    written: Written | None = None
    raw: RawMessage | None = None


#: Why an item that left the server is skipped.
_GONE = "it is no longer on the server"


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
        """End the job: cancelled if asked, done once no item is pending."""
        now = int(self.clock().timestamp())
        if self._cancelled():
            state = JobState.CANCELLED
        else:
            (pending,) = self.db.execute(
                "SELECT count(*) FROM job_items WHERE job_id = ? AND state = ?",
                (self.job.id, ItemState.PENDING),
            ).fetchone()
            state = JobState.ACTIVE if pending else JobState.DONE
        if state is not JobState.ACTIVE:
            with transaction(self.db):
                self.db.execute(
                    "UPDATE jobs SET state = ?, updated_at = ?, finished_at = ? WHERE id = ?",
                    (state, now, now, self.job.id),
                )
        self.result.state = state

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
        """
        counts = self.result.folders.setdefault(folder, FolderCounts())
        try:
            place = vault_folder(self.db, self.vault, self.job.account, folder, delimiter)
        except ValueError as error:
            self._end_all(folder, items, ItemState.FAILED, str(error), counts)
            return
        writer = FolderWriter(self.vault, place)
        self.result.temporary_removed += writer.removed
        try:
            select = self.session.examine(folder)
        except ImapCommandError as error:
            self._end_all(
                folder, items, ItemState.FAILED, f"the server won't open it: {error}", counts
            )
            return
        renumbered = [item for item in items if item.uidvalidity != select.uidvalidity]
        if renumbered:
            self._end_all(
                folder,
                renumbered,
                ItemState.SKIPPED,
                "the folder's UIDVALIDITY changed since the last sync, so its UIDs may now name "
                "other messages; sync, then archive again",
                counts,
            )
        live = [item for item in items if item.uidvalidity == select.uidvalidity]
        for batch in _batches(live, batch_size, batch_bytes):
            if self._cancelled():
                return
            outcomes = self._batch(place, writer, folder, batch)
            self._record(place, folder, batch, outcomes, counts)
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

    def _batch(
        self, place: VaultFolder, writer: FolderWriter, folder: str, batch: Sequence[Item]
    ) -> dict[int, _Outcome]:
        """Fetch, write and verify one batch, without recording anything yet.

        Args:
            place: The folder's place in the vault.
            writer: Its writer.
            folder: Its name on the server.
            batch: The items.

        Returns:
            Each item's outcome, by item id.

        Raises:
            ImapConnectionError: If the connection is lost.
        """
        outcomes = {
            item.id: _Outcome(ItemState.DONE, message=row)
            for item, row in self._known(place, batch)
        }
        wanted = [item for item in batch if item.id not in outcomes]
        if not wanted:
            return outcomes
        try:
            fetched = self._fetch(folder, [item.uid for item in wanted])
        except ImapCommandError as error:
            for item in wanted:
                outcomes[item.id] = _Outcome(
                    ItemState.FAILED, f"the server refused the fetch: {error}"
                )
            return outcomes
        written: list[Item] = []
        for item in wanted:
            raw = fetched.get(item.uid)
            if raw is None:
                outcomes[item.id] = _Outcome(ItemState.SKIPPED, _GONE)
                continue
            if isinstance(raw, str):
                outcomes[item.id] = _Outcome(ItemState.FAILED, raw)
                continue
            digest = hashlib.sha256(raw.data).hexdigest()
            copy = self._same_bytes(place, digest, item.uidvalidity)
            if copy is not None:
                outcomes[item.id] = _Outcome(ItemState.DONE, message=copy)
                continue
            name = message_file_name(item.uidvalidity, item.uid, raw.flags)
            try:
                file = writer.write(name, raw.data, digest)
            except WriteConflict as error:
                logger.warning(
                    "couldn't archive UID %d of %s: %s", item.uid, safe_line(folder), error
                )
                outcomes[item.id] = _Outcome(ItemState.FAILED, str(error))
                continue
            outcomes[item.id] = _Outcome(ItemState.DONE, written=file, raw=raw)
            written.append(item)
        writer.sync()
        for item in written:
            file = outcomes[item.id].written
            if file is None:
                continue
            try:
                writer.verify(file)
            except VerificationError as error:
                logger.error("UID %d of %s: %s", item.uid, safe_line(folder), error)
                outcomes[item.id] = _Outcome(ItemState.FAILED, str(error))
        return outcomes

    def _known(self, place: VaultFolder, batch: Sequence[Item]) -> Iterator[tuple[Item, int]]:
        """Find the items already in the vault, so that their bodies aren't fetched again.

        Args:
            place: The folder's place in the vault.
            batch: The items.

        Yields:
            Each item in the vault, with its vault row: the file that came from the same
            folder, UIDVALIDITY and UID, or on Gmail the one with its X-GM-MSGID.
        """
        by_uid = {
            (uidvalidity, uid): row
            for row, uidvalidity, uid in self.db.execute(
                "SELECT id, uidvalidity, uid FROM messages WHERE folder_id = ? AND uid IN "
                "(SELECT value FROM json_each(?))",
                (place.id, json.dumps([item.uid for item in batch])),
            )
        }
        gmail = [item.gm_msgid for item in batch if item.gm_msgid is not None]
        by_gm_msgid = dict(
            self.db.execute(
                "SELECT gm_msgid, id FROM messages WHERE account = ? AND gm_msgid IN "
                "(SELECT value FROM json_each(?))",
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
            "ORDER BY id LIMIT 1",
            (place.id, digest, uidvalidity),
        ).fetchone()
        return None if row is None else row[0]

    def _fetch(self, folder: str, uids: list[int]) -> dict[int, RawMessage | str]:
        """Fetch messages, and fetch again any whose RFC822.SIZE disagrees with its bytes.

        Some servers, Gmail among them, report sizes that differ from the bytes, so a mismatch
        is neither a pass nor a failure: it calls for a second fetch (docs/PLAN.md §10). Bytes
        that come back the same are archived as sent, with a warning in the log. Otherwise a
        second fetch whose bytes match its size is archived, and one that matches neither the
        first nor its size fails the message.

        Args:
            folder: The folder's name, for the log.
            uids: The UIDs.

        Returns:
            Each UID still on the server, mapped to what to archive, or to why it can't be.

        Raises:
            ImapCommandError: If the server refuses a fetch.
            ImapConnectionError: If the connection is lost.
        """
        fetched: dict[int, RawMessage | str] = {
            raw.uid: raw for raw in self.session.fetch_messages(uids)
        }
        mismatched = sorted(
            uid
            for uid, raw in fetched.items()
            if isinstance(raw, RawMessage) and raw.size != len(raw.data)
        )
        if not mismatched:
            return fetched
        self.result.size_mismatches += len(mismatched)
        again = {raw.uid: raw for raw in self.session.fetch_messages(mismatched)}
        for uid in mismatched:
            first, second = fetched[uid], again.get(uid)
            if not isinstance(first, RawMessage):
                continue
            if second is None:
                del fetched[uid]  # Expunged between the two fetches.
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
                    "neither matched its RFC822.SIZE; it will be tried again",
                    uid,
                    safe_line(folder),
                )
                fetched[uid] = (
                    "the server sent different bytes each time it was asked, and neither "
                    f"matched the RFC822.SIZE it reports ({second.size})"
                )
        return fetched

    def _record(
        self,
        place: VaultFolder,
        folder: str,
        batch: Sequence[Item],
        outcomes: dict[int, _Outcome],
        counts: FolderCounts,
    ) -> None:
        """Record a batch in one transaction: the new vault rows, and every item's end.

        Args:
            place: The folder's place in the vault.
            folder: Its name on the server.
            batch: The items.
            outcomes: How each ended.
            counts: The folder's counts, to add to.
        """
        now = int(self.clock().timestamp())
        tally: list[tuple[Item, _Outcome]] = []
        with transaction(self.db):
            for item in batch:
                outcome = outcomes[item.id]
                if outcome.written is not None and outcome.raw is not None:
                    outcome = self._insert(place, item, outcome, now)
                elif outcome.message is not None:
                    self._fill_in(outcome.message, item)
                self.db.execute(
                    "UPDATE job_items SET state = ?, message = ?, error = ? WHERE id = ?",
                    (outcome.state, outcome.message, outcome.reason, item.id),
                )
                tally.append((item, outcome))
            self.db.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (now, self.job.id))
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
                self.result.problems.append((folder, item.uid, outcome.reason))
        self.done += len(batch)

    def _insert(self, place: VaultFolder, item: Item, outcome: _Outcome, now: int) -> _Outcome:
        """Add a verified file's row to ``vault.db``.

        Args:
            place: The folder's place in the vault.
            item: Its item.
            outcome: Its file and what the server sent.
            now: The time, in Unix seconds.

        Returns:
            The outcome, with the new row; or failed, if ``vault.db`` refuses the row.
        """
        written, raw = outcome.written, outcome.raw
        if written is None or raw is None:
            return outcome
        message_id = message_id_of(raw.data)
        try:
            cursor = self.db.execute(
                "INSERT INTO messages (account, folder_id, uidvalidity, uid, gm_msgid, "
                "message_id, identity, rfc822_size, size, sha256, file_name, internal_date, "
                "labels, archived_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    self.job.account,
                    place.id,
                    item.uidvalidity,
                    item.uid,
                    item.gm_msgid,
                    message_id,
                    vault_identity(item.gm_msgid, message_id, raw.size),
                    raw.size,
                    written.size,
                    written.sha256,
                    written.name,
                    item.internal_date,
                    item.labels,
                    now,
                ),
            )
        except sqlite3.IntegrityError as error:
            reason = f"vault.db already records another file for it ({error})"
            logger.error("UID %d: %s", item.uid, reason)
            return _Outcome(ItemState.FAILED, reason)
        return _Outcome(ItemState.DONE, message=cursor.lastrowid, written=written, raw=raw)

    def _fill_in(self, message: int, item: Item) -> None:
        """Fill in what a vault row lacks from an item that turned out to be its message.

        A row that rebuild-index restored doesn't know the X-GM-MSGID, RFC822.SIZE, INTERNALDATE
        or labels, nor so the identity; the item knows them. Nothing the row has changes.

        Args:
            message: The vault row.
            item: The item.
        """
        row = self.db.execute(
            "SELECT gm_msgid, message_id, rfc822_size, identity FROM messages WHERE id = ?",
            (message,),
        ).fetchone()
        if row is None:
            return
        gm_msgid = item.gm_msgid if row[0] is None else row[0]
        rfc822_size = item.size if row[2] is None else row[2]
        identity = row[3] or vault_identity(gm_msgid, row[1], rfc822_size)
        try:
            self.db.execute(
                "UPDATE messages SET gm_msgid = ?, rfc822_size = ?, identity = ?, "
                "internal_date = coalesce(internal_date, ?), labels = coalesce(labels, ?) "
                "WHERE id = ?",
                (gm_msgid, rfc822_size, identity, item.internal_date, item.labels, message),
            )
        except sqlite3.IntegrityError:
            pass  # Its X-GM-MSGID is another row's; that row stands, and this one is left be.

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
