"""The vault bin, from the TUI (#33, #128): "Remove from vault", the bin screen, and the purge
as the app starts.

**Remove from vault** (``R``, from the reader or the list, and in the command palette) takes the
message the reader shows. The app reads what that takes on its data thread
(:func:`~mail_archive.core.removal.plan_removal`): the vault files that hold the message, the
folders each holds it for, and whether it is, or may be, the last copy. It asks
(:mod:`~mail_archive.tui.screens.removal`), and asks again for the last copy, then runs
:func:`remove` as a job on a thread worker (D6). Under the vault's lock, the job first finishes
or undoes the moves to or from the vault bin that a crash or an error cut short
(:func:`mail_archive.core.bin.recover`), then reads the plan again, and moves the files to the
vault bin (:func:`mail_archive.core.bin.remove`) only while it is as confirmed: a sync that took
the server's copy away meanwhile, or the end of another file's removal, can't make a removal
confirmed once take what has become the last copy. Nor does a removal go ahead once its only
server copies have gone to the server's Trash since its question, which didn't say so: it
removes nothing and says to ask again, and the next question says the server empties its Trash
in time (#220). Nothing changes on a server.

A plan that changed because that recovery finished this message's own removal, which a crash had
cut short, is the one case where nothing is left to do and the message is removed all the same:
the note then says so, and names the entries, rather than asking the user to ask again (#147).

**The bin screen** (``g b``, and in the command palette) shows what the bin holds
(:mod:`~mail_archive.tui.screens.bin`). :func:`read_bin` reads it on a thread worker, taking no
lock and settling nothing, so an entry a crash left mid-move shows as it is, as ``bin list``
shows it. :func:`restore` puts the entry under the cursor back, and :func:`purge` deletes what
is due or the whole bin, each a job of its own on a thread worker, under the vault's lock, after
the screen's confirmation.

**What deletes.** :func:`purge` is the only one here that deletes a file of the vault's, through
:func:`mail_archive.core.bin.purge`. It isn't the only one that can: every operation of
``core.bin`` first settles what a crash left mid-move
(:func:`mail_archive.core.bin.recover`), which clears a copy whose writing didn't finish (#9,
#20), so :func:`restore` and :func:`remove` reach that one delete too. What it no longer does is
finish a cut-short purge: that entry is held back while its file is whole, and a purge deletes
it, and says it was held back (#147). Every delete is below ``.bin/``, through the one call in
``core.bin`` (D9, invariant 5).

**The purge at startup** (:func:`purge_at_start`) runs on a thread worker once the app has
started. It deletes the vault bin's entries that have waited ``bin_retention_days``, oldest
first, for at most :data:`PURGE_SECONDS`, and leaves the rest for the next start. It takes the
vault's lock only when something is due; while another command holds it, the purge waits for the
next start.

**A purge that was cut short.** Every purge here settles first what a crash left mid-purge, and
that holds an entry back while its file is whole rather than deleting it
(:func:`mail_archive.core.bin.recover`). Each note says how many files that was, so a purge the
user's last session was cut short in isn't passed over in silence (#147): those a restore or a
removal held back too, since the entry's row says so (#180).
"""

import logging
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from mail_archive.backends import Backends
from mail_archive.config import Config
from mail_archive.core import bin as vault_bin
from mail_archive.core.bin import BinError
from mail_archive.core.db import CACHE, CACHE_FILE, DatabaseError
from mail_archive.core.db import connect as connect_database
from mail_archive.core.listing import Row
from mail_archive.core.removal import Loss, RemovalPlan, plan_removal
from mail_archive.core.state import Place, attach_vault
from mail_archive.core.sync import LOCK_DIR
from mail_archive.core.vault import (
    BIN,
    MARKER,
    VaultBusy,
    VaultError,
    archived_accounts,
    open_vault,
    vault_lock,
)
from mail_archive.tui.text import count, size, subject
from mail_archive.tui.work import Reporter

logger = logging.getLogger(__name__)

#: How long the purge at startup may run, in seconds, before it leaves the rest for next time.
PURGE_SECONDS = 5.0

#: The most entries the bin screen lists, the newest; the rest show as a count (#128). It keeps
#: what the screen reads bounded: each entry's sender and subject come from its file's headers.
MAX_LISTED = 200

#: How a removal that couldn't be done starts to say why.
_CANT = "Can't remove it from your vault:"

#: How a restore that couldn't be done starts to say why.
_CANT_RESTORE = "Can't put it back:"

#: How a purge that couldn't be done starts to say why.
_CANT_PURGE = "Can't purge the vault bin:"

#: What a bin operation says while another mail-archive command holds the vault.
_BUSY = "another mail-archive command is using the vault; try again once it has finished"


@dataclass(frozen=True, slots=True)
class Removal:
    """A removal the user is asked about, then confirms.

    Attributes:
        row: The message, as the list showed it.
        plan: What removing it takes, as read before asking.
        days: How long the vault bin keeps it, from the config.
        account: The name of its account, for the confirmation. Untrusted text (D20).
        bin_key: The key that shows the vault bin, as the help screen writes it, such as
            ``g b``; empty when ``[keys]`` has left the action none.
    """

    row: Row
    plan: RemovalPlan
    days: int
    account: str
    bin_key: str = ""


class _Changed(Exception):
    """What a removal would take, or lose, changed between the question and the job."""


class _Finished(Exception):
    """The job's own removal had been cut short, and the recovery it ran first finished it, so
    the message is in the vault bin with nothing left to move (#147).

    Attributes:
        entries: The entries the recovery finished, in the order the plan held their files.
    """

    def __init__(self, entries: list[vault_bin.Entry]) -> None:
        super().__init__(f"{len(entries)} entries were finished by the recovery")
        self.entries = entries


def refusal(row: Row | None) -> str | None:
    """Say why a row's message can't be removed from the vault, before anything is read.

    Args:
        row: The message the reader shows, or None.

    Returns:
        Why, or None when it may be.
    """
    if row is None:
        return "Nothing to remove: no message is chosen."
    if row.state.place is Place.SERVER_ONLY:
        return "Nothing to remove: it isn't in your vault."
    return None


def remove(reporter: Reporter, backends: Backends, config: Config, removal: Removal) -> None:
    """Move a message's vault files to the vault bin, once confirmed: a job's body.

    Every error it can expect becomes a notification that gives the reason.

    Args:
        reporter: The job's reporter.
        backends: What the run works on.
        config: The run's config.
        removal: What was confirmed.
    """
    try:
        entries = _remove(backends, config, removal)
    except VaultBusy:
        reporter.note(
            "Can't remove it yet: another mail-archive command is using the vault; try again "
            "once it has finished",
            "warning",
        )
    except _Finished as finished:
        # Its own removal was cut short, and the recovery this job ran first finished it: the
        # message is removed, so the note says that, rather than to ask again (#147).
        reporter.note(
            f"Removed from your vault: {subject(removal.row.subject)}. Its removal had been cut "
            f"short, and this finished it. {_waits(finished.entries, removal)}"
        )
    except _Changed:
        reporter.note(
            "Nothing was removed: what removing it takes changed since you were asked, as "
            "after a sync; ask again",
            "warning",
        )
    except (BinError, VaultError) as error:
        reporter.note(f"{_CANT} {error}", "error")
    except OSError as error:
        reporter.note(f"{_CANT} the vault can't be changed: {error.strerror or error}", "error")
    except (DatabaseError, sqlite3.Error) as error:
        reporter.note(f"{_CANT} a database can't be used: {error}", "error")
    else:
        reporter.note(
            f"Removed from your vault: {subject(removal.row.subject)}. {_waits(entries, removal)}"
        )


def _waits(entries: list[vault_bin.Entry], removal: Removal) -> str:
    """Say how long the message waits in the vault bin, and what puts it back.

    Args:
        entries: The entries its files are, at least one.
        removal: The removal, for the retention and the key that shows the bin.

    Returns:
        The sentences, ending in a full stop.
    """
    days = count(removal.days, "day")
    if len(entries) == 1:
        waits = f"It waits in the vault bin for {days}"
    else:  # Each file holds the message: restoring one puts it back (D2).
        ids = [str(entry.id) for entry in entries]
        waits = (
            f"Its {len(entries)} files wait in the vault bin for {days}, as entries "
            f"{', '.join(ids[:-1])} and {ids[-1]}"
        )
    shows = f"{removal.bin_key} shows the vault bin, and " if removal.bin_key else ""
    return f"{waits}; {shows}mail-archive bin restore {entries[0].id} puts it back."


def _remove(backends: Backends, config: Config, removal: Removal) -> list[vault_bin.Entry]:
    """Do what :func:`remove` says, raising what it can expect.

    Returns:
        The entries the files became.

    Raises:
        _Finished: If the recovery finished this message's own cut-short removal, so that its
            files are in the bin and the plan has none left.
        _Changed: If the plan changed any other way.
    """
    row = removal.row
    vault = open_vault(config.vault, check_mounts=backends.check_mounts)
    with (
        closing(connect_database(backends.data_dir / CACHE_FILE, CACHE)) as cache,
        vault_lock(backends.data_dir / LOCK_DIR, vault),
        closing(vault.open_db()) as vault_db,
    ):
        # Settle first what a crash or an error left mid-move, so that the plan is read again
        # with each file where it is: a twin whose removal that finishes keeps nothing.
        settled = vault_bin.recover(vault, vault_db)
        with attach_vault(cache, vault):
            now = plan_removal(cache, row.kind, row.id, vault.root)
        if now is None or now.files != removal.plan.files or _worse(now, removal.plan):
            finished = _finished(vault_db, settled, removal)
            if finished and (now is None or not now.files):
                raise _Finished(finished)
            raise _Changed
        return [vault_bin.remove(vault, vault_db, file.row) for file in now.files]


def _finished(
    vault_db: sqlite3.Connection, settled: list[vault_bin.Entry], removal: Removal
) -> list[vault_bin.Entry]:
    """Pick out the entries of this removal's own files that the recovery finished.

    An entry counts when the recovery found it mid-move into the bin, for a file this removal
    was confirmed to take, and left it waiting there: its row holds the ``messages`` row the
    plan named, so no other entry of the same path can be taken for it, and a removal the
    recovery undid, or a purge it held back, isn't one (#147).

    Args:
        vault_db: ``vault.db``.
        settled: What :func:`mail_archive.core.bin.recover` settled, as it found them.
        removal: The removal, as confirmed.

    Returns:
        The entries, as they wait now, in the order the plan held their files.
    """
    cut_short = {
        each.message_row: each
        for each in settled
        if each.state == vault_bin.MOVING and each.reason is vault_bin.Reason.REMOVED
    }
    finished = []
    for file in removal.plan.files:
        each = cut_short.get(file.row)
        if each is None:
            continue
        waiting = vault_bin.entry(vault_db, each.id)
        if waiting is not None and waiting.state == vault_bin.HELD:
            finished.append(waiting)
    return finished


def _worse(now: RemovalPlan, asked: RemovalPlan) -> bool:
    """Whether a plan read again keeps the job from going ahead on the questions said yes to.

    It does when it takes a second question where the confirmed plan took one, or a second
    question for a worse :class:`~mail_archive.core.removal.Loss`; and when its only server
    copies are in the server's Trash where the confirmed plan's weren't, however many questions
    that one took (#220). A copy in Trash still counts as on the server (D9, invariant 3), so it
    takes one question, but that question says the server empties its Trash in time, and no
    question the user said yes to did: the job removes nothing, and the next question says it.
    """
    if now.in_trash and not asked.in_trash:
        return True
    return now.asks_twice and (not asked.asks_twice or now.loss > asked.loss)


def nothing_to_remove(plan: RemovalPlan | None) -> str | None:
    """Say why a plan removes nothing, if it doesn't.

    Args:
        plan: What removing the message takes, or None when its row is gone.

    Returns:
        Why, or None when it removes something.
    """
    if plan is None:
        return "Nothing to remove: it's gone from the list since it was read."
    if not plan.files:
        return "Nothing to remove: it isn't in your vault."
    return None


def last_copy(removal: Removal) -> tuple[str, str]:
    """Say why a removal is, or may be, of the last copy, for its second confirmation.

    Args:
        removal: The removal, whose plan asks twice.

    Returns:
        The headline, then why.
    """
    loss, account = removal.plan.loss, removal.account
    if loss is Loss.LAST:
        return (
            "This is the last copy of this message.",
            f"No server has it: the last complete sync of {account} found it in no folder.",
        )
    if loss is Loss.RETIRED:
        return (
            "This may be the last copy of this message.",
            f"{account} is retired, so its server isn't checked: the server copy its last sync "
            "saw may be gone.",
        )
    return (
        "This may be the last copy of this message.",
        f"Whether the server still has it isn't known, as until a sync has gone through every "
        f"folder of {account}.",
    )


# --- The bin screen (#128) --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BinItem:
    """One of the vault bin's entries, as the bin screen lists it.

    Attributes:
        entry: The entry, whose ``path`` is untrusted text (D20).
        sender: Its message's ``From``, from the headers of its file in the bin, or None when
            it has none or the file can't be read. Untrusted text (D20).
        subject: Its message's ``Subject``, the same way. Untrusted text (D20).
        purge_after: When it may be purged, in Unix seconds: when it came in, plus the
            retention. Whole seconds, rather than
            :meth:`~mail_archive.core.bin.Entry.purge_after`, so that no ``removed_at`` a
            hand-edited ``vault.db`` holds can raise where the screen draws it.
    """

    entry: vault_bin.Entry
    sender: str | None
    subject: str | None
    purge_after: int


@dataclass(frozen=True, slots=True)
class BinContents:
    """What the vault bin holds, as the bin screen was given it.

    Attributes:
        items: The entries it lists, newest first, at most :data:`MAX_LISTED` of them.
        entries: How many entries the bin holds in all.
        bytes: How many bytes they hold.
        due: How many a purge would delete now, under ``bin_retention_days``, counting those a
            crash left mid-move, which it settles first.
        everything: How many a purge of the whole bin would delete, the same way.
        days: ``bin_retention_days``, how long the bin keeps a file.
        where: The bin's directory, named when it is empty.
    """

    items: tuple[BinItem, ...]
    entries: int
    bytes: int
    due: int
    everything: int
    days: int
    where: Path

    @property
    def more(self) -> int:
        """How many entries it holds beyond the ones it lists."""
        return self.entries - len(self.items)


def read_bin(backends: Backends, config: Config) -> BinContents:
    """Read what the vault bin holds, for the bin screen: a thread worker's body (D6).

    It only reads. No lock is taken, and nothing a crash left mid-move is settled, so such an
    entry is listed as it is, as ``mail-archive bin list`` lists it; the next restore or purge
    settles it. Each listed entry's sender and subject come from its file's headers in the bin.

    Args:
        backends: What the run works on.
        config: The run's config.

    Returns:
        What the bin holds.

    Raises:
        VaultError: If the vault can't be opened.
        BinError: If an entry's path isn't a vault file's.
        OSError: If the vault can't be read.
        DatabaseError: If ``vault.db`` can't be opened or migrated.
        sqlite3.Error: If it can't be read.
    """
    retention = timedelta(days=config.bin_retention_days)
    vault = open_vault(config.vault, check_mounts=backends.check_mounts)
    with closing(vault.open_db()) as vault_db:
        listed = vault_bin.entries(vault_db)
        due = vault_bin.due(vault_db, older_than=retention)
        everything = vault_bin.due(vault_db, older_than=timedelta(0))
        newest = sorted(listed, key=lambda entry: (entry.removed_at, entry.id), reverse=True)
        items = tuple(
            BinItem(
                entry,
                *vault_bin.describe(vault, entry),
                purge_after=entry.removed_at + config.bin_retention_days * 86_400,
            )
            for entry in newest[:MAX_LISTED]
        )
    return BinContents(
        items=items,
        entries=len(listed),
        bytes=sum(entry.size for entry in listed),
        due=due,
        everything=everything,
        days=config.bin_retention_days,
        where=vault.root / BIN,
    )


def restore(reporter: Reporter, backends: Backends, config: Config, item: BinItem) -> None:
    """Put a bin entry's file and record back in the vault, once confirmed: a job's body.

    Every error it can expect becomes a notification that gives the reason, as does a refusal,
    such as the vault holding the message again.

    It deletes nothing of its own, and :func:`mail_archive.core.bin.restore`, which settles
    first what a crash left mid-move, deletes no entry's file either: an entry whose purge was
    cut short is held back and goes back from here, which the note says (#147, module
    docstring).

    Args:
        reporter: The job's reporter.
        backends: What the run works on.
        config: The run's config.
        item: The entry, as the screen listed it.
    """
    entry = item.entry
    try:
        restored = _restore(backends, config, entry.id)
    except VaultBusy:
        reporter.note(f"Can't put it back yet: {_BUSY}", "warning")
    except (BinError, VaultError) as error:
        reporter.note(f"{_CANT_RESTORE} {error}", "error")
    except OSError as error:
        reporter.note(
            f"{_CANT_RESTORE} the vault can't be changed: {error.strerror or error}", "error"
        )
    except (DatabaseError, sqlite3.Error) as error:
        reporter.note(f"{_CANT_RESTORE} a database can't be used: {error}", "error")
    else:
        # Its own purge had been cut short: settling that held its file back, whole, rather
        # than deleting it, so the file this put back is the one that came in (#147), whether
        # this restore settled it or an earlier bin operation did (#180).
        held_back = (
            " Its purge had been cut short; its file was held back, not deleted."
            if restored.held_back
            else ""
        )
        reporter.note(
            f"Back in your vault: {subject(item.subject)}. Entry {entry.id} left the vault bin, "
            f"and its file is at {restored.entry.path} again.{held_back}"
        )


def _restore(backends: Backends, config: Config, entry_id: int) -> vault_bin.Restored:
    """Restore one entry under the vault's lock, as :func:`restore` says.

    Returns:
        What went back.
    """
    vault = open_vault(config.vault, check_mounts=backends.check_mounts)
    with vault_lock(backends.data_dir / LOCK_DIR, vault), closing(vault.open_db()) as vault_db:
        return vault_bin.restore(vault, vault_db, entry_id)


def _held_back(report: vault_bin.PurgeReport) -> str:
    """Say what a purge found of a purge an earlier run was cut short in, if it found any,
    whichever bin operation held its file back (#180).

    A file held back so that was due is purged by this purge too: it is said to be one of the
    files purged, and not also to be held back, so no file is named twice (#149).

    Args:
        report: What the purge did.

    Returns:
        The sentences to add to its note, each beginning with a space, or nothing at all.
    """
    purged = {entry.id for entry in report.purged}
    taken = sum(1 for entry in report.held_back if entry.id in purged)
    kept = len(report.held_back) - taken
    said = ""
    if taken:
        said += (
            f" {taken:,} of the files purged had been left in the bin by a purge that was cut "
            "short."
        )
    if kept:
        said += (
            f" A purge that was cut short had left {count(kept, 'file')} in the bin, held back "
            "whole rather than deleted."
        )
    return said


def purge(reporter: Reporter, backends: Backends, config: Config, *, everything: bool) -> None:
    """Delete the vault bin's entries that are due, or every one of them, once confirmed: a
    job's body.

    This is the only thing in the TUI that deletes a file of the vault's on purpose, and it
    deletes only below ``.bin/`` (D9, invariant 5), through
    :func:`mail_archive.core.bin.purge`; what else can delete is in the module docstring. Every
    error it can expect becomes a notification that gives the reason, and a purge that an
    earlier run was cut short in says so (#147).

    Args:
        reporter: The job's reporter; its job's event asks the purge to start no other entry,
            as the app ends.
        backends: What the run works on.
        config: The run's config.
        everything: Delete every entry, however recently it came in, rather than those that
            have waited ``bin_retention_days``.
    """
    days = 0 if everything else config.bin_retention_days
    try:
        report = _purge(reporter, backends, config, days)
    except VaultBusy:
        reporter.note(f"Nothing was purged: {_BUSY}", "warning")
        return
    except (BinError, VaultError) as error:
        reporter.note(f"{_CANT_PURGE} {error}", "error")
        return
    except OSError as error:
        reporter.note(f"{_CANT_PURGE} the vault can't be read: {error.strerror or error}", "error")
        return
    except (DatabaseError, sqlite3.Error) as error:
        reporter.note(f"{_CANT_PURGE} a database can't be used: {error}", "error")
        return
    # A purge starts no other entry once its job is asked to stop, as ctrl+x and the app's exit
    # ask: what it had reached is deleted, and the rest stay (PurgeReport.left).
    stayed = (
        f" {count(report.left, 'file')} stay, to be purged another time." if report.left else ""
    )
    back = _held_back(report)
    if report.purged:
        which = (
            "the whole bin"
            if everything
            else f"removed from your vault {count(days, 'day')} ago or more"
        )
        reporter.note(
            f"Purged {count(len(report.purged), 'file')} from the vault bin, "
            f"{size(report.bytes)}: {which}. They are gone for good.{stayed}{back}"
        )
    elif report.left:
        reporter.note(
            f"Nothing was purged: the purge was stopped before its first file.{stayed}{back}",
            "warning",
        )
    elif not report.failed:
        # Nothing was due: the screen asks only once something is, so the bin has changed since
        # it read it.
        held = (
            "holds nothing a purge can take"
            if everything
            else f"holds nothing that has waited {count(days, 'day')}"
        )
        reporter.note(f"Nothing was purged: the vault bin {held}.{back}")
    if report.failed:
        entry, why = report.failed[0]
        reporter.note(
            f"Couldn't purge {count(len(report.failed), 'file')} from the vault bin, such as "
            f"{entry.location}: {why}; they stay, to be tried again",
            "warning",
        )


def _purge(
    reporter: Reporter, backends: Backends, config: Config, days: int
) -> vault_bin.PurgeReport:
    """Purge under the vault's lock, as :func:`purge` says.

    Returns:
        What it did.
    """
    vault = open_vault(config.vault, check_mounts=backends.check_mounts)
    with vault_lock(backends.data_dir / LOCK_DIR, vault), closing(vault.open_db()) as vault_db:
        return vault_bin.purge(
            vault, vault_db, older_than=timedelta(days=days), stop=reporter.job.event
        )


def purge_at_start(reporter: Reporter, backends: Backends, config: Config) -> None:
    """Purge the vault bin as the app starts, for at most :data:`PURGE_SECONDS`: a worker's
    body, which says only what it deleted, or what went wrong.

    Args:
        reporter: Where its notes go; its job's event asks it to stop, as the app ends.
        backends: What the run works on.
        config: The run's config.
    """
    root = config.vault
    if not (root / MARKER).is_file() or not (root / BIN).is_dir():
        return  # No vault yet, or nothing has been removed from it.
    retention = timedelta(days=config.bin_retention_days)
    try:
        archived_accounts(root, strict=True, check_mounts=backends.check_mounts)
        vault = open_vault(root, check_mounts=backends.check_mounts)
        with closing(vault.open_db()) as vault_db:
            if not vault_bin.due(vault_db, older_than=retention):
                return
            with vault_lock(backends.data_dir / LOCK_DIR, vault):
                report = vault_bin.purge(
                    vault,
                    vault_db,
                    older_than=retention,
                    deadline=time.monotonic() + PURGE_SECONDS,
                    stop=reporter.job.event,
                )
    except VaultBusy:
        logger.info("The vault bin's purge waits for the next start: the vault is in use")
        return
    except (BinError, VaultError, OSError, DatabaseError, sqlite3.Error) as error:
        reporter.note(f"The vault bin wasn't purged: {error}", "warning")
        return
    if report.purged:
        files = count(len(report.purged), "file")
        reporter.note(
            f"Purged {files} from the vault bin, {size(report.bytes)}: removed from your vault "
            f"{count(config.bin_retention_days, 'day')} ago or more.{_held_back(report)}"
        )
    elif report.held_back:  # Nothing was due: the held-back files wait until they are (#147).
        reporter.note(_held_back(report).lstrip())
    if report.failed:
        entry, why = report.failed[0]
        reporter.note(
            f"Couldn't purge {count(len(report.failed), 'file')} from the vault bin, such as "
            f"{entry.location}: {why}; mail-archive bin purge names each",
            "warning",
        )
