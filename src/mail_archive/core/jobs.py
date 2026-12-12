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
through another job, is done; one whose message the header cache shows gone from the server is
done from the file a crash left for it, or else skipped; and a job with nothing left pending is
done too.

**Archiving**, the first kind of job, saves messages from a server to the vault:

1. :func:`start_archive` picks the messages from the header cache: on the server at the last
   sync, in the account, folder and dates asked for, and not yet in the vault. On Gmail it takes
   only All Mail, found by its ``\\All`` flag since its name is localized, and each X-GM-MSGID
   once: INBOX and labels are views of All Mail (D2). The same selection, asked for again,
   resumes the active job that has it, adding any messages that match since. A vault row that
   lacks what rebuild-index couldn't restore, such as RFC822.SIZE, is filled in from the header
   cache's row for its message, with no fetch, and so is a Gmail row's X-GM-THRID, which a row
   archived before ``vault.db`` kept it lacks (#157). Mail the user has removed from the vault
   is left out while the server still has it (#124): a selection of a folder, an account or a
   date range, and so anything automatic, skips it and reports how many it skipped
   (:attr:`ArchivePlan.removed`), and so does a Gmail label folder's, though it names its rows
   by id; an archive by hand, as ``e`` on a message or a selection is, saves it again and drops
   the record of its removal. It journals the messages :data:`JOURNAL_BATCH` a transaction, so
   that a big plan keeps readers of ``vault.db`` out only while each batch commits (#241); one
   cut short leaves its job active, with what it journaled, for the same selection to resume.
2. :func:`run_archive` works through the pending items, folder by folder. It opens each folder
   with ``EXAMINE`` and skips the items whose UIDVALIDITY no longer matches, since their UIDs
   may now name other messages. Then, in batches of :data:`BATCH_SIZE` messages and at most
   :data:`BATCH_BYTES`: ``UID FETCH BODY.PEEK[]``, split in halves down to single messages when
   the server refuses it, so that a message it won't send costs only that message; a second
   fetch of any message whose RFC822.SIZE disagrees with its bytes; the files written and
   verified (:class:`~mail_archive.core.vault.FolderWriter`); and one transaction that records
   them and ends their items. A message the fetch leaves out is looked for with ``UID SEARCH``:
   one still in the folder fails, to be tried again later, and one gone has left the server.
   A message whose bytes a file of the account holds already, in any folder, gets no file of
   its own (#90): its item is done with that file's row, which links it, as when another
   client has moved or copied archived mail to another folder.

**After a crash.** A crash can leave a batch's files in ``cur/`` without their rows. A run never
writes such a message again: one that has since left the server, or been renumbered by a
UIDVALIDITY change, is recorded from its file; one fetched under a new UIDVALIDITY is matched to
its file by its bytes. Once a sync has seen such a message leave the server, the next start of
any archive of the account records its file, or skips its item if there is none, so a job
never waits for its own selection to be asked for again. A row whose file rebuild-index
found missing is no copy: the message is fetched again, and the file written takes that row
back, provided it holds the bytes the row records and is the same message: the same UID, the
same X-GM-MSGID, or a UID under another UIDVALIDITY. When another file of the account holds
those bytes, nothing is written: the message is linked to that file, and its row stays missing
(D2).

**Errors** cost what they concern: a folder whose directory can't be made, its messages; a
message that can't be written, that message. A full, read-only or failing disk, or a vault
whose directory or marker is gone, stops the run, with the job left active.

It reads the server only through the read-only session, so it can't change it (D9, invariant 7).

**For #14** (archive & delete) **and #31** (archive-everything): a job kind of its own plans
through :func:`start_archive`'s selection, so it skips the mail the user has removed from the
vault as a folder's archive does. Such mail gets no file, and so no vault copy verified in the
job, and is never deleted from the server (D9, invariant 1).

**For #14** (archive & delete): a job kind of its own, whose items go through the same archive
steps to ``verified``, then through its delete steps to ``deleted`` and ``done``. An item that
archiving finds already in the vault, or records from a file a crash left, is done without its
file being compared with the server's bytes, so the delete steps must verify that file in the
same job before deleting anything (D9, invariant 1). For one linked by its bytes, that is the
file its item's ``message`` row names, which may be in another folder's directory, under
another message's name: its fetched bytes matched only the sha256 that row records. Only a
file written by the run is read back from the disk itself, right after its write; a file found
in ``cur/`` is hashed as it is read, which may come from the system's cache, so #14 can't count
that read as a check of the disk. And a message the server leaves out of the delete job's fetch
can't be verified in that job, so it isn't deleted in that job, though its row looks the same
as a verified one's.

**For #29** (the TUI): :func:`start_archive` takes the ids of the header cache's rows, for a
message or a selection, and :func:`run_archive` reports :class:`ArchiveProgress` and stops
between batches when its ``cancel`` event is set. Both belong in a thread worker (D6).

**For #15** (bulk operations): the rows a selection takes are one statement's
(:data:`_SELECTABLE`, :data:`_DATED`), so the TUI counts them by dates
(:func:`selection_counts`, :func:`selection_dates`). A delete action's review keeps the rows it
counted (:func:`selected_rows`), and its run takes only those the last sync still finds under the
same folder, UIDVALIDITY and UID (:func:`still_selected`): never mail a sync brought in since, and
nothing of a folder renumbered since (D9, invariant 4). Bulk Delete, a plain delete that needs no
vault copy (D9, invariant 1), is a job of a kind of its own, :data:`PLAIN_DELETE`, journaled
before any delete is sent (invariant 6, :func:`start_plain_delete`): its items go pending, then
marked sent (``sent_at``) with the vault bin's copy of their bytes, then DELETED once ``UID
SEARCH`` shows them gone, then DONE once written down in the deleted-mail bin (vault migration
0017). Its run, which takes a writable session, is :mod:`mail_archive.core.clearing`'s
(:func:`~mail_archive.core.clearing.run_plain_delete`); it resumes and cancels as every job does
(:func:`resume_job`, :func:`cancel_job`).

Typical usage example:

    with vault_lock(lock_dir, vault):
        plan = start_archive(vault, vault_db, cache, "work", folder="INBOX")
        if plan.job is not None:
            with open_session(account) as session:
                result = run_archive(session, vault, vault_db, plan)
"""

import errno
import hashlib
import itertools
import json
import logging
import sqlite3
import threading
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from mail_archive.core.bin import RemovedMail, drop_removals, removed_mail
from mail_archive.core.db import VAULT, load_migrations, migrate, transaction
from mail_archive.core.imap import (
    ImapCommandError,
    ImapConnectionError,
    ImapSession,
    refuse_writable,
)
from mail_archive.core.models import RawMessage, SelectInfo
from mail_archive.core.state import SERVER_IN_VAULT, VAULT_SCHEMA
from mail_archive.core.text import safe_line
from mail_archive.core.vault import (
    CachedFolder,
    FolderWriter,
    ServerFolders,
    Vault,
    VaultError,
    VaultFolder,
    VaultGone,
    VerificationError,
    WriteConflict,
    Written,
    check_vault_present,
    find_vault_folder,
    fold_key,
    folder_levels,
    folder_owner,
    folder_segments,
    fsync_directory,
    message_file_name,
    message_id_of,
    parse_file_name,
    sha256_on_disk,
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

#: The most new items one of a plan's transactions journals (#241). A transaction that writes
#: more than ``vault.db``'s page cache holds, SQLite's default of 2,000 KiB, spills it to the
#: file, which takes the EXCLUSIVE lock and keeps every reader out, the TUI's lookup of a message
#: it opens among them, until its commit. Probed with SQLite 3.53.1, one transaction held 19,700
#: INBOX items, 9,800 of a folder whose name has 46 characters, or 10,100 of Gmail's with three
#: labels before it spilled, though 3,700 with twelve labels each: so readers wait only while a
#: batch commits, but for rows that long, which keep them out from their spill to that commit.
#: On CI's runners a batch commits in 1 to 6 ms; on a Mac, each commit's F_FULLFSYNC can take
#: tens of milliseconds.
JOURNAL_BATCH = 5_000

#: The errors that mean the vault can't be written at all, rather than one folder or file:
#: a full disk or quota, a read-only one, or one failing. They stop a run.
_VAULT_WIDE = frozenset(
    {errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EIO, errno.ENXIO, errno.ENODEV}
)

#: A header cache row's X-GM-THRID, Gmail's conversation: a header row's own, else what the
#: minimal fetch read of a minimal row, kept in a column of its own (cache migration 0011).
_GM_THRID = "coalesce(gm_thrid, minimal_gm_thrid)"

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
    verified and recorded. Archive & delete (#14) takes it through the states between: WRITTEN
    once its message's copy is in the vault and recorded, VERIFIED once that file is checked
    against the disk in the job, DELETED once ``UID SEARCH`` shows the server removed it, and
    DONE once that is written down. Nothing writes FETCHED: fetched bytes are held in memory
    only, so a crash loses them, and the item, still PENDING, is fetched again. ``vault.db``'s
    triggers let an item reach DELETED only from VERIFIED, and only in an archive & delete job
    (vault migration 0016).
    """

    PENDING = "pending"
    FETCHED = "fetched"
    WRITTEN = "written"
    VERIFIED = "verified"
    DELETED = "deleted"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


#: The states in which an item's message has a copy in the vault that the item links it to.
_IN_THE_VAULT = (ItemState.WRITTEN, ItemState.VERIFIED, ItemState.DELETED, ItemState.DONE)

#: The states an archive & delete item hasn't ended in.
_OPEN = (
    ItemState.PENDING,
    ItemState.FETCHED,
    ItemState.WRITTEN,
    ItemState.VERIFIED,
    ItemState.DELETED,
)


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
        gm_thrid: Its X-GM-THRID on Gmail, its conversation, as sync cached it (#157); None
            off Gmail, and when sync couldn't read it or the item was journaled before
            ``vault.db`` kept it.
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
    gm_thrid: int | None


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
        removed: How many of those it left out because the user had removed them from the
            vault and the server still has them (#124); always 0 for an archive by hand
            (``by_hand``), which saves them again, but not for every selection by id: a Gmail
            label folder's archive names its rows by id and isn't by hand.
        filled: How many vault rows it filled in from the header cache: what rebuild-index
            couldn't restore from the files, for messages already in the vault.
        filled_threads: How many Gmail vault rows it filled in only the X-GM-THRID of, which a
            row archived before ``vault.db`` kept it lacks (#157); a row that took more, as a
            row rebuild-index restored does, counts in ``filled`` alone.
        server: What the header cache knows of the account's folders (:func:`server_folders`),
            with which :func:`run_archive` tells the folder a directory rebuild-index recorded
            belongs to, as the selection did; None when the cache lists no folder of the
            account.
    """

    job: Job | None
    resumed: bool = False
    added: int = 0
    pending: int = 0
    pending_bytes: int = 0
    matched: int = 0
    removed: int = 0
    filled: int = 0
    filled_threads: int = 0
    server: ServerFolders | None = None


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
        failed: Messages that couldn't be saved; for archive & delete, those that couldn't be
            saved, verified or deleted.
        bytes: The size of the files saved.
        deleted: Archive & delete's alone: messages taken off the server, to its Trash or
            expunged, once their vault copies were verified (#14).
        in_trash: Archive & delete's alone, in trash mode: messages of the Trash folder itself,
            archived and verified, and left where a delete would have put them.
    """

    archived: int = 0
    already: int = 0
    skipped: int = 0
    failed: int = 0
    bytes: int = 0
    deleted: int = 0
    in_trash: int = 0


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
    gm_thrid: int | None


class _Archived:
    """What the vault holds of an account, to tell which messages are in it already.

    A message is in the vault when a file there came from it (the same folder, UIDVALIDITY and
    UID), when a past job found its bytes there already, in a file of any folder of the
    account, or, on Gmail, when a file has its X-GM-MSGID. A row whose file rebuild-index found
    missing doesn't count, and nothing here compares Message-IDs: two different messages can
    share one.
    """

    def __init__(
        self,
        vault_db: sqlite3.Connection,
        account: str,
        server: ServerFolders | None,
    ) -> None:
        """Read what the vault holds of the account.

        Args:
            vault_db: ``vault.db``.
            account: The account id.
            server: What the header cache knows of the account's folders, for
                :func:`~mail_archive.core.vault.find_vault_folder`; or None.
        """
        self._db = vault_db
        self._account = account
        self._server = server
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
        # An archive & delete item links its message to its copy from WRITTEN on (#14).
        self._by_job = {
            (_segments_key(name, delimiter), uidvalidity, uid): message
            for name, delimiter, uidvalidity, uid, message in vault_db.execute(
                "SELECT i.folder, i.delimiter, i.uidvalidity, i.uid, i.message FROM job_items i "
                "JOIN jobs j ON j.id = i.job_id JOIN messages m ON m.id = i.message "
                "WHERE j.account = ? AND i.state IN (SELECT value FROM json_each(?)) "
                "AND m.missing_since IS NULL",
                (account, json.dumps(_IN_THE_VAULT)),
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
            self._folders[key] = find_vault_folder(
                self._db, self._account, name, delimiter, server=self._server
            )
        return self._folders[key]

    def add(self, folder_id: int, uidvalidity: int, uid: int, row: int) -> None:
        """Note a row recorded since this was read.

        Args:
            folder_id: Its folder's row.
            uidvalidity: Its UIDVALIDITY.
            uid: Its UID.
            row: Its id.
        """
        self._by_uid[(folder_id, uidvalidity, uid)] = row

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
        candidates: The ones to work on: those not in the vault, for an archive; for archive &
            delete, those in the vault too.
        removed: How many it left out because the user had removed them from the vault (#124).
        in_vault: How many of the candidates are in the vault already: archive & delete's alone.
    """

    matched: int = 0
    candidates: list[_Candidate] = field(default_factory=list)
    removed: int = 0
    in_vault: int = 0


def start_archive(
    vault: Vault,
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    account: str,
    *,
    folder: str | None = None,
    after: datetime | None = None,
    before: datetime | None = None,
    ids: Collection[int] | None = None,
    by_hand: bool | None = None,
    clock: Callable[[], datetime] = _now,
) -> ArchivePlan:
    """Pick the messages to archive, and journal them in an archive job before any is fetched.

    The messages come from the header cache: on the server at the last sync, in a folder sync
    sweeps, matching what is asked, and not yet in the vault. On Gmail that means All Mail
    only, once per X-GM-MSGID. If an active archive job of the account has the same selection,
    it is resumed, and messages that match since it began join it; otherwise a new job starts.
    They are journaled :data:`JOURNAL_BATCH` a transaction (#241): should the plan fail or be
    cut short part way, the job stays active with those journaled so far, all pending, and the
    same selection, asked for again, resumes it and journals the rest.

    Mail the user has removed from the vault is left out while the server still has it (#124),
    and :attr:`ArchivePlan.removed` says how much. An archive by hand takes it instead, and
    the records of its removals go first, every copy each removed file stood for (D2).

    Before that, the account's active archive jobs are rolled forward (:func:`_roll_forward`),
    so that a job whose messages all reached the vault since, through other jobs, or left the
    server, is done. And each of the account's vault rows that lacks what rebuild-index
    couldn't restore is filled in from the header cache's row for its message, whether that is
    still on the server or not: X-GM-MSGID, RFC822.SIZE, INTERNALDATE, labels and so the
    identity, and X-GM-THRID, which a row archived before ``vault.db`` kept it lacks too
    (#157). The caller holds :func:`~mail_archive.core.vault.vault_lock`.

    Args:
        vault: The vault, where a file a crash left for a message that has left the server
            since is looked for.
        vault_db: ``vault.db``.
        cache: The header cache.
        account: The account id.
        folder: Only this folder, as sync lists it; ``INBOX`` in any case. On Gmail, only All
            Mail can be named, by its own name.
        after: Only messages whose INTERNALDATE is at or after this (D18).
        before: Only messages whose INTERNALDATE is before this.
        ids: Only these rows of the header cache's ``server_messages``, as the TUI selects them.
        by_hand: Whether this is the user's own choice of messages, which saves mail they had
            removed from the vault again (#124). None means whatever ``ids`` says, as the
            command line's selections do; a Gmail label folder's archive names its rows by id
            and is still a folder's archive, so the TUI passes False for it.
        clock: Tells the time, for the journal.

    Returns:
        The job and what is left in it, or no job when there's nothing to archive.

    Raises:
        ValueError: If ``after`` or ``before`` has no time zone.
        VaultGone: If the vault's directory is gone, as when its drive was pulled; also when
            that is why ``vault.db`` can't be written.
        OSError: If a file a crash left can't be read, as when the vault's disk fails.
        sqlite3.Error: If ``vault.db`` can't be written otherwise.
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
    chosen = ids is not None if by_hand is None else by_hand
    try:
        return _start_archive(vault, vault_db, cache, account, params, now, by_hand=chosen)
    except sqlite3.Error as error:
        _check_vault(vault, error)  # A pulled drive, rather than a broken vault.db.
        raise


def _start_archive(
    vault: Vault,
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    account: str,
    params: dict[str, object],
    now: int,
    *,
    by_hand: bool,
) -> ArchivePlan:
    """Do what :func:`start_archive` says: the selection, the job and its first
    :data:`JOURNAL_BATCH` new items in one transaction, then the rest that many a transaction,
    the last of which counts what is pending, so that none outgrows ``vault.db``'s page cache,
    whose spill would keep readers out until its commit (#241).

    A crash between two of them leaves the job active, with the items journaled so far pending
    and none fetched, since nothing runs a job before its plan returns. The same selection,
    asked for again, resumes it and journals the rest, as it journals mail that matches since;
    another selection's archive journals that mail in a job of its own, which archives each
    message once, and the next start of any archive ends the cut-short job's items, their
    messages then in the vault (:func:`_roll_forward`).

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        cache: The header cache.
        account: The account id.
        params: The selection.
        now: The time, in Unix seconds.
        by_hand: Whether it is the user's own choice of messages, which takes back the removals
            of the mail it names before anything else here leaves that mail out (#124).

    Returns:
        The plan.
    """
    with transaction(vault_db):
        server = server_folders(vault_db, cache, account)
        archived = _Archived(vault_db, account, server)
        removed = _take_back(cache, vault_db, account, params, by_hand=by_hand)
        _roll_forward(vault, vault_db, cache, account, archived, removed, now)
        filled, filled_threads = _fill_from_cache(vault_db, cache, account, server)
        selection = _select(cache, account, params, archived, removed)
        if selection.removed:
            logger.info(
                "%s of %s removed from the vault, and still on the server, isn't archived "
                "again; archive the message itself to save it again",
                _messages(selection.removed),
                account,
            )
        idle = ArchivePlan(  # The plan with no job to run.
            job=None,
            matched=selection.matched,
            removed=selection.removed,
            filled=filled,
            filled_threads=filled_threads,
            server=server,
        )
        row = vault_db.execute(
            "SELECT id FROM jobs WHERE kind = ? AND account = ? AND params = ? AND state = ? "
            "ORDER BY id DESC LIMIT 1",
            (ARCHIVE, account, _canonical(params), JobState.ACTIVE),
        ).fetchone()
        resumed = row is not None
        if row is None:
            if not selection.candidates:
                return idle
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
        _journal(vault_db, job_id, new[:JOURNAL_BATCH])
        if len(new) <= JOURNAL_BATCH:
            return _planned(vault_db, job_id, now, idle, resumed=resumed, added=len(new))
    for start in range(JOURNAL_BATCH, len(new), JOURNAL_BATCH):
        with transaction(vault_db):
            _journal(vault_db, job_id, new[start : start + JOURNAL_BATCH])
    with transaction(vault_db):
        return _planned(vault_db, job_id, now, idle, resumed=resumed, added=len(new))


def _journal(vault_db: sqlite3.Connection, job_id: int, candidates: Sequence[_Candidate]) -> None:
    """Journal messages as an active job's pending items.

    Args:
        vault_db: ``vault.db``, in a transaction.
        job_id: The job.
        candidates: The messages, at most :data:`JOURNAL_BATCH` of them.
    """
    vault_db.executemany(
        "INSERT INTO job_items (job_id, folder, delimiter, uidvalidity, uid, gm_msgid, size, "
        "internal_date, labels, gm_thrid) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
                c.gm_thrid,
            )
            for c in candidates
        ],
    )


def _planned[P: (ArchivePlan, DeletePlan)](
    vault_db: sqlite3.Connection,
    job_id: int,
    now: int,
    idle: P,
    *,
    resumed: bool,
    added: int,
    open_states: Sequence[ItemState] = (ItemState.PENDING,),
) -> P:
    """Finish a plan once its job's items are journaled, in the transaction of the last of them.

    Args:
        vault_db: ``vault.db``, in a transaction.
        job_id: The job.
        now: The time, in Unix seconds.
        idle: The plan with no job to run, as its selection found it.
        resumed: Whether the job is an active one resumed, rather than a new one.
        added: How many items were journaled now.
        open_states: The states an item of the job hasn't ended in.

    Returns:
        The plan with the job; or, when none of its items is open, without it, the job done.
    """
    vault_db.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (now, job_id))
    pending, pending_bytes = vault_db.execute(
        "SELECT count(*), coalesce(sum(size), 0) FROM job_items WHERE job_id = ? "
        "AND state IN (SELECT value FROM json_each(?))",
        (job_id, json.dumps(open_states)),
    ).fetchone()
    if not pending:
        # Every item has ended, as when a run stopped after its last batch: it is done.
        vault_db.execute(
            "UPDATE jobs SET state = ?, updated_at = ?, finished_at = ? WHERE id = ?",
            (JobState.DONE, now, now, job_id),
        )
        return idle
    return replace(
        idle,
        job=load_job(vault_db, job_id),
        resumed=resumed,
        added=added,
        pending=pending,
        pending_bytes=pending_bytes,
    )


def server_folders(
    vault_db: sqlite3.Connection, cache: sqlite3.Connection, account: str
) -> ServerFolders | None:
    """Read what the header cache knows of an account's folders, for telling which of them a
    directory that rebuild-index recorded belongs to.

    The messages are read only of the listed folders whose levels match a recorded row's but
    for case and normalization, and none at all while ``vault.db`` has no such row; of the
    folders the server no longer lists, only the names of those that match one.

    Args:
        vault_db: ``vault.db``.
        cache: The header cache.
        account: The account id.

    Returns:
        The account's folders; None when the cache lists none, as before the first sync.
    """
    names = cache.execute(
        "SELECT id, name, delimiter FROM folders WHERE account = ? AND listed = 1", (account,)
    ).fetchall()
    if not names:
        return None
    recorded = {
        tuple(fold_key(level) for level in json.loads(segments))
        for (segments,) in vault_db.execute(
            "SELECT segments FROM folders WHERE account = ? AND name IS NULL", (account,)
        )
    }
    cached: dict[tuple[str, ...], CachedFolder] = {}
    for folder_id, name, delimiter in names:
        try:
            levels = folder_segments(name, delimiter)
        except ValueError:
            continue
        if tuple(fold_key(level) for level in levels) not in recorded:
            continue
        by_number = {
            (uidvalidity, uid): (message_id, size)
            for uidvalidity, uid, message_id, size in cache.execute(
                "SELECT uidvalidity, uid, message_id, size FROM server_messages "
                "WHERE folder_id = ?",
                (folder_id,),
            )
        }
        message_ids = frozenset(
            message_id for message_id, _ in by_number.values() if message_id is not None
        )
        cached[levels] = CachedFolder(by_number, message_ids)
    unlisted: set[tuple[str, ...]] = set()
    for name, delimiter in cache.execute(
        "SELECT name, delimiter FROM folders WHERE account = ? AND listed = 0", (account,)
    ):
        try:
            levels = folder_segments(name, delimiter)
        except ValueError:
            continue
        if tuple(fold_key(level) for level in levels) in recorded:
            unlisted.add(levels)
    return ServerFolders(
        folder_levels((name, delimiter) for _, name, delimiter in names),
        cached,
        frozenset(unlisted),
    )


def _fill_from_cache(
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    account: str,
    server: ServerFolders | None,
) -> tuple[int, int]:
    """Fill in the account's vault rows that lack what rebuild-index couldn't restore.

    Each takes what its message's row in the header cache has, found by folder, UIDVALIDITY
    and UID, whether the message is still on the server or has left it: the cache keeps such a
    row, marked so. The folder is the cache's of the vault folder's name, once a server folder
    has confirmed it. For a folder row rebuild-index recorded, it is the listed folder the row's
    files show it belongs to (:func:`~mail_archive.core.vault.folder_owner`), never another one
    whose name is like it, so that a row never takes another message's size or date, even where
    no Message-ID tells two messages apart; with no such folder, it is one the server no longer
    lists, with exactly the row's levels, as a deleted folder's. The cache's row must be the
    same message by its Message-ID, where both have one. A Gmail row whose labels aren't known
    yet, as for a message whose headers sync couldn't read (#56), counts as lacking them.

    Then each Gmail row that lacks only its X-GM-THRID, as one archived before ``vault.db``
    kept it does (#157), takes it from the cache's rows of its message, found by its
    X-GM-MSGID (:func:`_fill_threads`).

    Args:
        vault_db: ``vault.db``, in a transaction.
        cache: The header cache.
        account: The account id.
        server: What the header cache knows of the account's folders, or None.

    Returns:
        How many rows took what rebuild-index couldn't restore, with their X-GM-THRID or not;
        and how many took only their X-GM-THRID, as rows archived before ``vault.db`` kept it
        do (#157).
    """
    lacking = vault_db.execute(
        "SELECT m.id, m.folder_id, m.uidvalidity, m.uid, m.message_id, f.name, f.segments "
        "FROM messages m JOIN folders f ON f.id = m.folder_id "
        "WHERE m.account = ? AND m.missing_since IS NULL AND m.uid IS NOT NULL "
        "AND (m.rfc822_size IS NULL OR m.internal_date IS NULL OR m.identity IS NULL "
        "OR (m.gm_msgid IS NOT NULL AND m.labels IS NULL))",
        (account,),
    ).fetchall()
    filled: set[int] = set()
    threads: set[int] = set()
    if lacking:
        filled, threads = _fill_by_place(vault_db, cache, account, server, lacking)
    threads |= _fill_threads(vault_db, cache, account)
    # A row that took more as well, as a rebuilt row does, counts in the first alone.
    return len(filled), len(threads - filled)


def _fill_by_place(
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    account: str,
    server: ServerFolders | None,
    lacking: Sequence[tuple[int, int, int, int, str | None, str | None, str]],
) -> tuple[set[int], set[int]]:
    """Fill in rows from the header cache's rows of their messages, by folder, UIDVALIDITY and
    UID, as :func:`_fill_from_cache` says.

    Args:
        vault_db: ``vault.db``, in a transaction.
        cache: The header cache.
        account: The account id.
        server: What the header cache knows of the account's folders, or None.
        lacking: Each row's id, folder row, UIDVALIDITY, UID and Message-ID, with its folder's
            name and levels.

    Returns:
        The rows that took what rebuild-index couldn't restore, with their X-GM-THRID or not;
        and the rows that took only their X-GM-THRID.
    """
    by_name: dict[str, int] = {}
    listed: dict[tuple[str, ...], list[int]] = defaultdict(list)
    unlisted: dict[tuple[str, ...], list[int]] = defaultdict(list)
    for cache_id, name, delimiter, is_listed in cache.execute(
        "SELECT id, name, delimiter, listed FROM folders WHERE account = ? ORDER BY id",
        (account,),
    ):
        by_name[name] = cache_id
        try:
            levels = folder_segments(name, delimiter)
        except ValueError:
            continue
        (listed if is_listed else unlisted)[levels].append(cache_id)
    sources: dict[int, list[int]] = {}  # vault.db's folder row -> the cache folders to fill from
    filled: set[int] = set()
    threads: set[int] = set()
    for row_id, folder_id, uidvalidity, uid, message_id, name, segments in lacking:
        if folder_id not in sources:
            if name is not None:
                sources[folder_id] = [by_name[name]] if name in by_name else []
            else:
                owner = None if server is None else folder_owner(vault_db, server, folder_id)
                if owner is not None:
                    sources[folder_id] = listed.get(owner, [])
                else:
                    sources[folder_id] = unlisted.get(tuple(json.loads(segments)), [])
        for cache_folder in sources[folder_id]:
            found = cache.execute(
                f"SELECT gm_msgid, size, internal_date, labels, message_id, {_GM_THRID} "  # noqa: S608
                "FROM server_messages WHERE folder_id = ? AND uidvalidity = ? AND uid = ?",
                (cache_folder, uidvalidity, uid),
            ).fetchone()
            if found is None:
                continue
            cached_id = found[4]
            if message_id is not None and cached_id is not None and cached_id != message_id:
                continue
            restored, threaded = _fill_in(
                vault_db,
                row_id,
                gm_msgid=found[0],
                rfc822_size=found[1],
                internal_date=found[2],
                labels=found[3],
                gm_thrid=found[5],
            )
            if restored:
                filled.add(row_id)
            elif threaded:
                threads.add(row_id)
            break
    return filled, threads


def _fill_threads(
    vault_db: sqlite3.Connection, cache: sqlite3.Connection, account: str
) -> set[int]:
    """Fill in the X-GM-THRID of the account's Gmail rows that lack it, from the header cache.

    A row archived before ``vault.db`` kept it has none (#157). Each takes the one the cache
    holds for its message, found by its X-GM-MSGID, which the message keeps in every folder of
    the account and across a UIDVALIDITY change, whether the message is still on the server or
    has left it; one the cache has no row of with the id, as when its message left Gmail
    before this ``cache.db`` was made, keeps none, and is looked for again at the next start.
    A row whose file rebuild-index found missing is left, as the other fill-ins leave it: the
    file written for it takes the id with the row.

    Args:
        vault_db: ``vault.db``, in a transaction.
        cache: The header cache.
        account: The account id.

    Returns:
        The rows that changed.
    """
    lacking = {
        vault_identity(gm_msgid, None, None): (row_id, gm_msgid)
        for row_id, gm_msgid in vault_db.execute(
            "SELECT id, gm_msgid FROM messages WHERE account = ? AND gm_msgid IS NOT NULL "
            "AND gm_thrid IS NULL AND missing_since IS NULL",
            (account,),
        )
    }
    if not lacking:
        return set()
    found = cache.execute(
        f"SELECT identity, {_GM_THRID} FROM server_messages "  # noqa: S608 - a constant
        "WHERE account = ? AND identity IN (SELECT value FROM json_each(?)) "
        f"AND {_GM_THRID} IS NOT NULL",
        (account, json.dumps(list(lacking))),
    ).fetchall()
    filled = {lacking[identity]: thrid for identity, thrid in found}
    vault_db.executemany(
        "UPDATE messages SET gm_thrid = ? WHERE id = ? AND gm_msgid = ? AND gm_thrid IS NULL",
        [(thrid, row_id, gm_msgid) for (row_id, gm_msgid), thrid in filled.items()],
    )
    return {row_id for row_id, _ in filled}


def _take_back(
    cache: sqlite3.Connection,
    vault_db: sqlite3.Connection,
    account: str,
    params: dict[str, object],
    *,
    by_hand: bool,
) -> RemovedMail:
    """Read what the user has removed from an account's vault, less what an archive by hand of
    its own takes back (#124).

    An archive by hand saves the mail it names again, so the removals of that mail are no
    longer recorded: every copy each removed file stood for (D2), not only the copy it names.
    That goes first, before anything else in the planning leaves removed mail out, so that the
    archive's selection and the jobs rolled forward see the same records.

    Args:
        cache: The header cache.
        vault_db: ``vault.db``, in a transaction.
        account: The account id.
        params: The selection.
        by_hand: Whether the selection is the user's own choice of messages.

    Returns:
        What is still recorded as removed from the account's vault.
    """
    removed = removed_mail(vault_db, account)
    ids = params.get("ids")
    if not by_hand or not ids or not removed:
        return removed
    rows = cache.execute(
        "SELECT f.name, f.delimiter, m.uidvalidity, m.uid, m.gm_msgid FROM server_messages m "
        "JOIN folders f ON f.id = m.folder_id "
        "WHERE m.account = ? AND m.id IN (SELECT value FROM json_each(?))",
        (account, json.dumps(ids)),
    ).fetchall()
    taken = {found for values in rows if (found := removed.removal(*values)) is not None}
    if not taken:
        return removed
    records = drop_removals(vault_db, taken)
    logger.info(
        "%s of %s archived by hand after being removed from the vault: %d records of those "
        "removals go, so an archive of the folders takes that mail again",
        _messages(len(taken)),
        account,
        records,
    )
    return removed_mail(vault_db, account)


#: The header cache's rows a selection may take, over ``server_messages m`` and ``folders f``:
#: the account's present rows, not superseded, of folders sync lists, has swept and can open;
#: on Gmail All Mail's alone, where its mail is archived from (D2); of the folder asked for, and
#: of the rows asked for by id, if any. Bulk operations' counts and Bulk Delete (#15) read the
#: same rows (:func:`selection_counts`, :func:`selected_ids`), so they are what archive & delete
#: would take.
_SELECTABLE = """m.account = :account AND m.present = 1 AND m.superseded = 0
    AND f.listed = 1 AND f.swept = 1 AND f.selectable = 1
    AND (m.gm_msgid IS NULL OR f.special_use = :all)
    AND (:folder IS NULL OR f.name = :folder)
    AND (:ids IS NULL OR m.id IN (SELECT value FROM json_each(:ids)))"""

#: And of those, the rows a selection's dates take: an INTERNALDATE from ``:after`` on, and
#: before ``:before``, each when given (D18).
_DATED = """AND (:after IS NULL OR m.internal_date >= :after)
    AND (:before IS NULL OR m.internal_date < :before)"""


def _selectable(account: str, params: Mapping[str, object]) -> dict[str, object]:
    """Bind :data:`_SELECTABLE` and :data:`_DATED` for a selection: its folder, dates and ids, as
    a job's params hold them (:func:`_delete_params`).

    Args:
        account: The account id.
        params: The selection.

    Returns:
        The statement's parameters.
    """
    ids = params.get("ids")
    return {
        "account": account,
        "all": "\\All",
        "folder": params.get("folder"),
        "after": params.get("after"),
        "before": params.get("before"),
        "ids": None if ids is None else json.dumps(ids),
    }


def _selection(
    folder: str | None,
    after: datetime | None,
    before: datetime | None,
    ids: Collection[int] | None,
) -> dict[str, object]:
    """Write a selection as archive & delete's params hold it: a folder named INBOX in any
    case as INBOX, the dates in Unix seconds, and the ids sorted.

    Raises:
        ValueError: If ``after`` or ``before`` has no time zone.
    """
    params = _delete_params(
        folder, after, before, ids, verify=HASH, server_delete=TRASH, trash=None
    )
    return {key: params[key] for key in ("folder", "after", "before", "ids") if key in params}


def selection_counts(
    cache: sqlite3.Connection,
    account: str,
    ranges: Sequence[tuple[int | None, int | None]],
    *,
    folder: str | None = None,
    ids: Collection[int] | None = None,
) -> list[int]:
    """Count the messages archive & delete would match in each of some ranges of dates, in one
    statement however many ranges there are, as Explorer counts its date groups (#162), for bulk
    operations (#15).

    The count is of the rows the selection matches (:attr:`DeletePlan.matched`): the vault's
    copies and the mail removed from the vault among them.

    Args:
        cache: The header cache.
        account: The account id.
        ranges: Each range's first moment and the first moment after it, in Unix seconds; None
            for no start, or no end.
        folder: Only this folder, as sync lists it.
        ids: Only these rows of the header cache's ``server_messages``.

    Returns:
        Each range's count, in their order.
    """
    params = _selectable(account, _selection(folder, None, None, ids))
    params["ranges"] = json.dumps([{"after": after, "before": before} for after, before in ranges])
    statement = f"""
        SELECT (SELECT count(*) FROM server_messages m JOIN folders f ON f.id = m.folder_id
            WHERE {_SELECTABLE}
                AND (r.value ->> 'after' IS NULL OR m.internal_date >= r.value ->> 'after')
                AND (r.value ->> 'before' IS NULL OR m.internal_date < r.value ->> 'before'))
        FROM json_each(:ranges) r ORDER BY r.key
        """  # noqa: S608 - built from constants
    return [number for (number,) in cache.execute(statement, params)]


def selection_dates(
    cache: sqlite3.Connection,
    account: str,
    *,
    folder: str | None = None,
    ids: Collection[int] | None = None,
) -> Iterator[int]:
    """Read the INTERNALDATE of each message archive & delete would match, for the years bulk
    operations offer (#15): read once, row by row, however many years they span, so that one
    wild date, such as year 1, costs nothing more (#162).

    Args:
        cache: The header cache.
        account: The account id.
        folder: Only this folder, as sync lists it.
        ids: Only these rows of the header cache's ``server_messages``.

    Yields:
        Each matched message's INTERNALDATE, in Unix seconds; none for one without.
    """
    params = _selectable(account, _selection(folder, None, None, ids))
    statement = f"""SELECT m.internal_date FROM server_messages m
        JOIN folders f ON f.id = m.folder_id
        WHERE {_SELECTABLE} AND m.internal_date IS NOT NULL"""  # noqa: S608
    for (moment,) in cache.execute(statement, params):
        yield moment


def selected_ids(
    cache: sqlite3.Connection,
    account: str,
    *,
    folder: str | None = None,
    after: datetime | None = None,
    before: datetime | None = None,
    ids: Collection[int] | None = None,
) -> list[int]:
    """List the header cache's rows archive & delete would match, for Bulk Delete (#15): every
    one, the vault's copies and the mail removed from the vault among them, since a plain
    delete needs no copy (D9, invariant 1).

    Args:
        cache: The header cache.
        account: The account id.
        folder: Only this folder, as sync lists it.
        after: Only messages whose INTERNALDATE is at or after this.
        before: Only messages whose INTERNALDATE is before this.
        ids: Only these rows of the header cache's ``server_messages``.

    Returns:
        The ``server_messages`` ids, by folder and UID.

    Raises:
        ValueError: If ``after`` or ``before`` has no time zone.
    """
    params = _selectable(account, _selection(folder, after, before, ids))
    statement = f"""SELECT m.id FROM server_messages m JOIN folders f ON f.id = m.folder_id
        WHERE {_SELECTABLE} {_DATED} ORDER BY f.name, m.uid"""  # noqa: S608
    return [row_id for (row_id,) in cache.execute(statement, params)]


@dataclass(frozen=True, slots=True)
class Reviewed:
    """A message a delete action's review counted (#15): its header cache row, and the folder,
    UIDVALIDITY and UID the row named then.

    The run takes it only while that row is still on the server, as the last sync found it,
    under the same folder, UIDVALIDITY and UID (:func:`still_selected`): so mail a sync brings
    in after the review is never taken, and a folder renumbered since has nothing taken, since
    its UIDs may name other mail (D9, invariant 4).

    Attributes:
        row: Its ``server_messages`` row.
        folder: Its folder then, as sync listed it. Untrusted text (D20).
        uidvalidity: That folder's UIDVALIDITY then.
        uid: Its UID then.
    """

    row: int
    folder: str
    uidvalidity: int
    uid: int


def selected_rows(
    cache: sqlite3.Connection,
    account: str,
    *,
    folder: str | None = None,
    after: datetime | None = None,
    before: datetime | None = None,
    ids: Collection[int] | None = None,
) -> tuple[Reviewed, ...]:
    """List the rows :func:`selected_ids` lists, each with the folder, UIDVALIDITY and UID it
    names: what a delete action's review counts, and what its run may take (#15).

    Args:
        cache: The header cache.
        account: The account id.
        folder: Only this folder, as sync lists it.
        after: Only messages whose INTERNALDATE is at or after this.
        before: Only messages whose INTERNALDATE is before this.
        ids: Only these rows of the header cache's ``server_messages``.

    Returns:
        The rows, by folder and UID.

    Raises:
        ValueError: If ``after`` or ``before`` has no time zone.
    """
    params = _selectable(account, _selection(folder, after, before, ids))
    statement = f"""SELECT m.id, f.name, m.uidvalidity, m.uid FROM server_messages m
        JOIN folders f ON f.id = m.folder_id
        WHERE {_SELECTABLE} {_DATED} ORDER BY f.name, m.uid"""  # noqa: S608
    return tuple(Reviewed(*row) for row in cache.execute(statement, params))


def still_selected(
    cache: sqlite3.Connection, account: str, reviewed: Iterable[Reviewed]
) -> list[int]:
    """Find which of the rows a review counted a delete action may take now (#15): those the
    last sync still found on the server, in a folder archive & delete selects from, under the
    folder, UIDVALIDITY and UID the review saw. Nothing else: not mail a sync brought in since,
    and not a row of a folder renumbered since, whose UIDs may name other mail (D9, invariant 4).

    Args:
        cache: The header cache.
        account: The account id.
        reviewed: The rows the review counted.

    Returns:
        Their ids, by folder and UID.
    """
    wanted = {each.row: (each.folder, each.uidvalidity, each.uid) for each in reviewed}
    if not wanted:
        return []
    params = _selectable(account, _selection(None, None, None, wanted))
    statement = f"""SELECT m.id, f.name, m.uidvalidity, m.uid FROM server_messages m
        JOIN folders f ON f.id = m.folder_id
        WHERE {_SELECTABLE} ORDER BY f.name, m.uid"""  # noqa: S608
    return [
        row_id
        for row_id, name, uidvalidity, uid in cache.execute(statement, params)
        if wanted.get(row_id) == (name, uidvalidity, uid)
    ]


@dataclass(frozen=True, slots=True)
class PlainDeletePlan:
    """What Bulk Delete would take off the server (#15): its dry run, by the rows it would
    delete (:func:`selected_ids`) and the List's own test of a vault copy, so that it says of
    each what the List says of it; or, from :func:`start_plain_delete` or :func:`resume_job`,
    its job, journaled.

    Attributes:
        messages: How many messages; for a job, how many of its items haven't ended.
        size: Their total RFC822.SIZE, as sync cached it: the size on the server.
        in_vault: How many of them the vault holds a copy of: those stay there. Not counted for
            a job resumed.
        job: The job to run; None for a dry run, or when there's nothing to delete.
        gone: Of the messages the review counted, how many the last sync no longer finds under
            the same folder, UIDVALIDITY and UID, so the job left them out.
        server_delete: Where the job puts server copies: :data:`TRASH` or :data:`EXPUNGE`;
            None for a dry run.
        trash: The Trash folder they go to in trash mode, as sync lists it; else None.
    """

    messages: int
    size: int
    in_vault: int
    job: Job | None = None
    gone: int = 0
    server_delete: str | None = None
    trash: str | None = None

    @property
    def not_in_vault(self) -> int:
        """How many the vault holds no copy of: Delete keeps none of them (D9, invariant 1)."""
        return self.messages - self.in_vault


def plan_plain_delete(
    cache: sqlite3.Connection,
    account: str,
    *,
    folder: str | None = None,
    after: datetime | None = None,
    before: datetime | None = None,
    ids: Collection[int] | None = None,
) -> PlainDeletePlan:
    """Work out what Bulk Delete would take off the server, changing nothing: its dry run (#15).

    Args:
        cache: The header cache, with ``vault.db`` attached
            (:func:`~mail_archive.core.state.attach_vault`), or without one when there's no
            vault, so the vault holds nothing.
        account: The account id.
        folder: Only this folder, as sync lists it.
        after: Only messages whose INTERNALDATE is at or after this.
        before: Only messages whose INTERNALDATE is before this.
        ids: Only these rows of the header cache's ``server_messages``.

    Returns:
        The plan.

    Raises:
        ValueError: If ``after`` or ``before`` has no time zone.
    """
    params = _selectable(account, _selection(folder, after, before, ids))
    attached = any(name == VAULT_SCHEMA for _, name, _ in cache.execute("PRAGMA database_list"))
    # The List's test reads s and f (core.state): the selection's rows, as m, are those rows.
    in_vault = (
        f"""sum(EXISTS (SELECT 1 FROM server_messages s JOIN folders f ON f.id = s.folder_id
            WHERE s.id = m.id AND {SERVER_IN_VAULT}))"""  # noqa: S608 - built from constants
        if attached
        else "0"
    )
    statement = f"""SELECT count(*), coalesce(sum(m.size), 0), coalesce({in_vault}, 0)
        FROM server_messages m JOIN folders f ON f.id = m.folder_id
        WHERE {_SELECTABLE} {_DATED}"""  # noqa: S608 - built from constants
    messages, size, copies = cache.execute(statement, params).fetchone()
    return PlainDeletePlan(messages, size, copies)


def _select(
    cache: sqlite3.Connection,
    account: str,
    params: dict[str, object],
    archived: _Archived,
    removed: RemovedMail,
    *,
    archived_too: bool = False,
) -> _Selection:
    """Find the cached messages that match a selection, and which of them aren't in the vault.

    Mail the user has removed from the vault is left out, since the server still has it: the
    cache lists only what the last sync found there (#124). An archive by hand has taken back
    the removals of the mail it names already (:func:`_take_back`), so nothing of it is left
    out here. Archive & delete never takes them back, so it never deletes such mail: it gets no
    vault copy verified in the job (D9, invariant 1).

    Args:
        cache: The header cache.
        account: The account id.
        params: The selection.
        archived: What the vault holds of the account.
        removed: What the user has removed from the account's vault.
        archived_too: Whether the messages in the vault are candidates too, as archive &
            delete's are, whose copies it checks before deleting them.

    Returns:
        What it matched: the messages to work on, by folder and UID.
    """
    rows = cache.execute(
        f"""
        SELECT f.name, f.delimiter, m.uidvalidity, m.uid, m.gm_msgid, m.size, m.internal_date,
            m.labels,
            -- Only beside an X-GM-MSGID, as vault.db keeps it (#157).
            CASE WHEN m.gm_msgid IS NOT NULL THEN coalesce(m.gm_thrid, m.minimal_gm_thrid) END
        FROM server_messages m JOIN folders f ON f.id = m.folder_id
        WHERE {_SELECTABLE} {_DATED}
        ORDER BY f.name, m.uid
        """,  # noqa: S608 - built from constants
        _selectable(account, params),
    ).fetchall()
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
        if row is not None and not archived_too:
            continue
        if candidate.gm_msgid is not None:
            if candidate.gm_msgid in gmail_ids:
                continue  # Once per X-GM-MSGID, even within the selection.
            gmail_ids.add(candidate.gm_msgid)
        if (
            row is None
            and removed.removal(
                candidate.folder,
                candidate.delimiter,
                candidate.uidvalidity,
                candidate.uid,
                candidate.gm_msgid,
            )
            is not None
        ):
            selection.removed += 1  # Removed from the vault, and still on the server (#124).
            continue
        if row is not None:
            selection.in_vault += 1
        selection.candidates.append(candidate)
    return selection


def _roll_forward(
    vault: Vault,
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    account: str,
    archived: _Archived,
    removed: RemovedMail,
    now: int,
) -> None:
    """Carry an account's active archive jobs forward to where the vault and the server are now.

    Nothing is fetched. A pending item ends here when:

    - its message reached the vault since, through another job: it is done;
    - the header cache shows that its message has left the server, at a UIDVALIDITY change
      included, or that its folder has been renumbered since it was journaled (the cache
      drops the old row of a message it finds again under a new UID, and its folder row has
      the new UIDVALIDITY), and its folder's ``cur/`` holds the file an interrupted run wrote
      for it: it is done, recorded from that file, as its run would;
    - the same, with no such file: it is skipped, since no run could fetch it under its UID.
      A renumbered message is in the cache under its new UID, for any archive to take, so its
      old item is skipped quietly;
    - the user has removed its message from the vault since it was journaled, and the server
      still has it: it is skipped, since no archive saves it again while that stands (#124).
      An archive by hand has taken back the removals of the mail it names before this
      (:func:`_take_back`), so its own items stay pending for its run.

    So a job ends whatever selection is asked for next, and no file a crash left waits for
    the original one. An item whose message the cache shows on the server, or doesn't know,
    stays pending for its run. A job left with nothing pending is done.

    Args:
        vault: The vault.
        vault_db: ``vault.db``, in a transaction.
        cache: The header cache.
        account: The account id.
        archived: What the vault holds of the account; rows recorded here join it.
        removed: What the user has removed from the account's vault.
        now: The time, in Unix seconds.

    Raises:
        VaultGone: If the vault's directory is gone.
        OSError: If the vault can't be read at all.
    """
    rows = vault_db.execute(
        "SELECT i.id, i.folder, i.delimiter, i.uidvalidity, i.uid, i.gm_msgid, i.size, "
        "i.internal_date, i.labels, i.gm_thrid FROM job_items i JOIN jobs j ON j.id = i.job_id "
        "WHERE j.kind = ? AND j.account = ? AND j.state = ? AND i.state = ? "
        "ORDER BY i.folder, i.uid, i.id",
        (ARCHIVE, account, JobState.ACTIVE, ItemState.PENDING),
    ).fetchall()
    found = recorded = 0
    skipped: dict[tuple[str, str], list[int]] = defaultdict(list)
    writers: dict[int, FolderWriter | None] = {}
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
                gm_thrid=item.gm_thrid,
            )
            _end(vault_db, item, ItemState.DONE, message=row)
            found += 1
            continue
        why = _left_server(cache, account, item)
        if why is None:
            # On the server, as far as the cache knows: its run fetches it, unless the user has
            # removed it from the vault since it was journaled (#124).
            if _was_removed(removed, item):
                _end(vault_db, item, ItemState.SKIPPED, reason=_REMOVED)
                skipped[(item.folder, _REMOVED)].append(item.uid)
            continue
        stored = None
        folder_id = archived.folder(item.folder, item.delimiter)
        if folder_id is not None:
            if folder_id not in writers:
                writers[folder_id] = _writer_for(vault, vault_db, account, folder_id)
            writer = writers[folder_id]
            if writer is not None:
                stored = _record_left_file(vault, vault_db, account, writer, folder_id, item, now)
            if stored is not None:
                archived.add(folder_id, item.uidvalidity, item.uid, stored)
        if stored is not None:
            _end(vault_db, item, ItemState.DONE, message=stored)
            recorded += 1
        else:
            _end(vault_db, item, ItemState.SKIPPED, reason=why)
            skipped[(item.folder, why)].append(item.uid)
    for (folder, why), uids in skipped.items():
        logger.info(
            "%s of %s, UIDs %s, journaled in an archive job, skipped: %s",
            _messages(len(uids)),
            safe_line(folder),
            _uid_set(uids),
            why,
        )
    finished = vault_db.execute(
        "UPDATE jobs SET state = ?, updated_at = ?, finished_at = ? "
        "WHERE kind = ? AND account = ? AND state = ? "
        "AND NOT EXISTS (SELECT 1 FROM job_items WHERE job_id = jobs.id AND state = ?)",
        (JobState.DONE, now, now, ARCHIVE, account, JobState.ACTIVE, ItemState.PENDING),
    ).rowcount
    gone = sum(len(uids) for (_, why), uids in skipped.items() if why != _REMOVED)
    left_vault = sum(len(uids) for (_, why), uids in skipped.items() if why == _REMOVED)
    if found or recorded or gone or left_vault or finished:
        logger.info(
            "rolled %s's archive jobs forward: %s found in the vault, %s recorded from files "
            "an interrupted run wrote, %s skipped as gone from the server or renumbered, %s "
            "skipped as removed from the vault, %s done",
            account,
            _messages(found),
            _messages(recorded),
            _messages(gone),
            _messages(left_vault),
            f"{finished} job" if finished == 1 else f"{finished} jobs",
        )


def _was_removed(removed: RemovedMail, item: Item) -> bool:
    """Whether the user has removed an item's message from the vault (#124).

    Args:
        removed: What the user has removed from the account's vault.
        item: The item.

    Returns:
        Whether a removal covers its copy.
    """
    return (
        removed.removal(item.folder, item.delimiter, item.uidvalidity, item.uid, item.gm_msgid)
        is not None
    )


def _end(
    vault_db: sqlite3.Connection,
    item: Item,
    state: ItemState,
    *,
    message: int | None = None,
    reason: str | None = None,
) -> None:
    """End one item.

    Args:
        vault_db: ``vault.db``, in a transaction.
        item: The item.
        state: DONE or SKIPPED.
        message: Its vault row, if done.
        reason: Why, if skipped.
    """
    vault_db.execute(
        "UPDATE job_items SET state = ?, message = ?, error = ? WHERE id = ?",
        (state, message, reason, item.id),
    )


def _left_server(cache: sqlite3.Connection, account: str, item: Item) -> str | None:
    """Say whether the header cache shows that an item's message can't be fetched under its UID.

    A sync marks a row no longer present once its message is expunged, or its folder is gone.
    After a UIDVALIDITY change it drops the old rows of the messages it finds again under new
    UIDs, so an old row that stays, marked superseded, is a message that left at the reset, and
    an item with no row at all, whose folder the cache now has under another UIDVALIDITY, is one
    renumbered.

    Args:
        cache: The header cache.
        account: The account id.
        item: The item.

    Returns:
        Why, if its row is no longer present, or its folder was renumbered; None if its row is
        present, or the cache can't tell.
    """
    row = cache.execute(
        "SELECT m.present FROM server_messages m JOIN folders f ON f.id = m.folder_id "
        "WHERE f.account = ? AND f.name = ? AND m.uidvalidity = ? AND m.uid = ?",
        (account, item.folder, item.uidvalidity, item.uid),
    ).fetchone()
    if row is not None:
        return None if row[0] else _GONE
    folder = cache.execute(
        "SELECT uidvalidity FROM folders WHERE account = ? AND name = ?", (account, item.folder)
    ).fetchone()
    if folder is not None and folder[0] is not None and folder[0] != item.uidvalidity:
        return _SUPERSEDED
    return None


def _writer_for(
    vault: Vault, vault_db: sqlite3.Connection, account: str, folder_id: int
) -> FolderWriter | None:
    """Open the writer of a folder the vault has, to look for a file an interrupted run left.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        account: The account id.
        folder_id: The folder's row.

    Returns:
        The writer; or None if the folder's directory isn't there or isn't the vault's, as
        when it is a symbolic link, so it holds no such file.

    Raises:
        VaultGone: If the vault's directory is gone.
        OSError: If the vault can't be read at all.
    """
    path, segments = vault_db.execute(
        "SELECT path, segments FROM folders WHERE id = ?", (folder_id,)
    ).fetchone()
    place = VaultFolder(folder_id, account, tuple(json.loads(segments)), path)
    if not (vault.folder_directory(place) / "cur").is_dir():
        return None
    try:
        writer = FolderWriter(vault, place)
    except VaultGone:
        raise
    except VaultError:
        return None
    except OSError as error:
        _stop_if_vault_wide(vault, error)
        return None
    if writer.removed:
        logger.info(
            "removed %d files an interrupted write left in %s", writer.removed, safe_line(path)
        )
    for kept in writer.kept:
        logger.warning(
            "left %s as it is, since its folder's cur/ holds a file of the same name, whose data "
            "it may share; check the drive before removing it",
            safe_line(kept.relative_to(vault.root).as_posix()),
        )
    return writer


def _record_left_file(
    vault: Vault,
    vault_db: sqlite3.Connection,
    account: str,
    writer: FolderWriter,
    folder_id: int,
    item: Item,
    now: int,
) -> int | None:
    """Record the file an interrupted run wrote for an item, if its folder holds one.

    Args:
        vault: The vault.
        vault_db: ``vault.db``, in a transaction.
        account: The account id.
        writer: The folder's writer.
        folder_id: The folder's row.
        item: The item, whose message can no longer be fetched.
        now: The time, in Unix seconds.

    Returns:
        The file's new vault row; or None if there's no such file, or it can't be recorded.

    Raises:
        VaultGone: If the vault's directory is gone.
        OSError: If the vault can't be read at all.
    """
    name = writer.existing(f"{item.uidvalidity}-{item.uid}")
    if name is None:
        return None
    try:
        data = writer.read(name)
    except OSError as error:
        _stop_if_vault_wide(vault, error)
        logger.warning("UID %d of %s: %s", item.uid, safe_line(item.folder), _why(error))
        return None
    written = writer.accept(name, data)
    conflict = _conflict(vault_db, account, folder_id, item, written.sha256)
    if conflict is not None:
        logger.warning("UID %d of %s: %s", item.uid, safe_line(item.folder), conflict)
        return None
    writer.sync()
    row, reason = _store(
        vault_db,
        account,
        folder_id,
        item,
        written,
        message_id=message_id_of(data),
        rfc822_size=item.size,
        now=now,
    )
    if row is None:
        logger.warning("UID %d of %s: %s", item.uid, safe_line(item.folder), safe_line(str(reason)))
        return None
    logger.info(
        "UID %d of %s: recorded %s, which an interrupted run had written, from the file",
        item.uid,
        safe_line(item.folder),
        name,
    )
    return row


def _fill_in(
    vault_db: sqlite3.Connection,
    message: int,
    *,
    gm_msgid: int | None,
    rfc822_size: int | None,
    internal_date: int | None,
    labels: str | None,
    gm_thrid: int | None,
) -> tuple[bool, bool]:
    """Fill in what a vault row lacks, from what the server reports for its message.

    A row that rebuild-index restored doesn't know the X-GM-MSGID, RFC822.SIZE, INTERNALDATE
    or labels, nor so the identity; nor the X-GM-THRID, which no row archived before
    ``vault.db`` kept it has either (#157). Nothing the row has changes, and the X-GM-THRID is
    taken only with the X-GM-MSGID it came with, once the row has that one.

    Args:
        vault_db: ``vault.db``, in a transaction.
        message: The vault row.
        gm_msgid: The message's X-GM-MSGID on Gmail, else None.
        rfc822_size: Its RFC822.SIZE.
        internal_date: Its INTERNALDATE, if known.
        labels: Its Gmail labels as a JSON array, or None.
        gm_thrid: Its X-GM-THRID on Gmail, its conversation, if known.

    Returns:
        Whether the row took any of what rebuild-index couldn't restore, and whether it took
        its X-GM-THRID: both False when it didn't change.
    """
    row = vault_db.execute(
        "SELECT gm_msgid, message_id, rfc822_size, identity, internal_date, labels, gm_thrid "
        "FROM messages WHERE id = ?",
        (message,),
    ).fetchone()
    if row is None:
        return False, False
    old_gm, message_id, old_size, old_identity, old_date, old_labels, old_thrid = row
    old = (old_gm, old_size, old_identity, old_date, old_labels, old_thrid)
    size = old_size if old_size is not None else rfc822_size
    date = old_date if old_date is not None else internal_date
    kept = old_labels if old_labels is not None else labels
    for gm in (old_gm if old_gm is not None else gm_msgid, old_gm):
        identity = old_identity or vault_identity(gm, message_id, size)
        reported = gm is not None and gm == gm_msgid  # The X-GM-THRID came with this X-GM-MSGID.
        thrid = gm_thrid if old_thrid is None and reported else old_thrid
        values = (gm, size, identity, date, kept, thrid)
        if values == old:
            return False, False
        try:
            vault_db.execute(
                "UPDATE messages SET gm_msgid = ?, rfc822_size = ?, identity = ?, "
                "internal_date = ?, labels = ?, gm_thrid = ? WHERE id = ?",
                (*values, message),
            )
        except sqlite3.IntegrityError:
            continue  # Its X-GM-MSGID is another row's; that row stands, and this one keeps none.
        return values[:-1] != old[:-1], thrid != old_thrid
    return False, False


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
            "labels, gm_thrid FROM job_items WHERE job_id = ? AND state = ? ORDER BY folder, uid",
            (job.id, ItemState.PENDING),
        )
    ]


def run_archive(
    session: ImapSession,
    vault: Vault,
    vault_db: sqlite3.Connection,
    plan: ArchivePlan,
    *,
    progress: Callable[[ArchiveProgress], object] | None = None,
    cancel: threading.Event | None = None,
    batch_size: int = BATCH_SIZE,
    batch_bytes: int = BATCH_BYTES,
    clock: Callable[[], datetime] = _now,
) -> ArchiveResult:
    """Archive a plan's job: its pending messages, each recorded in ``vault.db`` once verified.

    It takes the plan whole, so that the run tells the folder a directory rebuild-index
    recorded belongs to as the selection did, from :attr:`ArchivePlan.server`. The job is read
    again from ``vault.db``, so a job that has gone stale, such as one cancelled since, can't
    run. The caller holds :func:`~mail_archive.core.vault.vault_lock`, and owns the session and
    the connection. Server errors don't raise: a folder the server won't open, or a message it
    won't send, fails those items, and a lost connection stops the run, with the job left
    active, in :attr:`ArchiveResult.error`. Ctrl-C leaves it active too, and everything
    consistent: what was recorded stays, and a file written but not yet recorded is found and
    recorded by the next run, or by the next start of any archive of the account once its
    message has left the server.

    Args:
        session: A logged-in, read-only session on the account's server.
        vault: The vault.
        vault_db: ``vault.db``.
        plan: What :func:`start_archive` found to do, with an active archive job.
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
        TypeError: If the session can write (:func:`~mail_archive.core.imap.refuse_writable`):
            then nothing is sent, and neither the vault nor ``vault.db`` is touched.
        ValueError: If the plan has no job, ``vault.db`` doesn't record its job as an active
            archive job, or a batch limit is below 1.
        VaultGone: If the vault's directory is gone; also when that is why ``vault.db`` can't
            be written.
        OSError: If the vault can't be written at all, as when its disk is full or read-only.
        sqlite3.Error: If ``vault.db`` can't be written otherwise.
    """
    refuse_writable(session, "an archive")
    if plan.job is None:
        raise ValueError("the plan has no job: there was nothing to archive")
    try:
        current = load_job(vault_db, plan.job.id)
    except KeyError:
        raise ValueError(f"vault.db records no job {plan.job.id}") from None
    if current.kind != ARCHIVE or current.state is not JobState.ACTIVE:
        raise ValueError(f"job {plan.job.id} isn't an active archive job")
    if batch_size < 1 or batch_bytes < 1:
        raise ValueError("a batch holds at least one message and one byte")
    run = _ArchiveRun(session, vault, vault_db, current, progress, cancel, clock, plan.server)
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
        linked: Whether ``message`` is a copy that only its bytes tie it to, another
            message's file, whose row this one never fills in.
        twin: For one whose bytes a file written earlier in the same batch holds, that
            file's item, whose row it is linked to once recorded.
        server_sha256: The sha256 of the bytes the server sent for it in this run, for one
            whose copy holds them; None for one found in the vault, or recorded from a file a
            crash left, without them.
    """

    state: ItemState
    reason: str | None = None
    message: int | None = None
    written: Written | None = None
    message_id: str | None = None
    rfc822_size: int | None = None
    linked: bool = False
    twin: int | None = None
    server_sha256: str | None = None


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
        on_server: The folder's UIDs, from the run's one ``UID SEARCH`` of it, made the first
            time a fetch leaves a message out.
    """

    folder: str
    vault_folder: VaultFolder
    writer: FolderWriter
    counts: FolderCounts
    initial: dict[str, str]
    unrecorded: dict[str, list[tuple[Written, int | None]]] | None = None
    claimed: set[str] = field(default_factory=set)
    on_server: frozenset[int] | None = None


#: Why an item that left the server is skipped.
_GONE = "it is no longer on the server"

#: Why an item is skipped whose message the user removed from the vault while the server still
#: has it (#124): no archive of its folder, its account or a date range saves it again.
_REMOVED = (
    "you removed it from your vault, and the server still has it, so an archive of its folder "
    "doesn't save it again; archive the message itself to save it again"
)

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

#: Why an item of a folder renumbered since it was journaled is skipped, once a sync has found
#: the folder's messages under their new UIDs: an archive of them takes those.
_SUPERSEDED = (
    "the folder's UIDVALIDITY changed since it was journaled, and the last sync found the "
    "folder's messages under their new UIDs, which an archive takes them under"
)

#: The skips that aren't problems: nothing is left undone that another archive won't do.
_QUIET = frozenset({_GONE, _SUPERSEDED})

#: Why a message whose file went missing, and whose bytes differ from the ones vault.db
#: records for it, isn't archived.
_CONFLICT = (
    "its file is missing from the vault, and vault.db records other bytes for it than these, "
    "so its record is kept as it is and nothing is written; restore its file from a backup to "
    "put it right (mail-archive doctor lists it as missing)"
)

#: Finds a vault file of the account, in any folder, holding a fetched message's bytes (#90),
#: through ``messages_by_account_sha256`` (vault migration 0005). Its parameters: the account,
#: the sha256, then the message's X-GM-MSGID twice, since on Gmail a row with another one is
#: another message's copy (D2).
_HELD = (
    "SELECT id FROM messages WHERE account = ? AND sha256 = ? AND missing_since IS NULL "
    "AND (? IS NULL OR gm_msgid IS NULL OR gm_msgid = ?) ORDER BY id LIMIT 1"
)

#: Why a message failed whose bytes are those of another message in its batch, once that
#: one's file couldn't be recorded.
_TWIN_FAILED = (
    "another message of the batch holds the same bytes, and its file couldn't be recorded; a "
    "later archive job tries it again"
)


def _why(error: OSError) -> str:
    """Say what went wrong in a file operation, without the paths it names.

    Args:
        error: The error.

    Returns:
        Its description, such as ``File name too long``.
    """
    return error.strerror or str(error)


def _stop_if_vault_wide(vault: Vault, error: OSError) -> None:
    """Stop if a file error means the vault can't be written at all.

    Call it in the handler of the error.

    Args:
        vault: The vault.
        error: The error.

    Raises:
        VaultGone: If the vault's directory is gone.
        OSError: ``error`` again, if it is a full, read-only or failing disk.
    """
    _check_vault(vault, error)
    if error.errno in _VAULT_WIDE:
        raise error


def _check_vault(vault: Vault, cause: BaseException | None = None) -> None:
    """Make sure the vault is still there, as its drive may have been pulled or unmounted.

    Args:
        vault: The vault.
        cause: The error that made it worth asking, if any.

    Raises:
        VaultGone: If its directory or its marker is gone (:func:`check_vault_present`).
    """
    check_vault_present(vault.root, cause)


def _conflict(
    vault_db: sqlite3.Connection, account: str, folder_id: int, item: Item, digest: str
) -> str | None:
    """Say why a message's bytes can't take back the row whose file went missing, if so.

    A row rebuild-index found missing records what the server sent when the message was
    archived. Bytes that differ from those never replace that record.

    Args:
        vault_db: ``vault.db``.
        account: The account id.
        folder_id: The folder's row in ``vault.db``.
        item: The item.
        digest: The sha256 of the bytes in hand.

    Returns:
        The reason, or None if no such row records other bytes for the message.
    """
    row = vault_db.execute(
        "SELECT 1 FROM messages WHERE missing_since IS NOT NULL AND sha256 IS NOT ? AND ("
        "(folder_id = ? AND uidvalidity = ? AND uid = ?) OR (account = ? AND gm_msgid = ?)) "
        "LIMIT 1",
        (digest, folder_id, item.uidvalidity, item.uid, account, item.gm_msgid),
    ).fetchone()
    return None if row is None else _CONFLICT


def _missing_row(
    vault_db: sqlite3.Connection,
    account: str,
    folder_id: int,
    uidvalidity: int | None,
    uid: int | None,
    gm_msgid: int | None,
    digest: str,
) -> int | None:
    """Find the row whose file went missing that a file of these bytes takes back.

    It is the same message's, with the same bytes: in this folder, under the same UIDVALIDITY
    and UID, or under another UIDVALIDITY, as after a reset; or on Gmail, with the same
    X-GM-MSGID. Another message with the same bytes, in the same folder under the same
    UIDVALIDITY, never takes it.

    Args:
        vault_db: ``vault.db``.
        account: The account id.
        folder_id: The folder's row.
        uidvalidity: The UIDVALIDITY in the file's name.
        uid: The UID in the file's name.
        gm_msgid: The message's X-GM-MSGID on Gmail, else None.
        digest: The sha256 of the file's bytes.

    Returns:
        The row's id, or None.
    """
    row = vault_db.execute(
        "SELECT id FROM messages WHERE missing_since IS NOT NULL AND sha256 = ? AND ("
        "(folder_id = ? AND (uidvalidity IS NOT ? OR uid = ?)) OR (account = ? AND gm_msgid = ?)) "
        "ORDER BY (folder_id = ? AND uidvalidity IS ? AND uid IS ?) DESC, id LIMIT 1",
        (digest, folder_id, uidvalidity, uid, account, gm_msgid, folder_id, uidvalidity, uid),
    ).fetchone()
    return None if row is None else row[0]


def _store(
    vault_db: sqlite3.Connection,
    account: str,
    folder_id: int,
    item: Item,
    written: Written,
    *,
    message_id: str | None,
    rfc822_size: int | None,
    now: int,
) -> tuple[int | None, str | None]:
    """Add a verified file's row to ``vault.db``, or give it the row whose file went missing.

    The row's UIDVALIDITY and UID are the file's, from its name: a file an interrupted run
    wrote before a UIDVALIDITY change keeps the numbers it was fetched under. A row that
    rebuild-index found missing, with the same bytes, takes the file back, keeping all it
    records, when it is the same message's (:func:`_missing_row`). Another message with the
    same bytes, in the same folder under the same UIDVALIDITY, gets a row of its own.

    Args:
        vault_db: ``vault.db``, in a transaction.
        account: The account id.
        folder_id: The folder's row.
        item: Its item.
        written: Its file.
        message_id: The file's Message-ID, normalized.
        rfc822_size: The RFC822.SIZE the server reports for it.
        now: The time, in Unix seconds.

    Returns:
        The row's id, and None; or None and why ``vault.db`` refused the row.
    """
    parsed = parse_file_name(written.name)
    uidvalidity, uid = (
        (item.uidvalidity, item.uid)
        if parsed is None or parsed.uid is None
        else (parsed.uidvalidity, parsed.uid)
    )
    message = _missing_row(
        vault_db, account, folder_id, uidvalidity, uid, item.gm_msgid, written.sha256
    )
    try:
        if message is not None:
            vault_db.execute(
                "UPDATE messages SET folder_id = ?, uidvalidity = ?, uid = ?, file_name = ?, "
                "missing_since = NULL WHERE id = ?",
                (folder_id, uidvalidity, uid, written.name, message),
            )
            _fill_in(
                vault_db,
                message,
                gm_msgid=item.gm_msgid,
                rfc822_size=rfc822_size,
                internal_date=item.internal_date,
                labels=item.labels,
                gm_thrid=item.gm_thrid,
            )
            return message, None
        cursor = vault_db.execute(
            "INSERT INTO messages (account, folder_id, uidvalidity, uid, gm_msgid, message_id, "
            "identity, rfc822_size, size, sha256, file_name, internal_date, labels, gm_thrid, "
            "archived_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                account,
                folder_id,
                uidvalidity,
                uid,
                item.gm_msgid,
                message_id,
                vault_identity(item.gm_msgid, message_id, rfc822_size),
                rfc822_size,
                written.size,
                written.sha256,
                written.name,
                item.internal_date,
                item.labels,
                item.gm_thrid if item.gm_msgid is not None else None,
                now,
            ),
        )
    except sqlite3.IntegrityError as error:
        return None, f"vault.db already records another file for it ({error})"
    return cursor.lastrowid, None


class _ArchiveRun:
    """One run of an archive job: its folders, one after another, batch by batch.

    Attributes:
        archived_state: The state an item ends the archive steps in, once its message is in the
            vault: DONE for an archive; WRITTEN for archive & delete, whose own steps follow.
        open_states: The states an item of the job hasn't ended in, while the job has more to do.
    """

    archived_state = ItemState.DONE
    open_states: tuple[ItemState, ...] = (ItemState.PENDING,)

    def __init__(
        self,
        session: ImapSession,
        vault: Vault,
        vault_db: sqlite3.Connection,
        job: Job,
        progress: Callable[[ArchiveProgress], object] | None,
        cancel: threading.Event | None,
        clock: Callable[[], datetime],
        server: ServerFolders | None,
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
            server: What the header cache knows of the account's folders, for
                :func:`~mail_archive.core.vault.vault_folder`; or None.
        """
        self.session = session
        self.vault = vault
        self.db = vault_db
        self.job = job
        self.progress = progress
        self.cancel = cancel
        self.clock = clock
        self.server = server
        self.result = ArchiveResult(job.id, job.account)
        self.done = 0
        # Whether a refused fetch is split in halves, to find the messages refused. It stops
        # once every message of a batch was refused, one by one, and starts again once the
        # server sends anything, so that one bad spell doesn't cost the rest of a folder.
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
        items = self._items()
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
                "%s job %d of %s stopped: %s",
                "archive & delete" if self.job.kind == ARCHIVE_DELETE else "archive",
                self.job.id,
                self.job.account,
                safe_line(str(error)),
            )
            return self.result
        self._finish()
        return self.result

    def _items(self) -> list[Item]:
        """List the items this run works on.

        Returns:
            The job's pending items, by folder and UID.
        """
        return pending_items(self.db, self.job)

    def _cancelled(self) -> bool:
        """Say whether the run was asked to stop.

        Returns:
            True once the cancel event is set.
        """
        return self.cancel is not None and self.cancel.is_set()

    def _finish(self) -> None:
        """End the job: done once no item is open, cancelled if asked, else left active.

        A job whose last batch ended every item is done, even if a cancel came during it.
        """
        now = int(self.clock().timestamp())
        (pending,) = self.db.execute(
            "SELECT count(*) FROM job_items WHERE job_id = ? "
            "AND state IN (SELECT value FROM json_each(?))",
            (self.job.id, json.dumps(self.open_states)),
        ).fetchone()
        if not pending:
            state = JobState.DONE
        elif self._cancelled():
            state = JobState.CANCELLED
        else:
            state = JobState.ACTIVE
        if state is not JobState.ACTIVE:
            try:
                with transaction(self.db):
                    self.db.execute(
                        "UPDATE jobs SET state = ?, updated_at = ?, finished_at = ? WHERE id = ?",
                        (state, now, now, self.job.id),
                    )
            except sqlite3.Error as error:
                _check_vault(self.vault, error)
                raise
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
        _stop_if_vault_wide(self.vault, error)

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
        opened = self._open_folder(folder, delimiter, items, counts)
        if opened is None:
            return
        here, select = opened
        renumbered = [item for item in items if item.uidvalidity != select.uidvalidity]
        if renumbered:
            self._renumbered(here, renumbered, select.uidvalidity)
        live = [item for item in items if item.uidvalidity == select.uidvalidity]
        self._splitting = True
        for batch in _batches(live, batch_size, batch_bytes):
            if self._cancelled():
                return
            _check_vault(self.vault)  # A drive pulled since the last batch stops the run here.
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

    def _open_folder(
        self, folder: str, delimiter: str | None, items: list[Item], counts: FolderCounts
    ) -> tuple[_Place, SelectInfo] | None:
        """Get a folder ready: its directory in the vault, its writer, and ``EXAMINE``.

        Args:
            folder: The folder.
            delimiter: Its hierarchy delimiter.
            items: Its items, which fail together if it can't be got ready.
            counts: The folder's counts.

        Returns:
            The folder as the run works on it, and what ``EXAMINE`` said; or None, once the
            items have failed.

        Raises:
            ImapConnectionError: If the connection is lost.
            VaultGone: If the vault's directory is gone.
            OSError: If the vault can't be written at all.
        """
        _check_vault(self.vault)
        try:
            place = vault_folder(
                self.db, self.vault, self.job.account, folder, delimiter, server=self.server
            )
            writer = FolderWriter(self.vault, place)
        except VaultGone:
            raise
        except (ValueError, VaultError) as error:
            self._end_all(folder, items, ItemState.FAILED, str(error), counts)
            return None
        except OSError as error:
            self._stop_if_vault_wide(error)
            reason = f"its directory in the vault can't be made: {_why(error)}"
            self._end_all(folder, items, ItemState.FAILED, reason, counts)
            return None
        except sqlite3.Error as error:
            _check_vault(self.vault, error)  # The drive pulled since the check above.
            raise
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
            return None
        return here, select

    def _renumbered(self, here: _Place, items: list[Item], uidvalidity: int) -> None:
        """End the items of a folder renumbered since they were journaled, recording any a
        crash wrote.

        Their UIDs may now name other messages, so nothing is fetched under them. A message
        already in the vault is done; one whose file an interrupted run left in ``cur/`` is
        recorded from that file; the rest are skipped. Once the job holds items under the
        folder's new UIDVALIDITY, a sync has found its messages under their new UIDs, so that
        skip isn't a problem: the job archives them under those.

        Args:
            here: The folder.
            items: Its items under an old UIDVALIDITY.
            uidvalidity: The folder's UIDVALIDITY now.
        """
        renumbered = self.db.execute(
            "SELECT 1 FROM job_items WHERE job_id = ? AND folder = ? AND uidvalidity = ? LIMIT 1",
            (self.job.id, here.folder, uidvalidity),
        ).fetchone()
        why = _RENUMBERED if renumbered is None else _SUPERSEDED
        outcomes = {
            item.id: _Outcome(ItemState.DONE, message=row)
            for item, row in self._known(here.vault_folder, items)
        }
        for item in items:
            if item.id not in outcomes:
                found = self._from_file(here, item)
                outcomes[item.id] = found or _Outcome(ItemState.SKIPPED, why)
        here.writer.sync()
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
        still_there = self._still_there(here, absent) if absent else {}
        taken: dict[str, Item] = {}  # The batch's files, by sha256: the item each is for.
        for item in wanted:
            raw = fetched.get(item.uid)
            if raw is None:
                # Left out: a file a crash left is its copy, whether or not it has left the
                # server, so that no such file stays unrecorded once the item has ended.
                found = self._from_file(here, item)
                if found is not None:
                    outcomes[item.id] = found
                elif item.uid in still_there:
                    outcomes[item.id] = _Outcome(ItemState.FAILED, still_there[item.uid])
                else:
                    outcomes[item.id] = _Outcome(ItemState.SKIPPED, _GONE)
            elif isinstance(raw, str):
                outcomes[item.id] = _Outcome(ItemState.FAILED, raw)
            else:
                outcomes[item.id] = self._write(here, item, raw, taken)
        here.writer.sync()  # Before any row relies on a name in cur/.
        return outcomes

    def _write(self, here: _Place, item: Item, raw: RawMessage, taken: dict[str, Item]) -> _Outcome:
        """Put a fetched message in the vault, unless a file there holds it already.

        A file written now is read back from the disk and checked at once, before the next
        is written, so the check reads what reached the disk rather than what another reader
        of the file may have brought back into the cache since. A file found there already
        was hashed as it was read, which is its check.

        Args:
            here: The folder.
            item: Its item.
            raw: What the server sent.
            taken: The files the batch has written or found so far, by sha256, with the item
                each is for; this message's is added.

        Returns:
            Its outcome: done, with its file, the row of the copy the vault has, or the item
            whose file the batch wrote with its bytes; or failed.

        Raises:
            VaultGone: If the vault's directory is gone.
            OSError: If the vault can't be written at all.
        """
        digest = hashlib.sha256(raw.data).hexdigest()
        copy = self._same_bytes(here.vault_folder, digest, item.uidvalidity)
        if copy is not None:
            return _Outcome(ItemState.DONE, message=copy, server_sha256=digest)
        conflict = _conflict(self.db, self.job.account, here.vault_folder.id, item, digest)
        if conflict is not None:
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
            taken.setdefault(digest, item)
            return _Outcome(
                ItemState.DONE,
                written=found,
                message_id=message_id,
                rfc822_size=raw.size,
                server_sha256=digest,
            )
        held = self._held(here, item, digest, taken)
        if held is not None:
            return held
        name = message_file_name(item.uidvalidity, item.uid, raw.flags)
        try:
            file = here.writer.write(name, raw.data, digest)
        except WriteConflict as error:
            return _Outcome(ItemState.FAILED, str(error))
        except OSError as error:
            self._stop_if_vault_wide(error)
            return _Outcome(ItemState.FAILED, f"its file can't be written: {_why(error)}")
        here.claimed.add(file.name)
        if file.new:
            try:
                here.writer.verify(file)
            except VerificationError as error:
                logger.error("UID %d of %s: %s", item.uid, safe_line(here.folder), error)
                return _Outcome(ItemState.FAILED, str(error))
            except OSError as error:
                self._stop_if_vault_wide(error)
                return _Outcome(ItemState.FAILED, f"its file can't be read back: {_why(error)}")
        taken.setdefault(digest, item)
        return _Outcome(
            ItemState.DONE,
            written=file,
            message_id=message_id,
            rfc822_size=raw.size,
            server_sha256=digest,
        )

    def _from_file(self, here: _Place, item: Item) -> _Outcome | None:
        """Record a message that can't be fetched from the file an interrupted run wrote for it.

        A crash between a batch's files reaching ``cur/`` and their rows being written leaves
        files that only their names tie to their messages. When such a message has left the
        server, been renumbered, or is left out of the fetch's reply, its file is the copy; it
        is read again for its sha256, and isn't compared with the server's bytes.

        Args:
            here: The folder.
            item: The item, which can't be fetched: gone from the server, renumbered, or left
                out of the reply.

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
        conflict = _conflict(self.db, self.job.account, here.vault_folder.id, item, written.sha256)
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

    def _held(
        self, here: _Place, item: Item, digest: str, taken: dict[str, Item]
    ) -> _Outcome | None:
        """Find a file of the account that holds a fetched message's bytes, to link it to.

        Bytes already anywhere in the account's vault count as archived (#90): in another
        folder, as after another client moved or copied the message, or under another UID of
        this one. Proof is the sha256 of the bytes, never a Message-ID or a size. That file is
        neither written again nor renamed: the item is done with its row, which links the
        message's folder, UIDVALIDITY and UID to it, as :class:`_Archived` and state read the
        journal. Another account's files never count, nor does a row whose file rebuild-index
        found missing; and on Gmail, a row with another X-GM-MSGID is another message's copy,
        with labels of its own (D2). A file the batch wrote for an earlier message counts too,
        once its row is recorded.

        A file a crash left under the message's own name comes first, and is recorded as it is.
        A row of its own whose file went missing doesn't: the message is linked like any other
        copy, and that row stays marked missing (D2, #100).

        Args:
            here: The folder.
            item: Its item.
            digest: The fetched bytes' sha256.
            taken: The files the batch has written or found so far, by sha256, with the item
                each is for.

        Returns:
            Its outcome, done and linked to that file; or None, for a file of its own.
        """
        if here.writer.existing(f"{item.uidvalidity}-{item.uid}") is not None:
            return None
        row = self.db.execute(
            _HELD, (self.job.account, digest, item.gm_msgid, item.gm_msgid)
        ).fetchone()
        twin = taken.get(digest)
        if twin is not None and None not in (twin.gm_msgid, item.gm_msgid):
            twin = twin if twin.gm_msgid == item.gm_msgid else None  # Else another's (D2).
        if row is not None:
            return _Outcome(ItemState.DONE, message=row[0], linked=True, server_sha256=digest)
        if twin is not None:
            return _Outcome(ItemState.DONE, twin=twin.id, server_sha256=digest)
        return None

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
        self._splitting = True  # The server sends again, so a refusal is split again.
        wanted = set(uids)
        return {raw.uid: raw for raw in replies if raw.uid in wanted}

    def _still_there(self, here: _Place, uids: list[int]) -> dict[int, str]:
        """Find out which of the messages a fetch left out the folder still holds.

        The folder's UIDs are searched for once a run, with ``UID SEARCH ALL``. Only what that
        search didn't find is trusted later in the run: such a UID has left, since a server
        never gives a new message a UID it has used. One it did find may have left since, so
        it is asked about again, alone, with ``UID SEARCH UID``, before it fails.

        Args:
            here: The folder.
            uids: The UIDs left out.

        Returns:
            Each UID not shown to have left the server, mapped to why it failed. Unknown never
            counts as gone.

        Raises:
            ImapConnectionError: If the connection is lost.
        """
        listed = uids
        if here.on_server is None:
            try:
                here.on_server = frozenset(self.session.search_all_uids())
            except ImapCommandError as error:
                self._unknown(here, uids, error)
                return dict.fromkeys(uids, _UNKNOWN)
            listed = [uid for uid in uids if uid in here.on_server]
        else:
            listed = [uid for uid in uids if uid in here.on_server]
            if listed:
                try:
                    still = frozenset(self.session.search_uids(listed))
                except ImapCommandError as error:
                    self._unknown(here, listed, error)
                    return dict.fromkeys(listed, _UNKNOWN)
                here.on_server -= frozenset(listed) - still
                listed = [uid for uid in listed if uid in still]
        return dict.fromkeys(listed, _LEFT_OUT)

    def _unknown(self, here: _Place, uids: list[int], error: ImapCommandError) -> None:
        """Log that the server couldn't say whether some messages are still in a folder.

        Args:
            here: The folder.
            uids: The messages' UIDs.
            error: The server's refusal.
        """
        logger.warning(
            "couldn't tell whether %s of %s %s still there: %s",
            _messages(len(uids)),
            safe_line(here.folder),
            "is" if len(uids) == 1 else "are",
            safe_line(str(error)),
        )

    def _record(
        self,
        here: _Place,
        batch: Sequence[Item],
        outcomes: dict[int, _Outcome],
    ) -> None:
        """Record a batch in one transaction: the new vault rows, and every item's end.

        Each item that failed or was skipped is logged with its UID and why, once recorded.

        Args:
            here: The folder.
            batch: The items.
            outcomes: How each ended.

        Raises:
            VaultGone: If ``vault.db`` can't be written because the vault's directory is gone.
            sqlite3.Error: If ``vault.db`` can't be written otherwise.
        """
        now = int(self.clock().timestamp())
        tally: list[tuple[Item, _Outcome]] = []
        recorded: dict[int, _Outcome] = {}
        try:
            with transaction(self.db):
                for item in batch:
                    outcome = outcomes[item.id]
                    if outcome.twin is not None:  # Its twin comes first in the batch.
                        first = recorded[outcome.twin]
                        outcome = (
                            _Outcome(ItemState.FAILED, _TWIN_FAILED)
                            if first.message is None
                            else _Outcome(
                                ItemState.DONE,
                                message=first.message,
                                linked=True,
                                server_sha256=outcome.server_sha256,
                            )
                        )
                    elif outcome.state is ItemState.DONE and outcome.written is not None:
                        outcome = self._store(here.vault_folder, item, outcome, now)
                    elif outcome.message is not None and not outcome.linked:
                        _fill_in(
                            self.db,
                            outcome.message,
                            gm_msgid=item.gm_msgid,
                            rfc822_size=item.size,
                            internal_date=item.internal_date,
                            labels=item.labels,
                            gm_thrid=item.gm_thrid,
                        )
                    # In the vault: done for an archive, or ready for archive & delete's own steps.
                    state = (
                        self.archived_state if outcome.state is ItemState.DONE else outcome.state
                    )
                    self.db.execute(
                        "UPDATE job_items SET state = ?, message = ?, error = ?, server_sha256 = ? "
                        "WHERE id = ?",
                        (state, outcome.message, outcome.reason, outcome.server_sha256, item.id),
                    )
                    recorded[item.id] = outcome
                    tally.append((item, outcome))
                self.db.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (now, self.job.id))
        except sqlite3.Error as error:
            _check_vault(self.vault, error)  # A pulled drive, rather than a broken vault.db.
            raise
        counts = here.counts
        quiet: dict[tuple[ItemState, str], list[int]] = defaultdict(list)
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
            if outcome.reason in _QUIET:
                quiet[(outcome.state, outcome.reason)].append(item.uid)
            elif outcome.reason is not None:
                logger.warning(
                    "UID %d of %s %s: %s",
                    item.uid,
                    safe_line(here.folder),
                    outcome.state,
                    safe_line(outcome.reason),
                )
                self.result.problems.append((here.folder, item.uid, outcome.reason))
        for (state, reason), uids in quiet.items():  # One line for many, as after a reset.
            logger.info(
                "%s of %s, UIDs %s, %s: %s",
                _messages(len(uids)),
                safe_line(here.folder),
                _uid_set(uids),
                state,
                reason,
            )
        self.done += len(batch)

    def _store(self, place: VaultFolder, item: Item, outcome: _Outcome, now: int) -> _Outcome:
        """Record a verified file, as :func:`_store` does.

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
        message, reason = _store(
            self.db,
            self.job.account,
            place.id,
            item,
            written,
            message_id=outcome.message_id,
            rfc822_size=outcome.rfc822_size,
            now=now,
        )
        if message is None:
            return _Outcome(ItemState.FAILED, reason)
        return _Outcome(
            ItemState.DONE, message=message, written=written, server_sha256=outcome.server_sha256
        )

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
        logger.warning(
            "%s of %s, UIDs %s, %s: %s",
            _messages(len(items)),
            safe_line(folder),
            _uid_set(item.uid for item in items),
            state,
            safe_line(reason),
        )
        self.done += len(items)
        self._report(folder)

    def _record_all(self, items: Sequence[Item], state: ItemState, reason: str) -> None:
        """Write the same end for some items.

        Args:
            items: The items.
            state: Their state.
            reason: Why.

        Raises:
            VaultGone: If ``vault.db`` can't be written because the vault's directory is gone.
            sqlite3.Error: If ``vault.db`` can't be written otherwise.
        """
        try:
            with transaction(self.db):
                self.db.executemany(
                    "UPDATE job_items SET state = ?, error = ? WHERE id = ?",
                    [(state, reason, item.id) for item in items],
                )
        except sqlite3.Error as error:
            _check_vault(self.vault, error)
            raise

    def _report(self, folder: str) -> None:
        """Report progress, if anyone is listening.

        Args:
            folder: The folder in hand.
        """
        if self.progress is not None:
            self.progress(
                ArchiveProgress(self.job.id, self.job.account, folder, self.done, self.result.total)
            )


# --- Archive & delete (#14) -------------------------------------------------------------------

#: The kind of an archive & delete job (#14): archive, verify, then take off the server.
ARCHIVE_DELETE = "archive-delete"

#: Where archive & delete puts server copies, by default (``server_delete``, D10): in the
#: server's Trash, where they still count as on the server (D9, invariant 3).
TRASH = "trash"

#: Or expunged for good, by ``UID STORE \\Deleted`` and ``UID EXPUNGE``, as an account may opt in.
EXPUNGE = "expunge"

#: How archive & delete checks a vault copy before deleting its message: the file re-read from
#: the disk and hashed, always.
HASH = "hash"

#: And, with ``--verify refetch``, the message fetched from the server again and compared too.
REFETCH = "refetch"

_NO_COPY = "its vault copy is gone, so it wasn't deleted from the server"
_FILE_MISSING = (
    "rebuild-index found its vault file missing, so it wasn't deleted from the server; run doctor"
)
_FILE_CHANGED = (
    "its vault file doesn't hold the bytes archived any more, so it wasn't deleted from the "
    "server; run doctor"
)
_NOT_SENT = "the server didn't send it to compare with its vault copy, so it wasn't deleted"
_NOT_THE_SERVERS = (
    "the server's copy has other bytes than your vault's, as when a server changes a message "
    "after it was archived, so it wasn't deleted: it stays on the server"
)
_SENT_OTHER = "the server sent other bytes for it when fetched again, so it wasn't deleted"
_LEFT_FOLDER = "it had left the folder before the delete, so nothing was sent for it"
_REMOVED_KEPT = (
    "you removed it from your vault since the job was started, so it is neither saved again nor "
    "deleted: it stays on the server"
)
_UNANSWERED = "the delete step said nothing of it, so it may still be on the server"
_RENUMBERED_KEPT = (
    "its folder was renumbered (a new UIDVALIDITY) since it was picked, so it is archived but "
    "wasn't deleted: its UID may now name another message; sync, then archive & delete again"
)


@dataclass(frozen=True, slots=True)
class DeletePlan:
    """What archive & delete found to do (#14): :func:`start_archive_delete`'s, which journals
    it, or :func:`plan_archive_delete`'s, its dry run, which journals nothing.

    Attributes:
        job: The job to run; None for a dry run, or when there's nothing to delete.
        resumed: Whether the job is an active one resumed, rather than a new one.
        added: How many messages were journaled now.
        pending: How many of the job's items haven't ended; for a dry run, how many messages it
            would take off the server.
        pending_bytes: Their total RFC822.SIZE, as sync cached it: the size on the server.
        matched: How many messages in the header cache the selection matched.
        server_only: Of the messages it would take off the server, how many the vault doesn't
            hold yet: each is archived first.
        in_vault: How many the vault holds already: each copy is checked on the disk first.
        removed: How many it leaves on the server, because the user removed them from the vault
            (#124): they get no copy verified in the job, so they are never deleted.
        server_delete: Where the server copies go: :data:`TRASH` or :data:`EXPUNGE`.
        verify: How each copy is checked: :data:`HASH` or :data:`REFETCH`.
        trash: The Trash folder they go to in trash mode, as sync lists it; else None.
        server: What the header cache knows of the account's folders, as for an archive.
    """

    job: Job | None
    resumed: bool = False
    added: int = 0
    pending: int = 0
    pending_bytes: int = 0
    matched: int = 0
    server_only: int = 0
    in_vault: int = 0
    removed: int = 0
    server_delete: str = TRASH
    verify: str = HASH
    trash: str | None = None
    server: ServerFolders | None = None


@dataclass(slots=True)
class DeleteResult(ArchiveResult):
    """What an archive & delete run did: an archive's counts, and what it took off the server.

    ``archived`` and ``already`` count what the archive steps did; ``deleted``, ``in_trash``,
    ``skipped`` and ``failed`` count how the items ended.

    Attributes:
        server_delete: Where the server copies went: :data:`TRASH` or :data:`EXPUNGE`.
        trash: The Trash folder, in trash mode; else None. Untrusted text (D20).
    """

    server_delete: str = TRASH
    trash: str | None = None

    @property
    def deleted(self) -> int:
        """Messages taken off the server, in every folder."""
        return sum(counts.deleted for counts in self.folders.values())

    @property
    def in_trash(self) -> int:
        """Messages of the Trash folder itself, left there."""
        return sum(counts.in_trash for counts in self.folders.values())


@dataclass(frozen=True, slots=True)
class Removal:
    """What the delete step did to one batch on the server (#14).

    Attributes:
        gone: The UIDs that ``UID SEARCH`` found in the folder before the delete step's command
            and not after it, each with where the server put the message: the Trash
            UIDVALIDITY and UID its ``COPYUID`` named, or None, as in expunge mode or without
            UIDPLUS.
        kept: The UIDs still in the folder after the command, each with why.
        absent: The UIDs ``UID SEARCH`` didn't find in the folder before the command, for which
            nothing was sent.
        refused: Why nothing at all was sent, as when the folder was renumbered since the
            copies were verified; None when the step went ahead.
        unsure: Of ``kept``, the UIDs the ``UID SEARCH`` after the command couldn't answer for,
            so whether they left isn't known: a plain delete (#15) leaves their items for the
            next run to settle, rather than ending them.
    """

    gone: Mapping[int, tuple[int, int] | None] = field(default_factory=dict)
    kept: Mapping[int, str] = field(default_factory=dict)
    absent: frozenset[int] = frozenset()
    refused: str | None = None
    unsure: frozenset[int] = frozenset()


class DeleteStep(Protocol):
    """Archive & delete's server side (#14), which :class:`mail_archive.core.clearing.Remover`
    implements on a writable session.

    It lives apart from this module, which never names a session that can write (D9,
    invariants 1 and 7; ``tests/core/test_read_only_sessions.py``). The run hands it only the
    UIDs of messages whose vault copies it has verified against the disk in this run, in this
    job, under the UIDVALIDITY they were verified under, and journals what it reports.
    """

    def remove(self, folder: str, uidvalidity: int, uids: Sequence[int]) -> Removal:
        """Take messages off the server: ``SELECT``, a check of the UIDVALIDITY, ``UID SEARCH``,
        the command, and ``UID SEARCH`` again to confirm.

        Args:
            folder: The folder, as sync lists it.
            uidvalidity: The UIDVALIDITY the copies were verified under.
            uids: The messages' UIDs.

        Returns:
            What it did.

        Raises:
            ImapConnectionError: If the connection is lost; the items stay verified, and the
                next run tries them again.
        """
        ...

    def written_down(
        self, folder: str, uidvalidity: int, gone: Mapping[int, tuple[int, int] | None]
    ) -> None:
        """Write down in the header cache what left the server: the rows out of the folder's
        list, and in trash mode into Trash's. It may be called again for the same messages,
        after a crash, so it changes nothing the second time.

        Args:
            folder: The folder they left.
            uidvalidity: Its UIDVALIDITY.
            gone: Each UID, with its Trash UIDVALIDITY and UID, where known.
        """
        ...


@dataclass(frozen=True, slots=True)
class JobSummary:
    """A job and its items, for ``mail-archive jobs``.

    Attributes:
        job: The job.
        updated_at: When it last changed, in Unix seconds.
        finished_at: When it finished, or None while it is active.
        items: How many of its items are in each state, by state.
    """

    job: Job
    updated_at: int
    finished_at: int | None
    items: dict[str, int]


def _delete_params(
    folder: str | None,
    after: datetime | None,
    before: datetime | None,
    ids: Collection[int] | None,
    *,
    verify: str,
    server_delete: str,
    trash: str | None,
) -> dict[str, object]:
    """Write an archive & delete selection, and how it deletes, as a job's params.

    Raises:
        ValueError: If ``verify`` or ``server_delete`` isn't one of its words, trash mode has no
            Trash folder, or ``after`` or ``before`` has no time zone.
    """
    if verify not in (HASH, REFETCH):
        raise ValueError(f"verify must be {HASH!r} or {REFETCH!r}, not {verify!r}")
    if server_delete not in (TRASH, EXPUNGE):
        raise ValueError(f"server_delete must be {TRASH!r} or {EXPUNGE!r}, not {server_delete!r}")
    if folder is not None and folder.upper() == "INBOX":
        folder = "INBOX"
    params: dict[str, object] = {
        "folder": folder,
        "after": _seconds(after),
        "before": _seconds(before),
        "verify": verify,
        "server_delete": server_delete,
        "trash": trash if server_delete == TRASH else None,
    }
    if ids is not None:
        params["ids"] = sorted(set(ids))
    return params


def _server_params(host: str, port: int, username: str) -> dict[str, object]:
    """Write the server an archive & delete job's mail is on, as its params record it: the
    host, in lowercase as DNS reads it, the port, since one host may lead to several servers
    (an SSH tunnel or a local bridge on localhost), and the username the account logs in as."""
    return {"host": host.lower(), "port": port, "username": username}


def _elsewhere(job: Job, host: str, port: int, username: str) -> str | None:
    """Say why an archive & delete job can't run on the server its account points to now, if
    it can't: a UID names a message only on the server it was journaled from, so on another a
    delete by UID could take other mail.

    Args:
        job: The job.
        host: The account's host now, from the config file.
        port: Its port now.
        username: The username it logs in as now.

    Returns:
        Why, or None when the job was started at that host and port, under that username.
    """
    now = _server_params(host, port, username)
    if all(job.params.get(key) == value for key, value in now.items()):
        return None
    was_host, was_port, was_username = (job.params.get(key) for key in now)
    started = (
        f"as {was_username} at {was_host} port {was_port}"
        if isinstance(was_host, str) and isinstance(was_port, int) and isinstance(was_username, str)
        else "on a server it doesn't record"
    )
    return (
        f"job {job.id} was started {started}, but account {job.account} now logs in as "
        f"{username} at {host} port {port}, where its UIDs may name other mail, so nothing was "
        f"archived or deleted; point the account back to carry it on, or cancel it with "
        f"mail-archive jobs cancel {job.id}"
    )


@contextmanager
def _no_vault_db() -> Iterator[sqlite3.Connection]:
    """Open an empty ``vault.db`` in memory, for a dry run before any vault exists.

    Yields:
        Its connection.
    """
    # In autocommit mode, as db.connect() opens every database, which migrate() expects.
    connection = sqlite3.connect(":memory:", autocommit=True)
    try:
        migrate(connection, load_migrations(VAULT))
        yield connection
    finally:
        connection.close()


def plan_archive_delete(
    vault_db: sqlite3.Connection | None,
    cache: sqlite3.Connection,
    account: str,
    *,
    folder: str | None = None,
    after: datetime | None = None,
    before: datetime | None = None,
    ids: Collection[int] | None = None,
    verify: str = HASH,
    server_delete: str = TRASH,
    trash: str | None = None,
) -> DeletePlan:
    """Work out what an archive & delete would do, journaling nothing: its dry run (#14).

    It reads the header cache and ``vault.db`` alone, and never the server.

    Args:
        vault_db: ``vault.db``, or None when there's no vault yet, so the vault holds nothing.
        cache: The header cache.
        account: The account id.
        folder: Only this folder, as for :func:`start_archive`.
        after: Only messages whose INTERNALDATE is at or after this.
        before: Only messages whose INTERNALDATE is before this.
        ids: Only these rows of the header cache's ``server_messages``.
        verify: :data:`HASH` or :data:`REFETCH`.
        server_delete: :data:`TRASH` or :data:`EXPUNGE`.
        trash: The Trash folder, in trash mode.

    Returns:
        The plan, with no job: counts by state, and the size on the server.

    Raises:
        ValueError: As :func:`start_archive_delete` says.
    """
    params = _delete_params(
        folder, after, before, ids, verify=verify, server_delete=server_delete, trash=trash
    )
    with _no_vault_db() if vault_db is None else nullcontext(vault_db) as records:
        server = server_folders(records, cache, account)
        archived = _Archived(records, account, server)
        selection = _select(
            cache, account, params, archived, removed_mail(records, account), archived_too=True
        )
    return DeletePlan(
        job=None,
        pending=len(selection.candidates),
        pending_bytes=sum(candidate.size for candidate in selection.candidates),
        matched=selection.matched,
        server_only=len(selection.candidates) - selection.in_vault,
        in_vault=selection.in_vault,
        removed=selection.removed,
        server_delete=server_delete,
        verify=verify,
        trash=params["trash"],  # type: ignore[arg-type]
        server=server,
    )


def start_archive_delete(
    vault: Vault,
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    account: str,
    *,
    host: str,
    port: int,
    username: str,
    folder: str | None = None,
    after: datetime | None = None,
    before: datetime | None = None,
    ids: Collection[int] | None = None,
    verify: str = HASH,
    server_delete: str = TRASH,
    trash: str | None = None,
    clock: Callable[[], datetime] = _now,
) -> DeletePlan:
    """Pick the messages to archive and delete, and journal them before anything is fetched or
    sent (#14; D9, invariant 6).

    The selection is an archive's (:func:`start_archive`), from the header cache, but takes the
    messages in the vault already too: their copies are checked against the server's bytes and
    the disk, then they are deleted as well. Mail the user has removed from the vault is left
    out and left on the server (#124), even when named by id: it is never deleted (D9,
    invariant 1). The job records the host, port and username the account points to, so that
    it never runs at another (:func:`resume_job`). If an active archive & delete job of the
    account has the same selection, verification, deletion, host, port and username, it is
    resumed, and messages that match since join it. Nothing here touches the server: the caller
    has checked it can delete (:func:`mail_archive.core.clearing.why_no_delete`). The caller
    holds :func:`~mail_archive.core.vault.vault_lock`.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        cache: The header cache.
        account: The account id.
        host: The host of the server the account points to, from the config file.
        port: Its port, from the config file.
        username: The username the account logs in as there.
        folder: Only this folder, as for :func:`start_archive`.
        after: Only messages whose INTERNALDATE is at or after this (D18).
        before: Only messages whose INTERNALDATE is before this.
        ids: Only these rows of the header cache's ``server_messages``.
        verify: :data:`HASH`, the file re-read from the disk; or :data:`REFETCH`, that and the
            message fetched again from the server.
        server_delete: :data:`TRASH`, the default, or :data:`EXPUNGE`.
        trash: The Trash folder, as sync lists it, which trash mode needs.
        clock: Tells the time, for the journal.

    Returns:
        The job and what is left in it, or no job when there's nothing to delete.

    Raises:
        ValueError: If ``verify`` or ``server_delete`` isn't one of its words, trash mode has no
            Trash folder, or ``after`` or ``before`` has no time zone.
        VaultGone: If the vault's directory is gone.
        sqlite3.Error: If ``vault.db`` can't be written otherwise.
    """
    if server_delete == TRASH and trash is None:
        raise ValueError("deleting to Trash needs the server's Trash folder")
    params = _delete_params(
        folder, after, before, ids, verify=verify, server_delete=server_delete, trash=trash
    )
    params.update(_server_params(host, port, username))
    now = int(clock().timestamp())
    try:
        return _start_archive_delete(vault_db, cache, account, params, now)
    except sqlite3.Error as error:
        _check_vault(vault, error)
        raise


def _start_archive_delete(
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    account: str,
    params: dict[str, object],
    now: int,
) -> DeletePlan:
    """Do what :func:`start_archive_delete` says, journaling as :func:`_start_archive` does.

    Args:
        vault_db: ``vault.db``.
        cache: The header cache.
        account: The account id.
        params: The selection, and how it deletes.
        now: The time, in Unix seconds.

    Returns:
        The plan.
    """
    with transaction(vault_db):
        server = server_folders(vault_db, cache, account)
        archived = _Archived(vault_db, account, server)
        removed = removed_mail(vault_db, account)
        selection = _select(cache, account, params, archived, removed, archived_too=True)
        idle = DeletePlan(
            job=None,
            matched=selection.matched,
            server_only=len(selection.candidates) - selection.in_vault,
            in_vault=selection.in_vault,
            removed=selection.removed,
            server_delete=str(params["server_delete"]),
            verify=str(params["verify"]),
            trash=None if params["trash"] is None else str(params["trash"]),
            server=server,
        )
        row = vault_db.execute(
            "SELECT id FROM jobs WHERE kind = ? AND account = ? AND params = ? AND state = ? "
            "ORDER BY id DESC LIMIT 1",
            (ARCHIVE_DELETE, account, _canonical(params), JobState.ACTIVE),
        ).fetchone()
        resumed = row is not None
        if row is None:
            if not selection.candidates:
                return idle
            job_id = vault_db.execute(
                "INSERT INTO jobs (kind, account, params, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (ARCHIVE_DELETE, account, _canonical(params), now, now),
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
        _journal(vault_db, job_id, new[:JOURNAL_BATCH])
        if len(new) <= JOURNAL_BATCH:
            return _planned(
                vault_db, job_id, now, idle, resumed=resumed, added=len(new), open_states=_OPEN
            )
    for start in range(JOURNAL_BATCH, len(new), JOURNAL_BATCH):
        with transaction(vault_db):
            _journal(vault_db, job_id, new[start : start + JOURNAL_BATCH])
    with transaction(vault_db):
        return _planned(
            vault_db, job_id, now, idle, resumed=resumed, added=len(new), open_states=_OPEN
        )


def resume_job(
    vault: Vault,
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    job_id: int,
    *,
    host: str,
    port: int,
    username: str,
    clock: Callable[[], datetime] = _now,
) -> ArchivePlan | DeletePlan | PlainDeletePlan:
    """Plan the rest of an active job, for ``mail-archive jobs resume`` and the TUI's banner.

    An archive job is planned again by its own selection (:func:`start_archive`), which rolls
    the account's archive jobs forward first, and journals mail that matches since. An archive &
    delete job carries on with the items it has, which haven't ended, in the mode and with the
    verification it was started with, whatever the account's config says now; but only at the
    host and port it was started at, under the same username, since its UIDs name messages on
    that server alone. Those are names: a server re-targeted behind them is caught by the run
    itself, which deletes only mail whose bytes it fetched (:func:`run_archive_delete`). A plain
    delete job (#15) carries on with its items in the mode it was started in, at the same host,
    port and username, as an archive & delete job does: those whose delete may have been sent
    first, which its run settles from the server. The caller holds
    :func:`~mail_archive.core.vault.vault_lock`.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        cache: The header cache.
        job_id: The job.
        host: The host of the server the job's account points to now, from the config file.
        port: Its port now, from the config file.
        username: The username it logs in as there.
        clock: Tells the time.

    Returns:
        The plan: an :class:`ArchivePlan`, a :class:`DeletePlan` or a :class:`PlainDeletePlan`,
        with no job once nothing is left to do, the job then done.

    Raises:
        KeyError: If there's no such job.
        ValueError: If the job has finished or was cancelled, is of a kind this build can't run,
            or is a delete job started at another host or port, or under another username, than
            the account's now. Nothing is journaled then.
    """
    job = load_job(vault_db, job_id)
    if job.state is not JobState.ACTIVE:
        raise ValueError(f"job {job_id} is {job.state}, so there is nothing to resume")
    params = job.params
    if job.kind == ARCHIVE:
        return start_archive(
            vault,
            vault_db,
            cache,
            job.account,
            folder=_text_or_none(params.get("folder")),
            after=_moment(params.get("after")),
            before=_moment(params.get("before")),
            ids=params.get("ids"),  # type: ignore[arg-type]
            clock=clock,
        )
    if job.kind not in (ARCHIVE_DELETE, PLAIN_DELETE):
        raise ValueError(f"job {job_id} is a {job.kind!r} job, which this build can't run")
    elsewhere = _elsewhere(job, host, port, username)
    if elsewhere is not None:
        raise ValueError(elsewhere)
    if job.kind == PLAIN_DELETE:
        return _resume_plain_delete(vault, vault_db, job, int(clock().timestamp()))
    now = int(clock().timestamp())
    try:
        with transaction(vault_db):
            idle = DeletePlan(
                job=None,
                server_delete=str(params.get("server_delete")),
                verify=str(params.get("verify")),
                trash=_text_or_none(params.get("trash")),
                server=server_folders(vault_db, cache, job.account),
            )
            return _planned(vault_db, job.id, now, idle, resumed=True, added=0, open_states=_OPEN)
    except sqlite3.Error as error:
        _check_vault(vault, error)
        raise


def _text_or_none(value: object) -> str | None:
    """Read a job's param that is text or nothing."""
    return None if value is None else str(value)


def _moment(value: object) -> datetime | None:
    """Read a job's date param, in Unix seconds, back as a time."""
    return None if value is None else datetime.fromtimestamp(int(str(value)), UTC)


def cancel_job(
    vault_db: sqlite3.Connection, job_id: int, *, clock: Callable[[], datetime] = _now
) -> Job:
    """Cancel an active job, for ``mail-archive jobs cancel``: it never runs again.

    Its open items stay as they are, so what it archived stays archived, and what it deleted
    stays recorded; an archive & delete item cancelled before its delete step keeps its server
    copy. The caller holds :func:`~mail_archive.core.vault.vault_lock`, so no run of it is
    under way.

    Args:
        vault_db: ``vault.db``.
        job_id: The job.
        clock: Tells the time.

    Returns:
        The job, cancelled.

    Raises:
        KeyError: If there's no such job.
        ValueError: If it has finished, or was cancelled already.
    """
    now = int(clock().timestamp())
    with transaction(vault_db):
        job = load_job(vault_db, job_id)
        if job.state is not JobState.ACTIVE:
            raise ValueError(f"job {job_id} is {job.state} already")
        vault_db.execute(
            "UPDATE jobs SET state = ?, updated_at = ?, finished_at = ? WHERE id = ?",
            (JobState.CANCELLED, now, now, job_id),
        )
    return load_job(vault_db, job_id)


def job_summaries(vault_db: sqlite3.Connection, *, finished: int = 10) -> list[JobSummary]:
    """List the active jobs, and the latest finished ones, with their items' states.

    Args:
        vault_db: ``vault.db``.
        finished: How many finished or cancelled jobs to list, latest first.

    Returns:
        The jobs, oldest first.
    """
    rows = vault_db.execute(
        "SELECT id, kind, account, params, state, created_at, updated_at, finished_at FROM jobs "
        "WHERE state = ? OR id IN (SELECT id FROM jobs WHERE state != ? ORDER BY id DESC LIMIT ?) "
        "ORDER BY id",
        (JobState.ACTIVE, JobState.ACTIVE, finished),
    ).fetchall()
    return _summaries(vault_db, rows)


def job_summary(vault_db: sqlite3.Connection, job_id: int) -> JobSummary:
    """Summarize one job, whenever it finished: :func:`job_summaries` lists only the latest
    finished ones, which a job just cancelled may not be among, behind newer ones.

    Args:
        vault_db: ``vault.db``.
        job_id: The job.

    Returns:
        The job, with its items' states.

    Raises:
        KeyError: If there's no such job.
    """
    rows = vault_db.execute(
        "SELECT id, kind, account, params, state, created_at, updated_at, finished_at FROM jobs "
        "WHERE id = ?",
        (job_id,),
    ).fetchall()
    if not rows:
        raise KeyError(job_id)
    (summary,) = _summaries(vault_db, rows)
    return summary


def _summaries(vault_db: sqlite3.Connection, rows: Sequence[Sequence[Any]]) -> list[JobSummary]:
    """Summarize some jobs with their items' states.

    Args:
        vault_db: ``vault.db``.
        rows: The jobs' rows of ``jobs``: id, kind, account, params, state, created_at,
            updated_at and finished_at.

    Returns:
        Their summaries, in the rows' order.
    """
    counts: dict[int, dict[str, int]] = defaultdict(dict)
    for job_id, state, count in vault_db.execute(
        "SELECT job_id, state, count(*) FROM job_items "
        "WHERE job_id IN (SELECT value FROM json_each(?)) GROUP BY job_id, state",
        (json.dumps([row[0] for row in rows]),),
    ):
        counts[job_id][state] = count
    return [
        JobSummary(
            Job(row[0], row[1], row[2], json.loads(row[3]), JobState(row[4]), row[5]),
            row[6],
            row[7],
            counts[row[0]],
        )
        for row in rows
    ]


def open_items(vault_db: sqlite3.Connection, job: Job) -> list[Item]:
    """List an archive & delete job's items that haven't ended, by folder and UID.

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
            "labels, gm_thrid FROM job_items WHERE job_id = ? "
            "AND state IN (SELECT value FROM json_each(?)) ORDER BY folder, uid",
            (job.id, json.dumps(_OPEN)),
        )
    ]


def run_archive_delete(
    session: ImapSession,
    vault: Vault,
    vault_db: sqlite3.Connection,
    plan: DeletePlan,
    deleter: DeleteStep,
    *,
    progress: Callable[[ArchiveProgress], object] | None = None,
    cancel: threading.Event | None = None,
    batch_size: int = BATCH_SIZE,
    batch_bytes: int = BATCH_BYTES,
    clock: Callable[[], datetime] = _now,
) -> DeleteResult:
    """Run an archive & delete job: archive, verify, then delete, batch by batch (#14).

    Each folder is opened with ``EXAMINE`` on the read-only session. Items whose UIDVALIDITY
    changed since they were journaled are archived where they can be, and never deleted. Then,
    for each batch of at most ``batch_size`` messages and ``batch_bytes``:

    1. **Archive.** The archive steps of :func:`run_archive`: fetched, written and read back,
       or found in the vault, and recorded, in one transaction: WRITTEN.
    2. **Verify.** Each item's vault copy must hold the bytes the server sent for its message
       in this run: those this run's archive step fetched, or those fetched now, for every
       other item: a message it found in the vault or recorded from a file a crash left,
       without fetching, since a vault row's sha256 alone may be its file's own, as
       rebuild-index records it; and one an earlier run fetched, since the same host, port and
       login may reach another server now. With :data:`REFETCH` every message is fetched
       again. A message fetched again must send the bytes any run recorded for it. Then the
       file is re-read from the disk and hashed (:func:`~mail_archive.core.vault.sha256_on_disk`),
       and must hold them too. One transaction: VERIFIED, with the sha256 of the server's
       bytes; FAILED with why; or SKIPPED, for a message that has left the folder. An item
       VERIFIED by an earlier run is fetched and checked on the disk again all the same, so
       every delete follows a check against the server and the disk in its own run.
    3. **Delete.** Each directory from the vault's down to the copies' ``cur/`` is flushed, once
       a run, since a folder's writer leaves the levels it finds unflushed (#302). Then the
       delete step (:class:`DeleteStep`) takes the verified UIDs off the server
       on its writable session, under the UIDVALIDITY they were verified under, and confirms
       with ``UID SEARCH``. One transaction: DELETED, with where the copy went, for what left
       the folder; FAILED for what the server kept, or every item when the step sent nothing,
       as when the folder was renumbered; SKIPPED for what had left already.
    4. **Write down.** The header cache's rows, through the delete step, then one transaction:
       DONE; in expunge mode, with ``server_gone_at`` set on the message's own vault row, so
       it reads as only copy at once (D9, invariant 3).

    In trash mode, the Trash folder's own messages are archived and verified, then DONE where
    they are. A crash, Ctrl-C or a lost connection leaves the job active, each item where its
    last transaction left it, and the next run carries on from there; an item DELETED by a run
    that died is written down first. A cancel stops between batches, and before a batch's
    delete step: nothing is sent once it is set.

    The sessions aren't checked against the job's host, port and username, since a session
    doesn't know them: the caller opens both from the one account it gave
    :func:`start_archive_delete` or :func:`resume_job`, as ``cli.py`` does. Both on another
    server than the job's, a run deletes only mail whose bytes it fetched there and found in the
    vault; but sessions on two servers could verify a UID on one and delete it on the other.

    Args:
        session: A logged-in, read-only session on the account's server, for the archive and
            verify steps.
        vault: The vault.
        vault_db: ``vault.db``.
        plan: What :func:`start_archive_delete` or :func:`resume_job` found to do.
        deleter: The delete step, on its own writable session.
        progress: Called after each batch, outside any transaction.
        cancel: Set it to stop.
        batch_size: The most messages in a batch.
        batch_bytes: The most bytes in a batch, by RFC822.SIZE.
        clock: Tells the time.

    Returns:
        What the run did.

    Raises:
        TypeError: If ``session`` can write (:func:`~mail_archive.core.imap.refuse_writable`).
        ValueError: If the plan has no job, ``vault.db`` doesn't record it as an active archive
            & delete job, or a batch limit is below 1.
        VaultGone: If the vault's directory is gone.
        OSError: If the vault can't be written at all.
        sqlite3.Error: If ``vault.db`` can't be written otherwise.
    """
    refuse_writable(session, "an archive & delete's archive step")
    if plan.job is None:
        raise ValueError("the plan has no job: there was nothing to delete")
    try:
        current = load_job(vault_db, plan.job.id)
    except KeyError:
        raise ValueError(f"vault.db records no job {plan.job.id}") from None
    if current.kind != ARCHIVE_DELETE or current.state is not JobState.ACTIVE:
        raise ValueError(f"job {plan.job.id} isn't an active archive & delete job")
    if batch_size < 1 or batch_bytes < 1:
        raise ValueError("a batch holds at least one message and one byte")
    run = _DeleteRun(
        session, vault, vault_db, current, progress, cancel, clock, plan.server, deleter
    )
    run.go(batch_size, batch_bytes)
    return run.deletes


@dataclass(frozen=True, slots=True)
class _Row:
    """Where one archive & delete item is, as ``vault.db`` records it now.

    Attributes:
        state: Its state.
        message: Its vault row, once WRITTEN.
        trash: Where its delete put the message: the Trash UIDVALIDITY and UID, where known.
        server_sha256: The sha256 of the bytes the server sent for it in this job, as the run
            that first fetched them recorded it: an earlier run's, maybe, so only a check.
    """

    state: ItemState
    message: int | None
    trash: tuple[int, int] | None
    server_sha256: str | None


class _DeleteRun(_ArchiveRun):
    """One run of an archive & delete job: for each batch, the archive steps, the check of each
    copy against the disk, then the delete step (:func:`run_archive_delete`)."""

    archived_state = ItemState.WRITTEN
    open_states = _OPEN

    def __init__(
        self,
        session: ImapSession,
        vault: Vault,
        vault_db: sqlite3.Connection,
        job: Job,
        progress: Callable[[ArchiveProgress], object] | None,
        cancel: threading.Event | None,
        clock: Callable[[], datetime],
        server: ServerFolders | None,
        deleter: DeleteStep,
    ) -> None:
        """Set up the run, as an archive's, with its delete step."""
        super().__init__(session, vault, vault_db, job, progress, cancel, clock, server)
        self.deleter = deleter
        self.server_delete = str(job.params.get("server_delete"))
        self.verify = str(job.params.get("verify"))
        self.trash = _text_or_none(job.params.get("trash"))
        self.deletes = DeleteResult(
            job.id, job.account, server_delete=self.server_delete, trash=self.trash
        )
        self.result = self.deletes
        self._cur_of: dict[int, Path] = {}  # Each checked item's file's cur/, by item id.
        self._durable: set[Path] = set()  # The cur/ directories flushed down to in this run.
        # The sha256 of the bytes the server sent for each item in this run, by item id: only
        # these stand for the server's message. job_items.server_sha256 may be an earlier run's,
        # from whatever server the account's name, port and login reached then; 0016 lets it be
        # written once, so this run's own are kept here instead.
        self._fetched: dict[int, str] = {}

    def _items(self) -> list[Item]:
        """List the job's items that haven't ended, whatever their step."""
        return open_items(self.db, self.job)

    def _rows(self, items: Sequence[Item]) -> dict[int, _Row]:
        """Read where each item is now.

        Args:
            items: The items.

        Returns:
            Each one's row, by item id.
        """
        return {
            item_id: _Row(
                ItemState(state),
                message,
                None if uidvalidity is None else (uidvalidity, uid),
                server_sha256,
            )
            for item_id, state, message, uidvalidity, uid, server_sha256 in self.db.execute(
                "SELECT id, state, message, trash_uidvalidity, trash_uid, server_sha256 "
                "FROM job_items WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps([item.id for item in items]),),
            )
        }

    def _folder(
        self,
        folder: str,
        delimiter: str | None,
        items: list[Item],
        batch_size: int,
        batch_bytes: int,
    ) -> None:
        """Archive, verify and delete one folder's open items.

        Args:
            folder: The folder.
            delimiter: Its hierarchy delimiter.
            items: Its open items, by UID.
            batch_size: The most messages per batch.
            batch_bytes: The most bytes per batch.

        Raises:
            ImapConnectionError: If a connection is lost.
            VaultGone: If the vault's directory is gone.
            OSError: If the vault can't be written at all.
        """
        counts = self.result.folders.setdefault(folder, FolderCounts())
        rows = self._rows(items)
        deleted = [item for item in items if rows[item.id].state is ItemState.DELETED]
        if deleted:
            # A run that died after its delete step: what it took off is written down first.
            self._written_down(folder, delimiter, deleted, rows, counts)
        rest = [item for item in items if rows[item.id].state is not ItemState.DELETED]
        if not rest:
            return
        opened = self._open_folder(folder, delimiter, rest, counts)
        if opened is None:
            return
        here, select = opened
        stale = [item for item in rest if item.uidvalidity != select.uidvalidity]
        if stale:
            self._stale(here, stale, select.uidvalidity)
        live = [item for item in rest if item.uidvalidity == select.uidvalidity]
        self._splitting = True
        for batch in _batches(live, batch_size, batch_bytes):
            if self._cancelled():
                return
            _check_vault(self.vault)  # A drive pulled since the last batch stops the run here.
            self._delete_batch(here, delimiter, select.uidvalidity, batch)
            self._report(folder)
        logger.info(
            "archive & delete of %s of %s: %d archived now, %d in the vault already, %d deleted, "
            "%d left in Trash, %d skipped, %d failed",
            safe_line(folder),
            self.job.account,
            counts.archived,
            counts.already,
            counts.deleted,
            counts.in_trash,
            counts.skipped,
            counts.failed,
        )

    def _stale(self, here: _Place, items: list[Item], uidvalidity: int) -> None:
        """End the items of a folder renumbered since they were journaled: archived where they
        can be, as an archive's are (:meth:`_renumbered`), and never deleted, since their UIDs
        may now name other messages (D9, invariant 4).

        Args:
            here: The folder.
            items: Its open items under an old UIDVALIDITY.
            uidvalidity: The folder's UIDVALIDITY now.
        """
        rows = self._rows(items)
        pending = [item for item in items if rows[item.id].state is ItemState.PENDING]
        if pending:
            self._renumbered(here, pending, uidvalidity)
            rows = self._rows(items)
        kept = [
            item for item in items if rows[item.id].state in (ItemState.WRITTEN, ItemState.VERIFIED)
        ]
        if kept:
            self._end_all(here.folder, kept, ItemState.SKIPPED, _RENUMBERED_KEPT, here.counts)

    def _delete_batch(
        self, here: _Place, delimiter: str | None, uidvalidity: int, batch: list[Item]
    ) -> None:
        """Take one batch through the steps it hasn't taken yet: archive, verify, delete.

        Args:
            here: The folder.
            delimiter: Its hierarchy delimiter.
            uidvalidity: Its UIDVALIDITY, which every item of the batch has.
            batch: The items.
        """
        rows = self._rows(batch)
        pending = [item for item in batch if rows[item.id].state is ItemState.PENDING]
        if pending:
            # Mail the user has removed from the vault since the job was journaled is neither
            # saved again nor deleted (#124; D9, invariant 1), as an archive job's roll forward
            # skips it.
            removed = removed_mail(self.db, self.job.account)
            left = [item for item in pending if _was_removed(removed, item)]
            if left:
                self._end_all(here.folder, left, ItemState.SKIPPED, _REMOVED_KEPT, here.counts)
                pending = [item for item in pending if not _was_removed(removed, item)]
        if pending:
            outcomes = self._batch(here, pending)
            self._record(here, pending, outcomes)
            self._fetched.update(
                (item_id, outcome.server_sha256)
                for item_id, outcome in outcomes.items()
                if outcome.server_sha256 is not None
            )
            rows = self._rows(batch)
        checking = [
            item for item in batch if rows[item.id].state in (ItemState.WRITTEN, ItemState.VERIFIED)
        ]
        verified = self._verify(here, checking, rows)
        if not verified or self._cancelled():
            return  # Nothing is sent once a cancel is asked for: the copies stay verified.
        if self.server_delete == TRASH and here.folder == self.trash:
            self._left_in_trash(here, verified)
            return
        self._make_durable(verified)
        removal = self.deleter.remove(here.folder, uidvalidity, [item.uid for item in verified])
        gone = self._removed(here, verified, removal)
        if gone:
            self._written_down(here.folder, delimiter, gone, self._rows(gone), here.counts)

    def _verify(self, here: _Place, items: list[Item], rows: dict[int, _Row]) -> list[Item]:
        """Check each item's vault copy against the bytes the server sent for it in this run,
        and against the disk; journal VERIFIED for those that pass, and FAILED, or SKIPPED for
        one that has left the folder, for the rest.

        A vault row's sha256 alone never stands for the server's bytes: rebuild-index records
        each file's own, as a run does for a file a crash left; and an account pointed at
        another server may find other mail there under the same folder, UIDVALIDITY and UID.
        Nor does a sha256 an earlier run recorded: the same host, port and login may reach
        another server now, through a tunnel or a DNS name pointed elsewhere. So each copy must
        hold the sha256 of the bytes the server sent for its message in this run, under its
        UIDVALIDITY: those this run's archive step fetched, or those fetched here, for every
        other item (one the archive step found in the vault or recorded from a file without
        fetching, and one an earlier run fetched), as for every item with :data:`REFETCH`. A
        message fetched here must send the bytes any run recorded for it. The server is asked
        first and the disk read after, so that the disk's check comes as close to the delete as
        it can.

        Args:
            here: The folder.
            items: Its WRITTEN and VERIFIED items.
            rows: Where each item is.

        Returns:
            The items whose copies passed, in this run.

        Raises:
            ImapConnectionError: If the connection is lost.
        """
        if not items:
            return []
        ended: dict[int, tuple[ItemState, str]] = {}
        server = {item.id: self._fetched.get(item.id) for item in items}
        again = [item for item in items if self.verify == REFETCH or server[item.id] is None]
        if again:
            fetched = self._fetch(here.folder, [item.uid for item in again])
            absent = [item.uid for item in again if item.uid not in fetched]
            still_there = self._still_there(here, absent) if absent else {}
            for item in again:
                raw = fetched.get(item.uid)
                if raw is None:
                    ended[item.id] = (
                        (ItemState.FAILED, _NOT_SENT)
                        if item.uid in still_there
                        else (ItemState.SKIPPED, _LEFT_FOLDER)
                    )
                elif isinstance(raw, str):
                    ended[item.id] = (ItemState.FAILED, f"{_NOT_SENT}: {raw}")
                else:
                    digest = hashlib.sha256(raw.data).hexdigest()
                    if {server[item.id], rows[item.id].server_sha256} - {None, digest}:
                        ended[item.id] = (ItemState.FAILED, _SENT_OTHER)
                    server[item.id] = self._fetched[item.id] = digest
        messages = sorted({row.message for row in rows.values() if row.message is not None})
        files = {
            row_id: (path, name, digest, missing)
            for row_id, path, name, digest, missing in self.db.execute(
                "SELECT m.id, f.path, m.file_name, m.sha256, m.missing_since FROM messages m "
                "JOIN folders f ON f.id = m.folder_id "
                "WHERE m.account = ? AND m.id IN (SELECT value FROM json_each(?))",
                (self.job.account, json.dumps(messages)),
            )
        }
        for item in items:
            if item.id in ended:
                continue
            message = rows[item.id].message
            found = None if message is None else files.get(message)
            if found is None:
                ended[item.id] = (ItemState.FAILED, _NO_COPY)
                continue
            path, name, digest, missing = found
            if missing is not None:
                ended[item.id] = (ItemState.FAILED, _FILE_MISSING)
                continue
            if server[item.id] != digest:
                ended[item.id] = (ItemState.FAILED, _NOT_THE_SERVERS)
                continue
            cur = self.vault.maildir / self.job.account / path / "cur"
            self._cur_of[item.id] = cur
            try:
                on_disk = sha256_on_disk(cur / name)
            except OSError as error:
                self._stop_if_vault_wide(error)
                ended[item.id] = (
                    ItemState.FAILED,
                    f"its vault file can't be read: {_why(error)}, so it wasn't deleted",
                )
                continue
            if on_disk != digest:
                ended[item.id] = (ItemState.FAILED, _FILE_CHANGED)
        passed = [item for item in items if item.id not in ended]
        newly = [item for item in passed if rows[item.id].state is ItemState.WRITTEN]
        self._journal_ends(
            here,
            [(item, *ended[item.id]) for item in items if item.id in ended],
            moved=[(item, ItemState.VERIFIED) for item in newly],
            server={item.id: str(server[item.id]) for item in newly},
        )
        return passed

    def _make_durable(self, items: Sequence[Item]) -> None:
        """Flush every directory from the vault's own down to each item's ``cur/``, once a run,
        before the server's copy goes.

        A folder's writer flushes the name of each directory it makes, but not of one it finds,
        which an earlier run may have made and died before flushing (#302): harmless while the
        server holds the mail, as for an archive, but not once a delete takes it off. Flushing
        each directory on the way down puts every level's name, and each file's in ``cur/``,
        on the disk, so a power cut after the delete can't take a copy's directory with it.

        Args:
            items: The items about to be deleted, each with its file checked in this run.

        Raises:
            VaultGone: If the vault's directory is gone.
            OSError: If a directory can't be flushed; nothing is then deleted, and the job
                stays active.
        """
        for cur in sorted({self._cur_of[item.id] for item in items} - self._durable):
            levels = [cur]
            for parent in cur.parents:
                levels.append(parent)
                if parent == self.vault.root:
                    break
            try:
                for directory in levels:
                    fsync_directory(directory)
            except OSError as error:
                self._stop_if_vault_wide(error)
                raise
            self._durable.add(cur)

    def _removed(self, here: _Place, items: list[Item], removal: Removal) -> list[Item]:
        """Journal what the delete step did: DELETED for what left the folder, with where it
        went; FAILED for what the server kept, or for every item when it sent nothing; SKIPPED
        for what had left before.

        Args:
            here: The folder.
            items: The items handed to the step.
            removal: What it did.

        Returns:
            The items now DELETED.
        """
        gone: list[Item] = []
        ended: list[tuple[Item, ItemState, str]] = []
        for item in items:
            if removal.refused is not None:
                ended.append((item, ItemState.FAILED, removal.refused))
            elif item.uid in removal.gone:
                gone.append(item)
            elif item.uid in removal.kept:
                ended.append((item, ItemState.FAILED, removal.kept[item.uid]))
            elif item.uid in removal.absent:
                ended.append((item, ItemState.SKIPPED, _LEFT_FOLDER))
            else:
                ended.append((item, ItemState.FAILED, _UNANSWERED))
        self._journal_ends(
            here,
            ended,
            moved=[(item, ItemState.DELETED) for item in gone],
            trash={item.id: removal.gone[item.uid] for item in gone},
        )
        if gone:
            logger.info(
                "%s of %s, UIDs %s, taken off the server: %s",
                _messages(len(gone)),
                safe_line(here.folder),
                _uid_set(item.uid for item in gone),
                f"moved to {safe_line(self.trash or '')}"
                if self.server_delete == TRASH
                else "expunged",
            )
        return gone

    def _left_in_trash(self, here: _Place, items: list[Item]) -> None:
        """End the Trash folder's own items in trash mode: archived and verified, and left
        where a delete would put them, where they still count as on the server.

        Args:
            here: The folder, which is Trash.
            items: Its verified items.
        """
        self._journal_ends(here, [], moved=[(item, ItemState.DONE) for item in items])
        here.counts.in_trash += len(items)

    def _written_down(
        self,
        folder: str,
        delimiter: str | None,
        items: list[Item],
        rows: dict[int, _Row],
        counts: FolderCounts,
    ) -> None:
        """Write down what the delete step took off the server, then end those items DONE.

        The header cache first, through the delete step, which changes nothing the second time
        after a crash; then one transaction of ``vault.db``: the items DONE, and in expunge mode
        ``server_gone_at`` on each message's own vault row, the one archived from its folder,
        UIDVALIDITY and UID, or on Gmail with its X-GM-MSGID. A row another message's bytes
        linked it to (#90) is left for the next complete sweep, since that message may still be
        on the server.

        Args:
            folder: The folder they left.
            delimiter: Its hierarchy delimiter.
            items: Their DELETED items.
            rows: Where each item is.
            counts: The folder's counts.
        """
        by_validity: dict[int, dict[int, tuple[int, int] | None]] = defaultdict(dict)
        for item in items:
            by_validity[item.uidvalidity][item.uid] = rows[item.id].trash
        for uidvalidity, gone in by_validity.items():
            self.deleter.written_down(folder, uidvalidity, gone)
        now = int(self.clock().timestamp())
        own: list[tuple[int, int, int, int, int, int | None]] = []
        if self.server_delete == EXPUNGE:
            folder_id = find_vault_folder(
                self.db, self.job.account, folder, delimiter, server=self.server
            )
            place = -1 if folder_id is None else folder_id  # -1 names no folder: Gmail's alone.
            own = [
                (now, message, place, item.uidvalidity, item.uid, item.gm_msgid)
                for item in items
                if (message := rows[item.id].message) is not None
            ]
        try:
            with transaction(self.db):
                self.db.executemany(
                    "UPDATE job_items SET state = ? WHERE id = ? AND state = ?",
                    [(ItemState.DONE, item.id, ItemState.DELETED) for item in items],
                )
                self.db.executemany(
                    "UPDATE messages SET server_gone_at = ? WHERE id = ? "
                    "AND server_gone_at IS NULL AND ((folder_id = ? AND uidvalidity = ? "
                    "AND uid = ?) OR (gm_msgid IS NOT NULL AND gm_msgid IS ?))",
                    own,
                )
                self.db.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (now, self.job.id))
        except sqlite3.Error as error:
            _check_vault(self.vault, error)
            raise
        counts.deleted += len(items)

    def _journal_ends(
        self,
        here: _Place,
        ended: Sequence[tuple[Item, ItemState, str]],
        *,
        moved: Sequence[tuple[Item, ItemState]] = (),
        trash: Mapping[int, tuple[int, int] | None] | None = None,
        server: Mapping[int, str] | None = None,
    ) -> None:
        """Journal some items' steps in one transaction, then count and log those that ended.

        Args:
            here: The folder.
            ended: Items that failed or were skipped, each with why.
            moved: Items moved on a step, each with its new state.
            trash: For items moved to DELETED, where each went, where known.
            server: For items moved to VERIFIED, the sha256 of the bytes the server sent for
                each in this job, which its copy holds.
        """
        now = int(self.clock().timestamp())
        trash = trash or {}
        server = server or {}
        try:
            with transaction(self.db):
                self.db.executemany(
                    "UPDATE job_items SET state = ?, error = ? WHERE id = ?",
                    [(state, reason, item.id) for item, state, reason in ended],
                )
                self.db.executemany(
                    "UPDATE job_items SET state = ?, trash_uidvalidity = ?, trash_uid = ?, "
                    "server_sha256 = coalesce(?, server_sha256) WHERE id = ?",
                    [
                        (
                            state,
                            *(trash.get(item.id) or (None, None)),
                            server.get(item.id),
                            item.id,
                        )
                        for item, state in moved
                    ],
                )
                self.db.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (now, self.job.id))
        except sqlite3.Error as error:
            _check_vault(self.vault, error)
            raise
        for item, state, reason in ended:
            if state is ItemState.FAILED:
                here.counts.failed += 1
            else:
                here.counts.skipped += 1
            if reason == _LEFT_FOLDER:
                logger.info("UID %d of %s %s: %s", item.uid, safe_line(here.folder), state, reason)
                continue
            logger.warning(
                "UID %d of %s %s: %s", item.uid, safe_line(here.folder), state, safe_line(reason)
            )
            self.result.problems.append((here.folder, item.uid, reason))

    def _report(self, folder: str) -> None:
        """Report progress: how many of the run's items have ended.

        Args:
            folder: The folder in hand.
        """
        if self.progress is None:
            return
        (left,) = self.db.execute(
            "SELECT count(*) FROM job_items WHERE job_id = ? "
            "AND state IN (SELECT value FROM json_each(?))",
            (self.job.id, json.dumps(_OPEN)),
        ).fetchone()
        done = max(0, self.result.total - left)
        self.progress(
            ArchiveProgress(self.job.id, self.job.account, folder, done, self.result.total)
        )


# --- Plain delete (#15) -----------------------------------------------------------------------

#: The kind of a plain delete's job: Bulk Delete (#15), which takes mail off the server with no
#: vault copy (D9, invariant 1), journaled before any delete is sent, as every multi-message
#: operation is (invariant 6). Its run is :func:`mail_archive.core.clearing.run_plain_delete`.
PLAIN_DELETE = "plain-delete"

#: The states a plain delete's item hasn't ended in: PENDING, its delete maybe sent already
#: (``sent_at``), and DELETED, until it is written down (vault migration 0017).
PLAIN_OPEN = (ItemState.PENDING, ItemState.DELETED)


@dataclass(frozen=True, slots=True)
class PlainItem:
    """One message of a plain delete job, as the journal has it now (#15).

    Attributes:
        id: Its row id.
        folder: The server folder, as sync listed it. Untrusted text (D20).
        delimiter: Its hierarchy delimiter, or None.
        uidvalidity: The folder's UIDVALIDITY when it was journaled.
        uid: Its UID then.
        gm_msgid: Its X-GM-MSGID on Gmail, else None.
        size: Its RFC822.SIZE, as sync cached it.
        internal_date: Its INTERNALDATE, in Unix seconds, or None.
        state: PENDING, or DELETED once ``UID SEARCH`` showed it gone, until written down.
        sent_at: When its delete was about to be sent, in Unix seconds; None before. A message
            whose delete may have been sent may have left the server: a run asks the server
            before anything else, and never takes its absence for another client's delete.
        bin_entry: The vault bin entry keeping a copy of its bytes, or None.
        trash: Where its delete put it, the Trash UIDVALIDITY and UID, once DELETED, where the
            server's ``COPYUID`` named them.
    """

    id: int
    folder: str
    delimiter: str | None
    uidvalidity: int
    uid: int
    gm_msgid: int | None
    size: int
    internal_date: int | None
    state: ItemState
    sent_at: int | None
    bin_entry: int | None
    trash: tuple[int, int] | None


def start_plain_delete(
    vault: Vault,
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    account: str,
    reviewed: Iterable[Reviewed],
    *,
    host: str,
    port: int,
    username: str,
    server_delete: str,
    trash: str | None,
    folder: str | None = None,
    after: datetime | None = None,
    before: datetime | None = None,
    clock: Callable[[], datetime] = _now,
) -> PlainDeletePlan:
    """Journal a plain delete of the messages a review counted, before anything is sent to the
    server (#15; D9, invariants 1 and 6).

    It takes the reviewed rows the last sync still finds under the same folder, UIDVALIDITY and
    UID (:func:`still_selected`), every one, mail in the vault and mail removed from it
    included, since a plain delete needs no copy; never mail a sync brought in since. The job
    records the mode, and the host, port and username the account points to, so that it never
    runs at another (:func:`resume_job`); and the folder and dates picked, for the recovery
    banner and ``mail-archive jobs`` alone. Each start is a job of its own. Nothing here touches
    the server. The caller holds :func:`~mail_archive.core.vault.vault_lock`.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        cache: The header cache.
        account: The account id.
        reviewed: The rows the review counted.
        host: The host of the server the account points to, from the config file.
        port: Its port, from the config file.
        username: The username the account logs in as there.
        server_delete: :data:`TRASH` or :data:`EXPUNGE`.
        trash: The Trash folder, as sync lists it, which trash mode needs.
        folder: The folder picked, if one was; recorded, not selected by.
        after: The first moment picked; recorded, not selected by.
        before: The moment after the last one picked; recorded, not selected by.
        clock: Tells the time, for the journal.

    Returns:
        The job and how many messages it journaled; no job when none of the reviewed rows is
        left.

    Raises:
        ValueError: If ``server_delete`` isn't one of its words, trash mode has no Trash folder,
            or ``after`` or ``before`` has no time zone.
        VaultGone: If the vault's directory is gone.
        sqlite3.Error: If ``vault.db`` can't be written otherwise.
    """
    if server_delete not in (TRASH, EXPUNGE):
        raise ValueError(f"server_delete must be {TRASH!r} or {EXPUNGE!r}, not {server_delete!r}")
    if server_delete == TRASH and trash is None:
        raise ValueError("deleting to Trash needs the server's Trash folder")
    params = _selection(folder, after, before, None)
    params.update(
        server_delete=server_delete,
        trash=trash if server_delete == TRASH else None,
        **_server_params(host, port, username),
    )
    reviewed = list(reviewed)
    ids = still_selected(cache, account, reviewed)
    gone = len({each.row for each in reviewed}) - len(ids)
    candidates = [
        _Candidate(*row)
        for row in cache.execute(
            """SELECT f.name, f.delimiter, m.uidvalidity, m.uid, m.gm_msgid, m.size,
                m.internal_date, m.labels,
                CASE WHEN m.gm_msgid IS NOT NULL THEN coalesce(m.gm_thrid, m.minimal_gm_thrid) END
            FROM server_messages m JOIN folders f ON f.id = m.folder_id
            WHERE m.id IN (SELECT value FROM json_each(?))
            ORDER BY f.name, m.uidvalidity, m.uid""",
            (json.dumps(ids),),
        )
    ]
    idle = PlainDeletePlan(
        0, 0, 0, gone=gone, server_delete=server_delete, trash=_text_or_none(params["trash"])
    )
    if not candidates:
        return idle
    now = int(clock().timestamp())
    try:
        with transaction(vault_db):
            job_id = vault_db.execute(
                "INSERT INTO jobs (kind, account, params, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (PLAIN_DELETE, account, _canonical(params), now, now),
            ).lastrowid
            _journal(vault_db, job_id, candidates[:JOURNAL_BATCH])
        for start in range(JOURNAL_BATCH, len(candidates), JOURNAL_BATCH):
            with transaction(vault_db):
                _journal(vault_db, job_id, candidates[start : start + JOURNAL_BATCH])
        job = load_job(vault_db, job_id)
    except sqlite3.Error as error:
        _check_vault(vault, error)
        raise
    return replace(
        idle,
        messages=len(candidates),
        size=sum(candidate.size for candidate in candidates),
        job=job,
    )


def _resume_plain_delete(
    vault: Vault, vault_db: sqlite3.Connection, job: Job, now: int
) -> PlainDeletePlan:
    """Plan the rest of a plain delete job (:func:`resume_job`): its open items, in the mode it
    was started in; the job done when none is left.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        job: The job, active.
        now: The time, in Unix seconds.

    Returns:
        The plan, with no job once nothing is left to do.
    """
    server_delete = str(job.params.get("server_delete"))
    trash = _text_or_none(job.params.get("trash"))
    try:
        with transaction(vault_db):
            left, size = vault_db.execute(
                "SELECT count(*), coalesce(sum(size), 0) FROM job_items WHERE job_id = ? "
                "AND state IN (SELECT value FROM json_each(?))",
                (job.id, json.dumps(PLAIN_OPEN)),
            ).fetchone()
            vault_db.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (now, job.id))
            if not left:
                vault_db.execute(
                    "UPDATE jobs SET state = ?, finished_at = ? WHERE id = ?",
                    (JobState.DONE, now, job.id),
                )
    except sqlite3.Error as error:
        _check_vault(vault, error)
        raise
    if not left:
        return PlainDeletePlan(0, 0, 0, server_delete=server_delete, trash=trash)
    return PlainDeletePlan(left, size, 0, job=job, server_delete=server_delete, trash=trash)


def plain_items(vault_db: sqlite3.Connection, job: Job) -> list[PlainItem]:
    """List a plain delete job's items that haven't ended, by folder, UIDVALIDITY and UID.

    Args:
        vault_db: ``vault.db``.
        job: The job.

    Returns:
        The items.
    """
    return [
        PlainItem(
            *row[:8],
            ItemState(row[8]),
            row[9],
            row[10],
            None if row[11] is None else (row[11], row[12]),
        )
        for row in vault_db.execute(
            "SELECT id, folder, delimiter, uidvalidity, uid, gm_msgid, size, internal_date, "
            "state, sent_at, bin_entry, trash_uidvalidity, trash_uid FROM job_items "
            "WHERE job_id = ? AND state IN (SELECT value FROM json_each(?)) "
            "ORDER BY folder, uidvalidity, uid",
            (job.id, json.dumps(PLAIN_OPEN)),
        )
    ]


def made_copies(vault_db: sqlite3.Connection, job: Job) -> dict[tuple[str, int, int], int]:
    """Find the vault bin copies a run of a plain delete job made that the journal doesn't link:
    those a kill left between their making and the journal's note of them.

    Each is a ``deleted`` entry, held, of the job's account, made since the job was, whose note
    names the folder, UIDVALIDITY and UID of one of the job's pending items that links none,
    and that no deleted-mail row links.

    Args:
        vault_db: ``vault.db``.
        job: The job.

    Returns:
        Each such entry's id, by the folder, UIDVALIDITY and UID its note names.
    """
    found: dict[tuple[str, int, int], int] = {}
    # CASE, not WHERE, keeps a note that isn't JSON from being read as JSON: SQLite may test the
    # conditions of a WHERE in any order.
    for entry_id, folder, uidvalidity, uid in vault_db.execute(
        """WITH made AS (
            SELECT id,
                CASE WHEN json_valid(note) THEN note ->> 'folder' END AS folder,
                CASE WHEN json_valid(note) THEN note ->> 'uidvalidity' END AS uidvalidity,
                CASE WHEN json_valid(note) THEN note ->> 'uid' END AS uid
            FROM bin
            WHERE reason = 'deleted' AND state = 'held' AND account = ? AND removed_at >= ?
        )
        SELECT made.id, made.folder, made.uidvalidity, made.uid FROM made
        JOIN job_items i ON i.folder = made.folder AND i.uidvalidity = made.uidvalidity
            AND i.uid = made.uid
        WHERE i.job_id = ? AND i.state = 'pending' AND i.bin_entry IS NULL
            AND NOT EXISTS (SELECT 1 FROM deleted_mail d WHERE d.bin_entry = made.id)
            AND NOT EXISTS (SELECT 1 FROM job_items o WHERE o.bin_entry = made.id)
        ORDER BY made.id""",
        (job.account, job.created_at, job.id),
    ):
        found.setdefault((folder, uidvalidity, uid), entry_id)
    return found


def link_copies(
    vault_db: sqlite3.Connection, job: Job, copies: Mapping[int, int], *, now: int
) -> None:
    """Journal the vault bin entries that keep copies of some items' bytes.

    Args:
        vault_db: ``vault.db``.
        job: The job.
        copies: Each item's entry, by item id.
        now: The time, in Unix seconds.
    """
    if not copies:
        return
    with transaction(vault_db):
        vault_db.executemany(
            "UPDATE job_items SET bin_entry = ? WHERE id = ? AND job_id = ? AND bin_entry IS NULL",
            [(entry, item, job.id) for item, entry in copies.items()],
        )
        vault_db.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (now, job.id))


def mark_sent(
    vault_db: sqlite3.Connection,
    job: Job,
    items: Iterable[int],
    copies: Mapping[int, int],
    *,
    now: int,
) -> None:
    """Journal that some items' delete is about to be sent, each with the vault bin entry
    keeping its copy, where one was made: in one transaction, before the delete goes (D9,
    invariant 6). An item marked by an earlier run keeps its first mark.

    Args:
        vault_db: ``vault.db``.
        job: The job.
        items: The items, by id, all pending.
        copies: The entries made for some of them, by item id.
        now: The time, in Unix seconds.
    """
    with transaction(vault_db):
        vault_db.executemany(
            "UPDATE job_items SET bin_entry = ? WHERE id = ? AND job_id = ? AND bin_entry IS NULL",
            [(entry, item, job.id) for item, entry in copies.items()],
        )
        vault_db.executemany(
            "UPDATE job_items SET sent_at = ? WHERE id = ? AND job_id = ? AND state = ? "
            "AND sent_at IS NULL",
            [(now, item, job.id, ItemState.PENDING) for item in items],
        )
        vault_db.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (now, job.id))


def journal_removed(
    vault_db: sqlite3.Connection,
    job: Job,
    *,
    deleted: Mapping[int, tuple[int, int] | None],
    ended: Sequence[tuple[int, ItemState, str]],
    now: int,
) -> None:
    """Journal what a plain delete's step did, in one transaction: DELETED for the items whose
    messages left the server, with where each went where the server named it; FAILED or
    SKIPPED, with why, for the items it ended otherwise.

    Args:
        vault_db: ``vault.db``.
        job: The job.
        deleted: Each item gone, by id, with its Trash UIDVALIDITY and UID, or None.
        ended: Each item ended otherwise: its id, FAILED or SKIPPED, and why.
        now: The time, in Unix seconds.
    """
    with transaction(vault_db):
        vault_db.executemany(
            "UPDATE job_items SET state = ?, trash_uidvalidity = ?, trash_uid = ? "
            "WHERE id = ? AND job_id = ?",
            [
                (ItemState.DELETED, *(where or (None, None)), item, job.id)
                for item, where in deleted.items()
            ],
        )
        vault_db.executemany(
            "UPDATE job_items SET state = ?, error = ? WHERE id = ? AND job_id = ?",
            [(state, reason, item, job.id) for item, state, reason in ended],
        )
        vault_db.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (now, job.id))


def end_written_down(
    vault_db: sqlite3.Connection, job: Job, items: Iterable[int], *, now: int
) -> None:
    """End DELETED items DONE, in the caller's transaction: the one that writes their
    deleted-mail rows, so that neither is written without the other, and a run that dies before
    it commits writes both again, once.

    Args:
        vault_db: ``vault.db``, in a transaction.
        job: The job.
        items: The items, by id.
        now: The time, in Unix seconds.
    """
    vault_db.executemany(
        "UPDATE job_items SET state = ? WHERE id = ? AND job_id = ? AND state = ?",
        [(ItemState.DONE, item, job.id, ItemState.DELETED) for item in items],
    )
    vault_db.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (now, job.id))


def finish_plain_delete(
    vault_db: sqlite3.Connection, job: Job, *, cancelled: bool, now: int
) -> JobState:
    """End a plain delete job's run: done once no item is open, cancelled if asked, else left
    active, as an archive's run ends its job.

    Args:
        vault_db: ``vault.db``.
        job: The job.
        cancelled: Whether the run was asked to stop.
        now: The time, in Unix seconds.

    Returns:
        Where the job is now.
    """
    (left,) = vault_db.execute(
        "SELECT count(*) FROM job_items WHERE job_id = ? "
        "AND state IN (SELECT value FROM json_each(?))",
        (job.id, json.dumps(PLAIN_OPEN)),
    ).fetchone()
    state = JobState.DONE if not left else JobState.CANCELLED if cancelled else JobState.ACTIVE
    if state is not JobState.ACTIVE:
        with transaction(vault_db):
            vault_db.execute(
                "UPDATE jobs SET state = ?, updated_at = ?, finished_at = ? WHERE id = ?",
                (state, now, now, job.id),
            )
    return state


def unsettled(vault_db: sqlite3.Connection, job_id: int) -> int:
    """Count a plain delete job's items whose delete may have been sent, and that no run has
    settled: still pending, with ``sent_at`` set. Each may have left the server.

    Args:
        vault_db: ``vault.db``.
        job_id: The job.

    Returns:
        How many.
    """
    (number,) = vault_db.execute(
        "SELECT count(*) FROM job_items WHERE job_id = ? AND state = ? AND sent_at IS NOT NULL",
        (job_id, ItemState.PENDING),
    ).fetchone()
    return int(number)


def _messages(count: int) -> str:
    """Count messages for a log line.

    Args:
        count: How many.

    Returns:
        ``1 message``, or ``n messages``.
    """
    return f"{count} message" if count == 1 else f"{count} messages"


def _uid_set(uids: Iterable[int]) -> str:
    """Write UIDs as an IMAP sequence set, such as ``1:3,7``, so a long run takes little room.

    Args:
        uids: The UIDs.

    Returns:
        The set, in order.
    """
    runs: list[list[int]] = []
    for uid in sorted(set(uids)):
        if runs and uid == runs[-1][1] + 1:
            runs[-1][1] = uid
        else:
            runs.append([uid, uid])
    return ",".join(str(low) if low == high else f"{low}:{high}" for low, high in runs)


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
