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
confirmed once take what has become the last copy. Nothing changes on a server.

**The bin screen** (``g b``, and in the command palette) shows what the bin holds
(:mod:`~mail_archive.tui.screens.bin`). :func:`read_bin` reads it on a thread worker, taking no
lock and settling nothing, so an entry a crash left mid-move shows as it is, as ``bin list``
shows it. :func:`restore` puts the entry under the cursor back, and :func:`purge` deletes what
is due or the whole bin, each a job of its own on a thread worker, under the vault's lock, after
the screen's confirmation.

**What deletes.** :func:`purge` is the only one here that deletes on purpose, through
:func:`mail_archive.core.bin.purge`. It isn't the only one that deletes: every operation of
``core.bin`` first finishes the moves a crash left mid-move
(:func:`mail_archive.core.bin.recover`), and finishing a purge that was cut short deletes that
entry's file, so :func:`restore` and :func:`remove` can delete as well. The screen refuses
``Enter`` on an entry a crash left mid-move for that reason; #147 is to make the recovery say
what it did. Every delete is below ``.bin/``, through the one call in ``core.bin`` (D9,
invariant 5).

**The purge at startup** (:func:`purge_at_start`) runs on a thread worker once the app has
started. It deletes the vault bin's entries that have waited ``bin_retention_days``, oldest
first, for at most :data:`PURGE_SECONDS`, and leaves the rest for the next start. It takes the
vault's lock only when something is due; while another command holds it, the purge waits for the
next start.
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
        reporter.note(
            f"Removed from your vault: {subject(removal.row.subject)}. {waits}; {shows}"
            f"mail-archive bin restore {entries[0].id} puts it back."
        )


def _remove(backends: Backends, config: Config, removal: Removal) -> list[vault_bin.Entry]:
    """Do what :func:`remove` says, raising what it can expect.

    Returns:
        The entries the files became.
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
        vault_bin.recover(vault, vault_db)
        with attach_vault(cache, vault):
            now = plan_removal(cache, row.kind, row.id, vault.root)
        if now is None or now.files != removal.plan.files or _worse(now, removal.plan):
            raise _Changed
        return [vault_bin.remove(vault, vault_db, file.row) for file in now.files]


def _worse(now: RemovalPlan, asked: RemovalPlan) -> bool:
    """Whether a plan read again would lose more than the one the user confirmed."""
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

    It deletes nothing of its own. :func:`mail_archive.core.bin.restore` first finishes what a
    crash left mid-move, though, and finishing a purge that was cut short deletes that entry's
    file (module docstring); the bin screen refuses ``Enter`` on such an entry, so this is
    reached only when another command left one mid-move since the screen read the bin.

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
        reporter.note(
            f"Back in your vault: {subject(item.subject)}. Entry {entry.id} left the vault bin, "
            f"and its file is at {restored.entry.path} again."
        )


def _restore(backends: Backends, config: Config, entry_id: int) -> vault_bin.Restored:
    """Restore one entry under the vault's lock, as :func:`restore` says.

    Returns:
        What went back.
    """
    vault = open_vault(config.vault, check_mounts=backends.check_mounts)
    with vault_lock(backends.data_dir / LOCK_DIR, vault), closing(vault.open_db()) as vault_db:
        return vault_bin.restore(vault, vault_db, entry_id)


def purge(reporter: Reporter, backends: Backends, config: Config, *, everything: bool) -> None:
    """Delete the vault bin's entries that are due, or every one of them, once confirmed: a
    job's body.

    This is the only thing in the TUI that deletes a vault file, and it deletes only below
    ``.bin/`` (D9, invariant 5), through :func:`mail_archive.core.bin.purge`. Every error it
    can expect becomes a notification that gives the reason.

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
    if report.purged:
        which = (
            "the whole bin"
            if everything
            else f"removed from your vault {count(days, 'day')} ago or more"
        )
        reporter.note(
            f"Purged {count(len(report.purged), 'file')} from the vault bin, "
            f"{size(report.bytes)}: {which}. They are gone for good.{stayed}"
        )
    elif report.left:
        reporter.note(
            f"Nothing was purged: the purge was stopped before its first file.{stayed}", "warning"
        )
    elif not report.failed:
        # Nothing was due: the screen asks only once something is, so the bin has changed since
        # it read it.
        held = (
            "holds nothing a purge can take"
            if everything
            else f"holds nothing that has waited {count(days, 'day')}"
        )
        reporter.note(f"Nothing was purged: the vault bin {held}.")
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
            f"{count(config.bin_retention_days, 'day')} ago or more."
        )
    if report.failed:
        entry, why = report.failed[0]
        reporter.note(
            f"Couldn't purge {count(len(report.failed), 'file')} from the vault bin, such as "
            f"{entry.location}: {why}; mail-archive bin purge names each",
            "warning",
        )
