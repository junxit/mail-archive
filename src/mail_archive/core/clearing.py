"""Archive & delete's server side (#14): verified mail taken off the server, by UID alone.

:func:`mail_archive.core.jobs.run_archive_delete` runs an archive & delete job. It archives and
verifies each batch through the read-only session, then hands the UIDs whose vault copies it has
verified against the disk, in the job, under their UIDVALIDITY, to the :class:`Remover` here,
which takes them off the server on a writable session of its own, opened for the job and used
for nothing else (D6; D9, invariant 1). This module stands apart from ``jobs.py``, which never
names a session that can write (``tests/core/test_read_only_sessions.py``).

**The delete step**, for each batch (:meth:`Remover.remove`):

1. ``SELECT`` the folder read-write, and check that its UIDVALIDITY is still the one the copies
   were verified under; if not, nothing more is sent, and the batch fails (D9, invariant 4).
2. ``UID SEARCH`` the UIDs, so that only the messages there now are named.
3. In trash mode (``server_delete = "trash"``, the default), ``UID MOVE`` them to the Trash
   folder SPECIAL-USE names, or on a server without MOVE, ``UID COPY`` then ``UID STORE
   \\Deleted`` and ``UID EXPUNGE`` of the copied UIDs; in expunge mode, ``UID STORE
   +FLAGS.SILENT (\\Deleted)`` then ``UID EXPUNGE`` of those UIDs. Never a plain ``EXPUNGE``
   (D9, invariant 2): the writable session's wire guard refuses one.
4. ``UID SEARCH`` again: what it no longer finds is what left the folder. A tagged ``OK`` is
   never taken as the answer, since a ``UID MOVE`` naming a message no longer there gets one too.

Then :meth:`Remover.written_down` writes it down in the header cache
(:func:`~mail_archive.core.writes.record_removed`): the rows out of the folder's list and, in
trash mode, into Trash's, so the vault copies read "server copy in Trash" (D9, invariant 3).

**Gmail.** Deleting moves mail from All Mail to ``[Gmail]/Trash``, whatever ``server_delete``
says (D2, :func:`deletes_by`): expunging from All Mail does what the account's Gmail settings
say, which may be to keep the mail, and isn't observed here.

**What the server must offer** (:func:`why_no_delete`): trash mode needs MOVE, or UIDPLUS for
the copy fallback; expunge mode needs UIDPLUS, whose ``UID EXPUNGE`` it sends. Without them, the
command line refuses archive & delete, with the reason, before anything is journaled, and
archiving still works (PLAN §5.6); the TUI's delete actions say the same (#15).

**Bulk Delete (#15)** is a plain delete, which needs no vault copy (D9, invariant 1), and it
goes through the same step, in the account's mode. It is a job of its own kind
(:data:`~mail_archive.core.jobs.PLAIN_DELETE`), journaled before anything is sent (D9,
invariant 6): :func:`~mail_archive.core.jobs.start_plain_delete` journals the messages its
review counted, and :func:`run_plain_delete` takes them off the server batch by batch, keeping
the bytes of cached mail never archived in the vault bin before each delete is sent, and writing
each message down in the deleted-mail bin once ``UID SEARCH`` shows it gone, as ``#``'s plain
delete does. A run that dies or loses its connection leaves the journal saying which deletes may
have been sent; the next run asks the server about those first.

Nothing here imports Textual, and nothing runs on the UI thread (D6). Folder names and server
messages are untrusted text (D20).
"""

import itertools
import json
import logging
import sqlite3
import threading
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

from mail_archive.core.bin import drop_copies, recover
from mail_archive.core.body_cache import BodyCache
from mail_archive.core.db import transaction
from mail_archive.core.imap import (
    NO_UID_EXPUNGE,
    NO_UIDPLUS,
    ImapCommandError,
    ImapConnectionError,
    WritableSession,
)
from mail_archive.core.jobs import (
    BATCH_SIZE,
    EXPUNGE,
    PLAIN_DELETE,
    TRASH,
    ItemState,
    Job,
    JobState,
    PlainDeletePlan,
    PlainItem,
    Removal,
    end_written_down,
    finish_plain_delete,
    journal_removed,
    link_copies,
    load_job,
    made_copies,
    mark_sent,
    plain_items,
    unsettled,
)
from mail_archive.core.state import TRASH as TRASH_USE
from mail_archive.core.text import safe_line
from mail_archive.core.vault import Vault, check_vault_present
from mail_archive.core.writes import (
    ServerCopy,
    copies_at,
    insert_plain_deletes,
    keep_bytes,
    record_removed,
)

logger = logging.getLogger(__name__)


def _now() -> datetime:
    """Tell the time, in UTC."""
    return datetime.now(UTC)


#: Why trash mode can't delete on Gmail when sync lists no Trash folder: there, deleting is
#: always a move to Trash (D2), so ``server_delete`` can't help.
_NO_TRASH_FOLDER = (
    "the server names no Trash folder (SPECIAL-USE \\Trash) that sync lists, so mail can't be "
    "moved there: sync first"
)

#: Why trash mode can't delete on an account whose server names no Trash folder.
NO_TRASH = _NO_TRASH_FOLDER + ', or set server_delete to "expunge" for this account'

#: The capability Gmail's IMAP offers, where deleting is a move to Trash (D2).
_GMAIL = "X-GM-EXT-1"

#: Why a batch's delete sent nothing: the folder was renumbered since its copies were verified.
_RENUMBERED = (
    "its folder was renumbered (a new UIDVALIDITY) between the check of its vault copy and the "
    "delete, so nothing was deleted: its UID may now name another message; sync, then archive "
    "& delete again"
)

#: Why a message the delete named is still in its folder, when the server didn't say.
_KEPT = "the server still has it in the folder after the delete; nothing else was sent for it"

#: What a refused delete may leave, when it flags before it expunges: in expunge mode, and by
#: the copy fallback of a server without MOVE.
MAY_BE_FLAGGED = (
    "; it may be left flagged \\Deleted, so another mail client's expunge or compact could still "
    "remove it: clear that flag there to keep it on the server"
)


def no_trash(capabilities: Collection[str]) -> str:
    """Say why trash mode can't delete when sync lists no Trash folder.

    Args:
        capabilities: What the server offers.

    Returns:
        :data:`NO_TRASH`; on Gmail without its advice, since deleting there is always a move to
        Trash (D2), whatever ``server_delete`` says.
    """
    return _NO_TRASH_FOLDER if _GMAIL in capabilities else NO_TRASH


def overridden_on_gmail(server_delete: str | None, capabilities: Collection[str]) -> bool:
    """Whether an account's ``server_delete = "expunge"`` gives way to Gmail's move to Trash.

    Args:
        server_delete: The account's ``server_delete`` setting, or None for the default.
        capabilities: What the server offers.

    Returns:
        Whether the setting asks to expunge on Gmail, where deleting moves mail to Trash (D2).
    """
    return server_delete == EXPUNGE and _GMAIL in capabilities


def deletes_by(server_delete: str | None, capabilities: Collection[str]) -> str:
    """Work out how archive & delete takes an account's mail off its server.

    Args:
        server_delete: The account's ``server_delete`` setting, or None for the default.
        capabilities: What the server offers.

    Returns:
        :data:`~mail_archive.core.jobs.TRASH` or :data:`~mail_archive.core.jobs.EXPUNGE`: on
        Gmail always TRASH, since deleting there moves mail from All Mail to Trash (D2).
    """
    if _GMAIL in capabilities:
        return TRASH
    return EXPUNGE if server_delete == EXPUNGE else TRASH


def why_no_delete(capabilities: Collection[str], server_delete: str) -> str | None:
    """Say why a server can't take mail off as archive & delete would, if it can't.

    Args:
        capabilities: What the server offers.
        server_delete: How it would: TRASH or EXPUNGE (:func:`deletes_by`).

    Returns:
        Why not, for the user; or None when it can.
    """
    if server_delete == EXPUNGE:
        return None if "UIDPLUS" in capabilities else NO_UID_EXPUNGE
    return None if {"MOVE", "UIDPLUS"} & set(capabilities) else NO_UIDPLUS


def trash_folder(cache: sqlite3.Connection, account: str) -> str | None:
    """Find an account's Trash folder, as SPECIAL-USE names it and sync lists it.

    Args:
        cache: The header cache.
        account: The account id.

    Returns:
        Its name, or None when sync lists none; the first by name, should two claim it.
    """
    row = cache.execute(
        "SELECT name FROM folders WHERE account = ? AND special_use = ? AND listed = 1 "
        "AND selectable = 1 ORDER BY name LIMIT 1",
        (account, TRASH_USE),
    ).fetchone()
    return None if row is None else row[0]


class Remover:
    """Archive & delete's delete step on a writable session
    (:class:`~mail_archive.core.jobs.DeleteStep`).

    The caller opens the session for the job, with ``open_writable_session``, and logs it out
    at the job's end, as each of #9's writes does (D6).
    """

    def __init__(
        self,
        session: WritableSession,
        cache: sqlite3.Connection,
        account: str,
        *,
        server_delete: str,
        trash: str | None,
    ) -> None:
        """Set the step up.

        Args:
            session: A writable session on the account's server.
            cache: The header cache, where what left is written down.
            account: The account id.
            server_delete: TRASH or EXPUNGE, as the job records it.
            trash: The Trash folder, as sync lists it, which trash mode needs.

        Raises:
            ValueError: If ``server_delete`` is neither, or trash mode has no Trash folder.
        """
        if server_delete not in (TRASH, EXPUNGE):
            raise ValueError(f"server_delete must be {TRASH!r} or {EXPUNGE!r}")
        if server_delete == TRASH and trash is None:
            raise ValueError("deleting to Trash needs the server's Trash folder")
        self._session = session
        self._cache = cache
        self._account = account
        self._server_delete = server_delete
        self._trash = trash if server_delete == TRASH else None

    @property
    def trash(self) -> str | None:
        """The Trash folder mail goes to, in trash mode; None in expunge mode."""
        return self._trash

    @property
    def server_delete(self) -> str:
        """How it takes mail off: TRASH or EXPUNGE."""
        return self._server_delete

    def remove(self, folder: str, uidvalidity: int, uids: Sequence[int]) -> Removal:
        """Take verified messages off the server, and confirm it with ``UID SEARCH``.

        Args:
            folder: Their folder, as sync lists it.
            uidvalidity: The UIDVALIDITY their copies were verified under.
            uids: Their UIDs.

        Returns:
            What left the folder, what is still there, and what wasn't there to begin with; or
            why nothing was sent.

        Raises:
            ImapConnectionError: If the connection is lost: the run stops, and the next run
                tries these messages again from where the journal left them.
        """
        capabilities = self._session.capabilities()
        why = why_no_delete(capabilities, self._server_delete)
        if why is not None:
            return Removal(refused=why)
        if self._trash is not None and folder == self._trash:
            return Removal(refused="it is in Trash already, so nothing was moved")
        try:
            opened = self._session.select(folder)
        except ImapCommandError as error:
            return Removal(refused=f"the server won't open its folder to delete it: {error}")
        if opened.uidvalidity != uidvalidity:
            return Removal(refused=_RENUMBERED)
        try:
            there = set(self._session.search_uids(uids))
        except ImapCommandError as error:
            return Removal(refused=f"the server couldn't say whether it is there: {error}")
        absent = frozenset(set(uids) - there)
        if not there:
            return Removal(absent=absent)
        wanted = sorted(there)
        refusal = None
        copied = None
        try:
            if self._trash is not None:
                copied = self._session.move(wanted, self._trash).copied
            else:
                self._session.expunge(wanted)
        except ImapCommandError as error:
            # It may have taken some of them, as a copy fallback cut short can: the search
            # below tells. What it kept may be left flagged, when a UID STORE went through
            # before a refused UID EXPUNGE.
            refusal = f"the server refused the delete: {error}"
            if self._trash is None or "MOVE" not in capabilities:
                refusal += MAY_BE_FLAGGED
        try:
            still = set(self._session.search_uids(wanted))
        except ImapCommandError as error:
            unknown = f"the server couldn't say whether it was deleted: {error}; a sync will tell"
            return Removal(
                kept=dict.fromkeys(wanted, unknown), absent=absent, unsure=frozenset(wanted)
            )
        gone: dict[int, tuple[int, int] | None] = {}
        for uid in wanted:
            if uid in still:
                continue
            new = None if copied is None else copied.uids.get(uid)
            gone[uid] = None if copied is None or new is None else (copied.uidvalidity, new)
        kept = {uid: refusal or _KEPT for uid in wanted if uid in still}
        return Removal(gone=gone, kept=kept, absent=absent)

    def written_down(
        self, folder: str, uidvalidity: int, gone: Mapping[int, tuple[int, int] | None]
    ) -> None:
        """Write down in the header cache what left the server.

        Args:
            folder: The folder it left.
            uidvalidity: Its UIDVALIDITY.
            gone: Each UID, with its Trash UIDVALIDITY and UID, where known.
        """
        record_removed(self._cache, self._account, folder, uidvalidity, gone, trash=self._trash)


# --- Bulk Delete: a plain delete, journaled (#15) ----------------------------------------------

#: Why a plain delete sent nothing for a batch: its folder was renumbered since it was picked.
_RENUMBERED_PLAIN = (
    "its folder was renumbered (a new UIDVALIDITY) since it was picked, so nothing was deleted: "
    "its UID may now name another message; sync, then delete it again"
)

#: Why a message whose delete an earlier run sent can't be settled now.
_SENT_RENUMBERED = (
    "its delete was sent before a run stopped, and its folder has been renumbered (a new "
    "UIDVALIDITY) since, so whether the server took it can't be known: a sync shows it if it is "
    "still on the server"
)

#: Why nothing was sent for a message: it had left its folder before the delete.
_GONE_BEFORE = "it had left the folder before the delete, so nothing was sent for it"


@dataclass(slots=True)
class PlainDeleteResult:
    """What a run of a plain delete job did (Bulk Delete, #15).

    Attributes:
        job: The job's id.
        account: The account id.
        server_delete: Where server copies went: TRASH or EXPUNGE.
        trash: The Trash folder, in trash mode; else None. Untrusted text (D20).
        total: How many of the job's items were open when the run started.
        deleted: How many messages left the server, as ``UID SEARCH`` confirmed, written down.
        in_vault: Of those, how many the vault holds a copy of.
        kept: Of those, how many have a copy of their cached bytes in the vault bin.
        absent: How many had left their folder before the delete, so nothing was sent for them.
        failed: Why the server kept the others, each reason with how many. Untrusted text.
        unsettled: How many may have left the server: their delete was sent, and the server
            hasn't said what it did. The job's next run asks it.
        state: Where the job is now.
        error: Why the run stopped, when its connection was lost; else None.
    """

    job: int
    account: str
    server_delete: str
    trash: str | None
    total: int = 0
    deleted: int = 0
    in_vault: int = 0
    kept: int = 0
    absent: int = 0
    failed: Counter[str] = field(default_factory=Counter)
    unsettled: int = 0
    state: JobState = JobState.ACTIVE
    error: str | None = None


def run_plain_delete(
    remover: Remover,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    plan: PlainDeletePlan,
    *,
    bodies: BodyCache | None,
    progress: Callable[[int, int], object] | None = None,
    cancel: threading.Event | None = None,
    batch_size: int = BATCH_SIZE,
    clock: Callable[[], datetime] = _now,
) -> PlainDeleteResult:
    """Run a plain delete job: Bulk Delete (#15), which needs no vault copy (D9, invariant 1),
    journaled before each delete is sent (invariant 6).

    The job's items go folder by folder, under each UIDVALIDITY, in batches of ``batch_size``.
    For each batch:

    1. **Copies.** The bytes of cached mail that was never archived go into the vault bin,
       flushed (:func:`~mail_archive.core.writes.keep_bytes`), before anything is sent, so that
       an expunge, or a crash after one, can't leave such a message nowhere.
    2. **Journal.** One transaction: each item marked sent (``sent_at``), with its copy.
    3. **Delete.** The delete step (:meth:`Remover.remove`): ``SELECT``, the UIDVALIDITY check,
       ``UID SEARCH``, the ``UID MOVE`` to Trash or ``UID STORE`` and ``UID EXPUNGE`` of those
       UIDs alone (D9, invariant 2), and ``UID SEARCH`` again.
    4. **Journal.** One transaction: DELETED, with where each went, for what left the folder;
       FAILED, with why, for what the server kept, whose copies are dropped; SKIPPED for what
       had left before, with nothing sent.
    5. **Write down.** The header cache (:meth:`Remover.written_down`), then one transaction:
       a deleted-mail row for each message, with its copy; in expunge mode ``server_gone_at``
       on its own vault row, which reads only copy at once (D9, invariant 3); and the items DONE.

    A kill, a crash or a lost connection leaves each item where its last transaction left it.
    The next run carries on: DELETED items are written down first; an item marked sent is asked
    of the server, under its UIDVALIDITY, before anything else is sent: gone, it is DELETED, as
    the delete sent before took it; there still, its delete is sent again. A folder renumbered
    since has nothing sent (D9, invariant 4): an item never sent fails, and one sent before
    fails as unknown, its copy kept. When the server can't say whether a delete it was sent took
    a message, its item stays open for the next run. A copy a kill left unlinked, between its
    making and step 2, is linked rather than made again. A cancel stops between batches.

    Args:
        remover: The delete step, on the job's own writable session, in the job's mode.
        cache: The header cache, with ``vault.db`` attached.
        vault: The vault.
        vault_db: ``vault.db``.
        plan: What :func:`~mail_archive.core.jobs.start_plain_delete` or
            :func:`~mail_archive.core.jobs.resume_job` found to do.
        bodies: The On Demand cache, whose bytes are kept for mail never archived; or None.
        progress: Called after each batch with how many of the run's items it has been through,
            and how many there are.
        cancel: Set it to stop.
        batch_size: The most messages in a batch.
        clock: Tells the time.

    Returns:
        What the run did.

    Raises:
        ValueError: If the plan has no job, ``vault.db`` doesn't record it as an active plain
            delete job, the delete step isn't in the job's mode, or ``batch_size`` is below 1.
        VaultGone: If the vault's directory is gone.
        sqlite3.Error: If ``vault.db`` can't be written.
    """
    if plan.job is None:
        raise ValueError("the plan has no job: there was nothing to delete")
    try:
        job = load_job(vault_db, plan.job.id)
    except KeyError:
        raise ValueError(f"vault.db records no job {plan.job.id}") from None
    if job.kind != PLAIN_DELETE or job.state is not JobState.ACTIVE:
        raise ValueError(f"job {job.id} isn't an active plain delete job")
    if (remover.server_delete, remover.trash) != (
        job.params.get("server_delete"),
        job.params.get("trash"),
    ):
        raise ValueError(f"the delete step isn't in job {job.id}'s mode")
    if batch_size < 1:
        raise ValueError("a batch holds at least one message")
    return _PlainRun(remover, cache, vault, vault_db, job, bodies, progress, cancel, clock).go(
        batch_size
    )


class _PlainRun:
    """One run of a plain delete job (:func:`run_plain_delete`)."""

    def __init__(
        self,
        remover: Remover,
        cache: sqlite3.Connection,
        vault: Vault,
        vault_db: sqlite3.Connection,
        job: Job,
        bodies: BodyCache | None,
        progress: Callable[[int, int], object] | None,
        cancel: threading.Event | None,
        clock: Callable[[], datetime],
    ) -> None:
        """Set the run up."""
        self.remover = remover
        self.cache = cache
        self.vault = vault
        self.db = vault_db
        self.job = job
        self.bodies = bodies
        self.progress = progress
        self.cancel = cancel
        self.clock = clock
        self.result = PlainDeleteResult(job.id, job.account, remover.server_delete, remover.trash)
        self.done = 0

    def _now(self) -> int:
        """The time, in Unix seconds."""
        return int(self.clock().timestamp())

    def _cancelled(self) -> bool:
        """Whether the run was asked to stop."""
        return self.cancel is not None and self.cancel.is_set()

    def go(self, batch_size: int) -> PlainDeleteResult:
        """Run the job until its items have ended, it is cancelled, or the connection is lost.

        Args:
            batch_size: The most messages in a batch.

        Returns:
            What the run did.
        """
        items = plain_items(self.db, self.job)
        self.result.total = len(items)
        try:
            if self._relink(items):
                items = plain_items(self.db, self.job)
            for (folder, uidvalidity), group in itertools.groupby(
                items, key=lambda item: (item.folder, item.uidvalidity)
            ):
                place = list(group)
                deleted = [item for item in place if item.state is ItemState.DELETED]
                if deleted:  # A run that died after its delete step: written down first.
                    self._write_down(folder, uidvalidity, deleted)
                    self._report(len(deleted))
                pending = [item for item in place if item.state is ItemState.PENDING]
                for batch in itertools.batched(pending, batch_size, strict=False):
                    if self._cancelled():
                        break
                    check_vault_present(self.vault.root)
                    self._batch(folder, uidvalidity, list(batch))
                    self._report(len(batch))
                if self._cancelled():
                    break
        except ImapConnectionError as error:
            # Nothing more can be sent. The job stays active, and its next run settles what
            # this one may have deleted from the server.
            self.result.error = str(error)
            self.result.unsettled = unsettled(self.db, self.job.id)
            logger.warning(
                "plain delete job %d of %s stopped: %s",
                self.job.id,
                self.job.account,
                safe_line(str(error)),
            )
            return self.result
        self.result.unsettled = unsettled(self.db, self.job.id)
        self.result.state = finish_plain_delete(
            self.db, self.job, cancelled=self._cancelled(), now=self._now()
        )
        return self.result

    def _report(self, items: int) -> None:
        """Count items gone through, and say so."""
        self.done += items
        if self.progress is not None:
            self.progress(self.done, self.result.total)

    def _relink(self, items: Sequence[PlainItem]) -> bool:
        """Link the vault bin copies a kill left between their making and the journal's note of
        them, so they aren't made again. The bin's recovery runs first, as before any bin
        operation, so a copy a kill cut short is held, if it reads back whole, or cleared.

        Returns:
            Whether any was linked.
        """
        waiting = {
            (item.folder, item.uidvalidity, item.uid): item.id
            for item in items
            if item.state is ItemState.PENDING and item.bin_entry is None
        }
        if not waiting:
            return False
        recover(self.vault, self.db)
        made = made_copies(self.db, self.job)
        copies = {waiting[key]: entry for key, entry in made.items() if key in waiting}
        link_copies(self.db, self.job, copies, now=self._now())
        return bool(copies)

    def _batch(self, folder: str, uidvalidity: int, batch: list[PlainItem]) -> None:
        """Take one batch through the delete: copies, journal, delete step, journal, write down.

        Args:
            folder: The folder.
            uidvalidity: The UIDVALIDITY every item of the batch has.
            batch: Its pending items.

        Raises:
            ImapConnectionError: If the connection is lost: each item is where the journal
                says, for the next run.
        """
        copies = copies_at(
            self.cache, self.job.account, folder, uidvalidity, (i.uid for i in batch)
        )
        wanted = [
            copies[item.uid] for item in batch if item.bin_entry is None and item.uid in copies
        ]
        made = keep_bytes(self.vault, self.db, wanted, self.bodies, now=self.clock())
        entries = {item.id: made[item.uid] for item in batch if item.uid in made}
        earlier = {item.id for item in batch if item.sent_at is not None}
        mark_sent(self.db, self.job, [item.id for item in batch], entries, now=self._now())
        removal = self.remover.remove(folder, uidvalidity, [item.uid for item in batch])
        deleted: dict[int, tuple[int, int] | None] = {}
        ended: list[tuple[int, ItemState, str]] = []
        dropping: list[int | None] = []
        for item in batch:
            entry = item.bin_entry if item.bin_entry is not None else entries.get(item.id)
            if removal.refused is not None:
                if item.id not in earlier:  # Nothing was ever sent for it.
                    why = _RENUMBERED_PLAIN if removal.refused == _RENUMBERED else removal.refused
                    ended.append((item.id, ItemState.FAILED, why))
                    dropping.append(entry)
                elif removal.refused == _RENUMBERED:  # Its UID may name other mail now.
                    ended.append((item.id, ItemState.FAILED, _SENT_RENUMBERED))
                # Else its delete may have gone before: the next run asks again.
            elif item.uid in removal.gone:
                deleted[item.id] = removal.gone[item.uid]
            elif item.uid in removal.unsure:
                continue  # Sent, and unanswered: the next run asks the server.
            elif item.uid in removal.kept:
                ended.append((item.id, ItemState.FAILED, removal.kept[item.uid]))
                dropping.append(entry)
            elif item.uid in removal.absent:
                if item.id in earlier:  # The delete an earlier run sent took it.
                    deleted[item.id] = None
                else:
                    ended.append((item.id, ItemState.SKIPPED, _GONE_BEFORE))
                    dropping.append(entry)
        journal_removed(self.db, self.job, deleted=deleted, ended=ended, now=self._now())
        for _, state, why in ended:
            if state is ItemState.SKIPPED:
                self.result.absent += 1
            else:
                self.result.failed[why] += 1
                logger.warning("a message of %s stays on the server: %s", safe_line(folder), why)
        drop_copies(self.vault, self.db, [entry for entry in dropping if entry is not None])
        if deleted:
            gone = [
                replace(
                    item,
                    state=ItemState.DELETED,
                    trash=deleted[item.id],
                    bin_entry=item.bin_entry or entries.get(item.id),
                )
                for item in batch
                if item.id in deleted
            ]
            self._write_down(folder, uidvalidity, gone, copies)

    def _write_down(
        self,
        folder: str,
        uidvalidity: int,
        items: Sequence[PlainItem],
        copies: Mapping[int, ServerCopy] | None = None,
    ) -> None:
        """Write down the messages that left the server, then end their items DONE.

        The header cache first, which changes nothing the second time after a crash; then one
        transaction of ``vault.db``: a deleted-mail row for each message, with its copy in the
        vault bin; in expunge mode ``server_gone_at`` on its own vault row; and its item DONE.
        A message the deleted-mail bin records already, as another job's run may have written
        it down, gets no second row.

        Args:
            folder: The folder they left.
            uidvalidity: Its UIDVALIDITY.
            items: Their DELETED items.
            copies: Their header cache rows, by UID, when read already.
        """
        uids = [item.uid for item in items]
        if copies is None:
            copies = copies_at(self.cache, self.job.account, folder, uidvalidity, uids)
        self.remover.written_down(folder, uidvalidity, {item.uid: item.trash for item in items})
        recorded = {
            uid
            for (uid,) in self.db.execute(
                "SELECT uid FROM deleted_mail WHERE account = ? AND folder = ? "
                "AND uidvalidity = ? AND uid IN (SELECT value FROM json_each(?))",
                (self.job.account, folder, uidvalidity, json.dumps(uids)),
            )
        }
        writing = [item for item in items if item.uid not in recorded]
        rows = [copies.get(item.uid) or _stand_in(self.job.account, item) for item in writing]
        kept = {item.uid: item.bin_entry for item in writing if item.bin_entry is not None}
        now = self._now()
        with transaction(self.db):
            insert_plain_deletes(
                self.db,
                rows,
                self.remover.trash,
                {item.uid: item.trash for item in writing if item.trash is not None},
                kept,
                now,
            )
            if self.remover.server_delete == EXPUNGE:
                self.db.executemany(
                    "UPDATE messages SET server_gone_at = ? WHERE id = ? "
                    "AND server_gone_at IS NULL",
                    [(now, row.vault_row) for row in rows if row.vault_row is not None],
                )
            end_written_down(self.db, self.job, [item.id for item in items], now=now)
        twins = [item.bin_entry for item in items if item.uid in recorded and item.bin_entry]
        drop_copies(self.vault, self.db, [entry for entry in twins if entry is not None])
        self.result.deleted += len(items)
        self.result.in_vault += sum(1 for row in rows if row.in_vault)
        self.result.kept += len(kept)
        logger.info(
            "%d of %s taken off the server: %s",
            len(items),
            safe_line(folder),
            f"moved to {safe_line(self.remover.trash or '')}" if self.remover.trash else "expunged",
        )


def _stand_in(account: str, item: PlainItem) -> ServerCopy:
    """What a deleted-mail row records of a message whose header cache row is gone, as after a
    folder's reset: what the journal kept of it."""
    return ServerCopy(
        row=0,
        account=account,
        folder=item.folder,
        delimiter=item.delimiter,
        special_use=None,
        uidvalidity=item.uidvalidity,
        uid=item.uid,
        flags=frozenset(),
        labels=None,
        message_id=None,
        identity=None,
        gm_msgid=item.gm_msgid,
        size=item.size,
        internal_date=item.internal_date,
        subject=None,
        from_name=None,
        from_address=None,
    )
