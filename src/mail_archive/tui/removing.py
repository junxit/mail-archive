"""The vault bin, from the TUI (#33, #128, #129): "Remove from vault", the bin screen, and the
purge as the app starts.

**Remove from vault** (``R``, from the reader or the list, and in the command palette) takes the
message the reader shows; or, out of the reader, the list's selection; or, on a conversation,
from its row or the thread view, every message of it (#129), but on a search's, the messages of
it that match alone, which its row stands for (#289). The app reads what that takes on
its data thread (:func:`~mail_archive.core.removal.plan_removals`): the vault files that hold
each message, the folders each holds it for, and whether it is, or may be, the last copy. It
asks once for all of them (:mod:`~mail_archive.tui.screens.removal`), counting what goes and
what it loses, and asks again when any is, or may be, the last copy; mail with nothing in the
vault is passed over, and counted. Then it runs :func:`remove` as a job on a thread worker
(D6). Under the vault's lock, the job first finishes or undoes the moves to or from the vault
bin that a crash or an error cut short (:func:`mail_archive.core.bin.recover`), then reads every
plan again, and moves the files to the vault bin (:func:`mail_archive.core.bin.remove`) only
while each is as confirmed: a sync that took the server's copy away meanwhile, or the end of
another file's removal, can't make a removal confirmed once take what has become the last copy.
Nor does a removal go ahead once a message's only server copies have gone to the server's Trash
since its question, which didn't say so: it removes nothing and says to ask again, and the next
question says the server empties its Trash in time (#220). Nothing changes on a server.

A plan that changed because that recovery finished this removal's own move of a file, which a
crash had cut short, is the one change that goes ahead: that file is in the vault bin already,
so the job moves the rest, and the note says so, naming the entries, rather than asking the
user to ask again (#147).

**One file at a time** (#129). The files go to the vault bin one at a time, each entry kept as
it is made; a job asked to stop, as ``ctrl+x`` and the app's exit ask, starts no other message.
A sync writes the header cache without the vault's lock, so a plan can change while files
move: before each message after the first, the job reads its plan again, the files still to go
counted as leaving, and stops there if it has changed since its question (#300's review). A
removal that stops partway, at a file that can't be moved, at a plan that changed, or as it was
asked to, leaves what went in the vault bin there, and its note names the files removed, with
their entries, where it stopped and why, and the files it didn't try.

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
removal held back too, since the entry's row says so (#180). A purge whose delete can't be
flushed leaves its entry mid-purge too, its file gone (#201): its note says the file was deleted,
that the delete may not last until its directory is flushed, and that the next vault bin
operation finishes the purge. Whichever job's recovery finishes a purge cut short after its
delete, by a crash or by such a flush, says so in its note, naming the entry: a purge, a restore
and a removal (:func:`mail_archive.core.bin.finished_purges`, #284).
"""

import logging
import os
import sqlite3
import threading
import time
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from mail_archive.backends import Backends
from mail_archive.config import Config
from mail_archive.core import bin as vault_bin
from mail_archive.core.bin import BinError
from mail_archive.core.db import CACHE, CACHE_FILE, DatabaseError
from mail_archive.core.db import connect as connect_database
from mail_archive.core.listing import VAULT, Row
from mail_archive.core.removal import Loss, RemovalPlan, VaultFile, plan_removals
from mail_archive.core.state import Place, attach_vault
from mail_archive.core.sync import LOCK_DIR
from mail_archive.core.vault import (
    BIN,
    MARKER,
    Vault,
    VaultBusy,
    VaultError,
    archived_accounts,
    open_vault,
    vault_lock,
)
from mail_archive.tui.text import count, size, subject
from mail_archive.tui.work import Reporter, Severity

logger = logging.getLogger(__name__)

#: How long the purge at startup may run, in seconds, before it leaves the rest for next time.
PURGE_SECONDS = 5.0

#: The most entries the bin screen lists, the newest; the rest show as a count (#128). It keeps
#: what the screen reads bounded: each entry's sender and subject come from its file's headers.
MAX_LISTED = 200

#: How many files a note of a removal that stopped partway names, of those removed and of those
#: not, before it says how many more (#129).
FILES_NAMED = 5

#: How a removal that couldn't be done starts to say why.
_CANT = "Can't remove it from your vault:"

#: How a removal of several messages that couldn't be done starts to say why (#129).
_CANT_MANY = "Can't remove them from your vault:"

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

    @property
    def asks_twice(self) -> bool:
        """Whether removing it takes a second confirmation: it is, or may be, the last copy."""
        return self.plan.asks_twice


@dataclass(frozen=True, slots=True)
class Removals:
    """Several messages the user is asked about at once, then confirms (#129): the list's
    selection, or every message of a conversation; of a search's conversation, its hits alone
    (#289).

    Attributes:
        plans: Each message chosen that has vault files, as ``(kind, id)``, with what removing
            it takes, as read before asking; in the order they were chosen.
        passed_over: How many of the messages chosen have nothing in the vault, or are gone
            from the list since it read them: passed over, and counted.
        days: How long the vault bin keeps them, from the config.
        accounts: Each of their accounts' ids, with its name for the questions. Names are
            untrusted text (D20).
        bin_key: The key that shows the vault bin, as :attr:`Removal.bin_key`.
        conversation: The conversation's row, when they are its messages, or a search's
            conversation's hits (:attr:`Row.hits`); None for a selection.
    """

    plans: tuple[tuple[tuple[int, int], RemovalPlan], ...]
    passed_over: int
    days: int
    accounts: tuple[tuple[str, str], ...] = ()
    bin_key: str = ""
    conversation: Row | None = None

    @property
    def files(self) -> tuple[VaultFile, ...]:
        """Every file their plans take, each once, in their order: a file that holds two of
        them goes once (D2)."""
        unique: dict[int, VaultFile] = {}
        for _, plan in self.plans:
            for file in plan.files:
                unique.setdefault(file.row, file)
        return tuple(unique.values())

    @property
    def folders(self) -> tuple[str, ...]:
        """Every folder their files hold messages for, each once, in their order."""
        return tuple(dict.fromkeys(name for file in self.files for name in file.folders))

    @property
    def asks_twice(self) -> bool:
        """Whether removing them takes a second confirmation: any is, or may be, the last
        copy."""
        return any(plan.asks_twice for _, plan in self.plans)

    def name(self, account: str) -> str:
        """Name one of their accounts, by its id: as :attr:`accounts` names it, else by the id.
        Untrusted text (D20)."""
        return dict(self.accounts).get(account, account)


class _Changed(Exception):
    """What a removal would take, or lose, changed between the question and the job.

    Attributes:
        changed: How many of its messages' plans changed.
        finished: The entries of its own files whose cut-short move the recovery the job ran
            first finished (#147): they wait in the vault bin all the same.
        purges_finished: The entries whose purge, cut short after its delete, that recovery
            finished (#284).
    """

    def __init__(
        self,
        changed: int,
        finished: list[vault_bin.Entry],
        purges_finished: Sequence[vault_bin.Entry] = (),
    ) -> None:
        super().__init__(f"{changed} plans changed")
        self.changed = changed
        self.finished = finished
        self.purges_finished = purges_finished


@dataclass(frozen=True, slots=True)
class _Failed:
    """The file a removal's job stopped at, as its move failed.

    Attributes:
        file: The file.
        why: Why its move failed, as a note says it.
        entry: The vault bin entry its move left, if it left one: its rename may have happened
            before the error, or its record ended too.
        left_vault: Whether the file has left the vault for the vault bin all the same: its
            entry ended, or its file is in the bin and no longer at its path, a move the next
            vault bin operation finishes (:func:`mail_archive.core.bin.recover`); None when
            that can't be told.
    """

    file: VaultFile
    why: str
    entry: vault_bin.Entry | None = None
    left_vault: bool | None = False


@dataclass(slots=True)
class _Done:
    """What a removal's job did, once the plans it read again let it go ahead.

    Attributes:
        removed: Each file in the vault bin, with its entry, in the order the plans hold them:
            those whose cut-short move the recovery finished (#147) first, then those moved.
        finished: How many of them the recovery finished.
        failed: The file whose move the job stopped at, if it stopped at one.
        changed: The files of the message the job stopped before, as its plan, read again just
            before they would move, had changed since its question; empty when it didn't.
        left: The files it didn't try, once it stopped.
        stopped: Whether it stopped because its job was asked to, between messages.
        purges_finished: The entries whose purge, cut short after its delete by a crash or by
            a flush that failed, the recovery the job ran first finished (#284).
    """

    removed: list[tuple[VaultFile, vault_bin.Entry]] = field(default_factory=list)
    finished: int = 0
    failed: _Failed | None = None
    changed: list[VaultFile] = field(default_factory=list)
    left: list[VaultFile] = field(default_factory=list)
    stopped: bool = False
    purges_finished: Sequence[vault_bin.Entry] = ()

    @property
    def partway(self) -> bool:
        """Whether it stopped with something left that it was confirmed to remove."""
        return self.failed is not None or bool(self.changed) or bool(self.left)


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


def remove(
    reporter: Reporter, backends: Backends, config: Config, removal: Removal | Removals
) -> None:
    """Move the vault files of a message, or of several (#129), to the vault bin, once
    confirmed: a job's body.

    Every error it can expect becomes a notification that gives the reason; one that stops it
    partway names what it removed and what it didn't (#129).

    Args:
        reporter: The job's reporter; its job's event asks it to start no other message.
        backends: What the run works on.
        config: The run's config.
        removal: What was confirmed.
    """
    many = isinstance(removal, Removals)
    try:
        done = _remove(backends, config, removal, reporter.job.event)
    except VaultBusy:
        reporter.note(
            f"Can't remove {'them' if many else 'it'} yet: another mail-archive command is using "
            "the vault; try again once it has finished",
            "warning",
        )
    except _Changed as changed:
        finished = _purges_finished(changed.purges_finished)
        reporter.note(_and(_changed(changed, removal), finished), "warning")
    except (BinError, VaultError, OSError, DatabaseError, sqlite3.Error) as error:
        reporter.note(f"{_CANT_MANY if many else _CANT} {_why(error)}", "error")
    else:
        # The recovery its job ran first may have finished purges cut short too (#284).
        said, severity = _said(done, removal)
        reporter.note(_and(said, _purges_finished(done.purges_finished)), severity)


def _why(error: Exception) -> str:
    """Say why a removal, or a file's move to the vault bin, couldn't be done.

    Args:
        error: What was raised.

    Returns:
        Why, as the removal's note says it.
    """
    if isinstance(error, BinError | VaultError):
        return str(error)
    if isinstance(error, OSError):
        return f"the vault can't be changed: {error.strerror or error}"
    if isinstance(error, DatabaseError | sqlite3.Error):
        return f"a database can't be used: {error}"
    # Only the kind in the log: what it says could quote mail (D16).
    logger.warning("A file's move to the vault bin stopped: %s", type(error).__name__)
    return str(error) or type(error).__name__


def _and(said: str, more: str) -> str:
    """Add sentences to a note, after a full stop, which a note that ends in why may lack.

    Args:
        said: The note.
        more: The sentences, each beginning with a space, or nothing.

    Returns:
        The note, with them.
    """
    if not more:
        return said
    return f"{said}{more}" if said.endswith(".") else f"{said}.{more}"


def _changed(changed: _Changed, removal: Removal | Removals) -> str:
    """Say that a removal whose plans changed for the worse removed nothing, and to ask again;
    and what the recovery its job ran first finished of its own, if anything (#147).

    Args:
        changed: What changed.
        removal: The removal, as confirmed.

    Returns:
        The note.
    """
    if isinstance(removal, Removals):
        total = count(len(removal.plans), "message")
        them = "it" if changed.changed == 1 else "them"
        what = f"for {changed.changed:,} of the {total}, what removing {them} takes changed"
    else:
        what = "what removing it takes changed"
    said = f"{what} since you were asked, as after a sync; ask again"
    if not changed.finished:
        return f"Nothing was removed: {said}"
    ids = _ids([entry.id for entry in changed.finished])
    entries = "entry" if len(changed.finished) == 1 else "entries"
    return (
        f"A removal that had been cut short was finished, as {entries} {ids} of the vault bin; "
        f"nothing more was removed: {said}"
    )


def _said(done: _Done, removal: Removal | Removals) -> tuple[str, Severity]:
    """Say what a removal that went ahead did.

    Args:
        done: What it did.
        removal: The removal, as confirmed.

    Returns:
        The note, and how it is shown.
    """
    entries = [entry for _, entry in done.removed]
    if not entries and done.changed:  # Before any file moved; the job checks first, so rare.
        return _changed(_Changed(1, []), removal), "warning"
    if not entries and done.failed is not None:  # It stopped at its first file.
        failed = done.failed
        if isinstance(removal, Removal):
            return f"{_CANT} {failed.why}", "error"
        said = f"{_CANT_MANY} {_failed(failed)}"
        if failed.left_vault is False:
            return f"{said}; nothing was removed.", "error"
        # The file has left the vault all the same, or may have: that isn't said (#300's review).
        others = len(done.left)
        if others == 1:
            said += ". The other file wasn't tried"
        elif others:
            said += f". The other {others:,} files weren't tried"
        return f"{said}.", "error"
    if done.partway:
        return _partway(done, removal), "warning"
    if isinstance(removal, Removal):
        # Its own removal may have been cut short, and the recovery this job ran first finished
        # it: the message is removed, so the note says that, rather than to ask again (#147).
        cut_short = (
            " Its removal had been cut short, and this finished it." if done.finished else ""
        )
        said = f"Removed from your vault: {subject(removal.row.subject)}.{cut_short}"
        return f"{said} {_waits(entries, removal)}", "information"
    said = f"Removed {count(len(removal.plans), 'message')} from your vault."
    if removal.passed_over:
        said += (
            f" {count(removal.passed_over, 'other message')} chosen "
            f"{'wasn' if removal.passed_over == 1 else 'weren'}'t in it."
        )
    if done.finished:
        said += (
            f" {count(done.finished, 'file')} of theirs had been left half-moved by a removal "
            "that was cut short, which this finished."
        )
    return f"{said} {_wait_many(entries, removal, one=len(removal.plans) == 1)}", "information"


def _wait_many(entries: list[vault_bin.Entry], removal: Removals, *, one: bool) -> str:
    """Say how long the files of several messages wait in the vault bin, as which entries, and
    what puts one back (#129).

    Args:
        entries: Their entries, at least one.
        removal: The removal, for the retention and the key that shows the bin.
        one: Whether they are one message's files.

    Returns:
        The sentences, ending in a full stop.
    """
    days = count(removal.days, "day")
    shows = f"{removal.bin_key} shows the vault bin, and " if removal.bin_key else ""
    whose = "Its" if one else "Their"
    if len(entries) == 1:
        return (
            f"{whose} file waits in the vault bin for {days}, as entry {entries[0].id}; {shows}"
            f"mail-archive bin restore {entries[0].id} puts it back."
        )
    return (
        f"{whose} {len(entries):,} files wait in the vault bin for {days}, as entries "
        f"{_ids([entry.id for entry in entries])}; {shows}mail-archive bin restore with an "
        "entry's id puts that file back."
    )


def _partway(done: _Done, removal: Removal | Removals) -> str:
    """Say what a removal that stopped partway did: the files it removed, each with its entry;
    where it stopped, and why; and the files it didn't try (#129). What went to the vault bin
    stays there.

    Args:
        done: What it did, at least one file removed.
        removal: The removal, as confirmed.

    Returns:
        The note.
    """
    removed = done.removed
    total = len(removed) + (done.failed is not None) + len(done.changed) + len(done.left)
    if isinstance(removal, Removal):
        what = subject(removal.row.subject)
    else:
        what = f"{len(removed):,} of {total:,} files"
    said = f"Removed from your vault only in part: {what}"
    said += ", as the removal was stopped." if done.stopped else "."
    named = [f"{file.path}, as entry {entry.id}" for file, entry in removed[:FILES_NAMED]]
    if len(removed) > FILES_NAMED:
        rest = [entry.id for _, entry in removed[FILES_NAMED:]]
        named.append(f"and {len(rest):,} more, as entries {_ids(rest)}")
    said += f" In the vault bin: {'; '.join(named)}."
    if done.failed is not None:
        said += f" Stopped at {_failed(done.failed)}."
    if done.changed:
        said += (
            f" Stopped at {_paths([file.path for file in done.changed])}: what removing its "
            "message takes changed since you were asked, as after a sync; ask again for what "
            "wasn't removed."
        )
    if done.left:
        said += f" Not tried: {_paths([file.path for file in done.left])}."
    days = count(removal.days, "day")
    shows = f"{removal.bin_key} shows the vault bin, and " if removal.bin_key else ""
    restore = (
        f"mail-archive bin restore {removed[0][1].id} puts it back"
        if len(removed) == 1
        else "mail-archive bin restore with an entry's id puts that file back"
    )
    return f"{said} What went waits in the vault bin for {days}; {shows}{restore}."


def _failed(failed: _Failed) -> str:
    """Name the file a removal stopped at, and why; and, when its move left an entry, where the
    file is: in the vault bin, its entry ended or its move finished by the next vault bin
    operation; or still in the vault, its entry dropped by that operation
    (:func:`mail_archive.core.bin.recover`).

    Returns:
        The words.
    """
    said = f"{failed.file.path}: {failed.why}"
    entry = failed.entry
    if entry is None:
        return said
    if entry.state == vault_bin.HELD:
        return f"{said}; it went to the vault bin all the same, as entry {entry.id}"
    if failed.left_vault:
        return (
            f"{said}; it left the vault for the vault bin, as entry {entry.id}, whose move the "
            "next vault bin operation finishes"
        )
    if failed.left_vault is False:
        return (
            f"{said}; it stays in the vault, and the next vault bin operation drops its entry "
            f"{entry.id}"
        )
    return f"{said}; the next vault bin operation settles its move, as vault bin entry {entry.id}"


def _paths(paths: Sequence[str]) -> str:
    """Name some files, at most :data:`FILES_NAMED`, then how many more there are."""
    shown = list(paths[:FILES_NAMED])
    if len(paths) > FILES_NAMED:
        shown.append(f"{len(paths) - FILES_NAMED:,} more")
    return shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + f" and {shown[-1]}"


def _ids(ids: Sequence[int]) -> str:
    """Name entry ids in order, a run of three or more as a range, such as ``12 to 16``, or
    ``3, 5 and 7``."""
    runs: list[list[int]] = []
    for each in sorted(ids):
        if runs and each == runs[-1][-1] + 1:
            runs[-1].append(each)
        else:
            runs.append([each])
    parts = []
    for run in runs:
        if len(run) > 2:
            parts.append(f"{run[0]} to {run[-1]}")
        else:
            parts.extend(str(each) for each in run)
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + f" and {parts[-1]}"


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


def _asked(removal: Removal | Removals) -> tuple[tuple[tuple[int, int], RemovalPlan], ...]:
    """Each message a removal was confirmed to take, as ``(kind, id)``, with its plan."""
    if isinstance(removal, Removal):
        return (((removal.row.kind, removal.row.id), removal.plan),)
    return removal.plans


def taken(removal: Removal | Removals) -> set[tuple[int, int]]:
    """Name what a removal takes, as the list names messages, ``(kind, id)``: each message it
    was confirmed to take, and each of their files' vault rows, which the list shows in the
    Vault scope, and whose ids may be given to other messages once they are gone (#300's
    review).

    Args:
        removal: The removal, as confirmed.

    Returns:
        The keys.
    """
    asked = _asked(removal)
    return {key for key, _ in asked} | {
        (VAULT, file.row) for _, plan in asked for file in plan.files
    }


def _remove(
    backends: Backends, config: Config, removal: Removal | Removals, stop: threading.Event
) -> _Done:
    """Do what :func:`remove` says, raising what it can expect before any file moves.

    Args:
        backends: What the run works on.
        config: The run's config.
        removal: What was confirmed.
        stop: Set when the job is asked to stop: it starts no other message then.

    Returns:
        What it did.

    Raises:
        _Changed: If any message's plan changed since it was asked about, but for the
            recovery's finishing this removal's own cut-short moves: nothing is moved then.
    """
    asked = _asked(removal)
    vault = open_vault(config.vault, check_mounts=backends.check_mounts)
    with (
        closing(connect_database(backends.data_dir / CACHE_FILE, CACHE)) as cache,
        vault_lock(backends.data_dir / LOCK_DIR, vault),
        closing(vault.open_db()) as vault_db,
        # Attached for the whole job, which reads each message's plan again as it goes; no read
        # stays open while a file moves, so vault.db's writer never waits for it.
        attach_vault(cache, vault),
    ):
        # Settle first what a crash or an error left mid-move, so that the plans are read again
        # with each file where it is: a twin whose removal that finishes keeps nothing.
        settled = vault_bin.recover(vault, vault_db)
        purges = vault_bin.finished_purges(vault_db, settled)  # Said whatever the job does (#284).
        now = plan_removals(cache, [key for key, _ in asked], vault.root)
        finished = _finished(vault_db, settled, [file for _, plan in asked for file in plan.files])
        gone = {file.row for file, _ in finished}
        changed = sum(_differs(now[key], plan, gone) for key, plan in asked)
        if changed:
            raise _Changed(changed, [entry for _, entry in finished], purges)
        done = _move(_Mover(vault, vault_db, cache, stop), asked, now, finished)
        done.purges_finished = purges
        return done


def _differs(now: RemovalPlan | None, asked: RemovalPlan, gone: set[int]) -> bool:
    """Whether a message's plan, read again under the vault's lock, keeps the job from going
    ahead: other files than it was confirmed to take, but for those no longer in the vault, as
    those whose cut-short move the recovery has just finished, which wait in the vault bin
    (#147), and those the job has moved; or a plan for the worse (:func:`_worse`).

    Args:
        now: The plan read again, or None when the row is gone.
        asked: The plan as confirmed.
        gone: The ``messages`` rows of the files no longer in the vault: those the recovery
            finished moving to the bin, and those the job has moved there since.

    Returns:
        Whether it does.
    """
    left = tuple(file for file in asked.files if file.row not in gone)
    if now is None or not now.files:
        return bool(left)
    return now.files != left or _worse(now, asked)


@dataclass(frozen=True, slots=True)
class _Mover:
    """What a removal's job moves files with, under the vault's lock.

    Attributes:
        vault: The vault, whose lock the job holds.
        vault_db: ``vault.db``.
        cache: The header cache, with ``vault.db`` attached, which plans are read from.
        stop: Set when the job is asked to stop.
    """

    vault: Vault
    vault_db: sqlite3.Connection
    cache: sqlite3.Connection
    stop: threading.Event


def _move(
    job: _Mover,
    asked: Sequence[tuple[tuple[int, int], RemovalPlan]],
    now: Mapping[tuple[int, int], RemovalPlan | None],
    finished: list[tuple[VaultFile, vault_bin.Entry]],
) -> _Done:
    """Move each message's files to the vault bin, one at a time, keeping each entry as it is
    made (#129).

    A file that two of them hold (D2) moves once. Before each message after the first, a job
    asked to stop starts no other, and the message's plan is read again: a sync writes the
    header cache without the vault's lock, so a plan can change while files move, and one that
    has changed since its question stops the job there, as the check before the first move
    does. That read counts every file still to go as leaving, as the question's did, so that no
    two of them keep each other. At a file that can't be moved, it stops too; whatever stops it,
    what went to the bin stays there.

    Args:
        job: What it moves the files with.
        asked: Each message, as ``(kind, id)``, with its plan as confirmed, in order.
        now: Each message's plan, as the job read it again before its first move.
        finished: The files of this removal whose cut-short move the recovery finished, with
            their entries: in the bin already (#147).

    Returns:
        What it did.
    """
    done = _Done(removed=list(finished), finished=len(finished))
    gone = {file.row for file, _ in finished}
    moving: list[list[VaultFile]] = []
    seen: set[int] = set()
    for key, _ in asked:
        plan = now[key]
        mine = [file for file in (plan.files if plan is not None else ()) if file.row not in seen]
        seen.update(file.row for file in mine)
        moving.append(mine)
    (since,) = job.vault_db.execute("SELECT coalesce(max(id), 0) FROM bin").fetchone()
    for index, ((key, plan), mine) in enumerate(zip(asked, moving, strict=True)):
        if index and mine and job.stop.is_set():
            done.stopped = True
            done.left = [file for rest in moving[index:] for file in rest]
            return done
        if index and mine:
            still = [file.row for rest in moving[index:] for file in rest]
            try:
                again = plan_removals(job.cache, [key], job.vault.root, leaving=still)[key]
            except Exception as error:  # Said as where it stopped, with what went before it.
                done.failed = _Failed(mine[0], _why(error))
                done.left = mine[1:] + [file for rest in moving[index + 1 :] for file in rest]
                return done
            if _differs(again, plan, gone):
                done.changed = mine
                done.left = [file for rest in moving[index + 1 :] for file in rest]
                return done
        for at, file in enumerate(mine):
            try:
                entry = vault_bin.remove(job.vault, job.vault_db, file.row)
            except Exception as error:  # Each entry made so far is said: noted, not raised.
                done.failed = _stopped_at(job, file, error, since)
                done.left = mine[at + 1 :] + [each for rest in moving[index + 1 :] for each in rest]
                return done
            done.removed.append((file, entry))
            gone.add(file.row)
    return done


def _stopped_at(job: _Mover, file: VaultFile, error: Exception, since: int) -> _Failed:
    """Say what a file whose move failed left: why, the entry it left, if any, and whether the
    file has left the vault all the same, by where it is.

    Args:
        job: What the job moves files with.
        file: The file.
        error: What its move raised.
        since: The newest entry the bin had before the job's first move.

    Returns:
        The file the job stopped at.
    """
    why = _why(error)
    entry = _left(job.vault_db, file.row, since)
    if entry is None:
        return _Failed(file, why)
    if entry.state == vault_bin.HELD:
        return _Failed(file, why, entry, left_vault=True)
    in_bin = _there(job.vault.root / entry.location)
    at_home = _there(job.vault.root / entry.path)
    if in_bin is None or at_home is None or in_bin == at_home:
        return _Failed(file, why, entry, left_vault=None)  # Its recovery decides.
    return _Failed(file, why, entry, left_vault=in_bin)


def _there(path: Path) -> bool | None:
    """Whether a name is there, without following a link: None when it can't be looked at."""
    try:
        os.lstat(path)
    except FileNotFoundError, NotADirectoryError:
        return False
    except OSError:
        return None
    return True


def _left(vault_db: sqlite3.Connection, row: int, since: int) -> vault_bin.Entry | None:
    """Find the entry a file's failed move to the vault bin left, if it left one: one made in
    this job, after the entry ``since``, for the file's ``messages`` row; an error after its
    rename leaves its move to be finished or undone (:func:`mail_archive.core.bin.recover`).

    Returns:
        The entry, or None when there is none, or it can't be read.
    """
    try:
        found = vault_db.execute(
            "SELECT id FROM bin WHERE message_row = ? AND id > ? ORDER BY id DESC LIMIT 1",
            (row, since),
        ).fetchone()
        return vault_bin.entry(vault_db, found[0]) if found is not None else None
    except sqlite3.Error:
        logger.warning("Couldn't read the vault bin's entry for a move that failed")
        return None


def _finished(
    vault_db: sqlite3.Connection, settled: list[vault_bin.Entry], files: Sequence[VaultFile]
) -> list[tuple[VaultFile, vault_bin.Entry]]:
    """Pick out the entries of this removal's own files that the recovery finished.

    An entry counts when the recovery found it mid-move into the bin, for a file this removal
    was confirmed to take, and left it waiting there: its row holds the ``messages`` row the
    plan named, so no other entry of the same path can be taken for it, and a removal the
    recovery undid, or a purge it held back, isn't one (#147).

    Args:
        vault_db: ``vault.db``.
        settled: What :func:`mail_archive.core.bin.recover` settled, as it found them.
        files: The files the removal was confirmed to take, in its plans' order.

    Returns:
        Each such file, once, with its entry as it waits now, in the order of the files.
    """
    cut_short = {
        each.message_row: each
        for each in settled
        if each.state == vault_bin.MOVING and each.reason is vault_bin.Reason.REMOVED
    }
    finished: dict[int, tuple[VaultFile, vault_bin.Entry]] = {}
    for file in files:
        each = cut_short.get(file.row)
        if each is None or file.row in finished:
            continue
        waiting = vault_bin.entry(vault_db, each.id)
        if waiting is not None and waiting.state == vault_bin.HELD:
            finished[file.row] = (file, waiting)
    return list(finished.values())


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


def of_conversation(conversation: Row, number: int) -> str:
    """Say which of a conversation's messages a removal takes, after a count of them: of a
    conversation's row, every message, ``of this conversation``; of a search's, its hits alone
    (#289), ``of this conversation that match the search``.

    Args:
        conversation: The conversation's row.
        number: How many messages the count says, for the verb.

    Returns:
        The words.
    """
    if not conversation.hits:
        return "of this conversation"
    return f"of this conversation that {'matches' if number == 1 else 'match'} the search"


def nothing_among(plans: Mapping[tuple[int, int], RemovalPlan | None], *, of: str) -> str | None:
    """Say why several messages' plans remove nothing, if none of them does (#129).

    Args:
        plans: What removing each message takes, by its key; None for one whose row is gone.
        of: What they are, such as ``chosen`` or ``of this conversation``.

    Returns:
        Why, or None when one of them removes something.
    """
    if any(plan is not None and plan.files for plan in plans.values()):
        return None
    if len(plans) == 1:
        return nothing_to_remove(next(iter(plans.values())))
    if all(plan is None for plan in plans.values()):
        return "Nothing to remove: they're gone from the list since it was read."
    return f"Nothing to remove: none of the {count(len(plans), 'message')} {of} is in your vault."


def last_copy(removal: Removal) -> tuple[str, str]:
    """Say why a removal is, or may be, of the last copy, for its second confirmation.

    Args:
        removal: The removal, whose plan asks twice.

    Returns:
        The headline, then why.
    """
    return _last_copy(removal.plan.loss, removal.account)


def last_copies(removal: Removals) -> tuple[str, list[str]]:
    """Say which of several messages are, or may be, the last copy, and why, for their second
    confirmation (#129); for one message, as :func:`last_copy` says it.

    Args:
        removal: The removal, whose plans ask twice.

    Returns:
        The headline, counting those that are the last copy and those that may be; then why,
        a line for each kind of loss among them, counting them.
    """
    twice = [plan for _, plan in removal.plans if plan.asks_twice]
    if len(removal.plans) == 1:
        (plan,) = twice
        headline, why = _last_copy(plan.loss, removal.name(plan.account))
        return headline, [why]
    last = sum(plan.loss is Loss.LAST for plan in twice)
    maybe = len(twice) - last
    these = f"of these {count(len(removal.plans), 'message')}"
    if last and maybe:
        headline = f"{last:,} {these} {_are(last)} the last copy, and {maybe:,} may be."
    elif last:
        headline = f"{last:,} {these} {_are(last)} the last copy."
    else:
        headline = f"{maybe:,} {these} may be the last copy."
    reasons = []
    for loss in (Loss.LAST, Loss.UNKNOWN, Loss.RETIRED):
        mine = [plan for plan in twice if plan.loss is loss]
        if not mine:
            continue
        number = len(mine)
        accounts = list(dict.fromkeys(removal.name(plan.account) for plan in mine))
        names = _names(accounts)
        it = "it" if number == 1 else "them"
        if loss is Loss.LAST:
            reasons.append(
                f"{number:,} {_are(number)} the last copy: no server has {it}, as the last "
                f"complete sync of {names} found {it} in no folder."
            )
        elif loss is Loss.UNKNOWN:
            reasons.append(
                f"{number:,} may be: whether the server still has {it} isn't known, as until a "
                f"sync has gone through every folder of {names}."
            )
        else:
            reasons.append(
                f"{number:,} may be: {names} {_are(len(accounts))} retired, so the server isn't "
                "checked, and the server copy the last sync saw may be gone."
            )
    return headline, reasons


def _are(number: int) -> str:
    """The verb for a count: ``is`` for one, else ``are``."""
    return "is" if number == 1 else "are"


def _names(names: Sequence[str]) -> str:
    """Name some accounts, such as ``Work``, or ``Work and Personal``."""
    shown = list(names)
    return shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + f" and {shown[-1]}"


def _last_copy(loss: Loss, account: str) -> tuple[str, str]:
    """Say why a message is, or may be, the last copy, by its loss, for its second confirmation.

    Args:
        loss: What removing it may lose, other than nothing.
        account: The name of its account. Untrusted text (D20).

    Returns:
        The headline, then why.
    """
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
        # And the purges cut short after their deletes that the recovery finished (#284).
        reporter.note(
            f"Back in your vault: {subject(item.subject)}. Entry {entry.id} left the vault bin, "
            f"and its file is at {restored.entry.path} again.{held_back}"
            f"{_purges_finished(restored.finished)}"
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
    files purged, and not also to be held back, so no file is named twice (#149). One whose
    delete this purge couldn't flush isn't whole any more, and the note of the deletes it
    couldn't flush names it (:func:`_unflushed`, #284).

    Args:
        report: What the purge did.

    Returns:
        The sentences to add to its note, each beginning with a space, or nothing at all.
    """
    purged = {entry.id for entry in report.purged}
    deleted = purged | {entry.id for entry, _ in report.unflushed}
    taken = sum(1 for entry in report.held_back if entry.id in purged)
    kept = sum(1 for entry in report.held_back if entry.id not in deleted)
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


def _purges_finished(entries: Sequence[vault_bin.Entry]) -> str:
    """Say which purges cut short after their deletes, by a crash or by a flush that failed, the
    recovery a vault bin job ran first finished, if it finished any (#284).

    Args:
        entries: Their entries, as :func:`mail_archive.core.bin.finished_purges` gives them.

    Returns:
        The sentence to add to the job's note, beginning with a space, or nothing at all.
    """
    if not entries:
        return ""
    if len(entries) == 1:
        return (
            f" The purge of vault bin entry {entries[0].id}, cut short after its file was "
            "deleted, has been finished."
        )
    return (
        f" The purges of vault bin entries {_ids([entry.id for entry in entries])}, cut short "
        "after their files were deleted, have been finished."
    )


def _unflushed(report: vault_bin.PurgeReport) -> str | None:
    """Say what a purge did of the deletes it couldn't flush, if it made any (#201, #284): the
    files were deleted, but the deletes may not last until their directories are flushed, and
    the next vault bin operation finishes the purge. They don't stay, to be tried again, as files
    it couldn't delete do.

    Args:
        report: What the purge did.

    Returns:
        The note, or None.
    """
    if not report.unflushed:
        return None
    entry, why = report.unflushed[0]
    if len(report.unflushed) == 1:
        return (
            f"Deleted 1 file from the vault bin, {entry.location}, but flushing its directory "
            f"failed ({why}), so the delete may not last until it is flushed; the next vault bin "
            "operation finishes the purge."
        )
    return (
        f"Deleted {len(report.unflushed):,} files from the vault bin, such as {entry.location}, "
        f"but flushing their directories failed ({why}), so the deletes may not last until they "
        "are flushed; the next vault bin operation finishes the purge."
    )


def purge(reporter: Reporter, backends: Backends, config: Config, *, everything: bool) -> None:
    """Delete the vault bin's entries that are due, or every one of them, once confirmed: a
    job's body.

    This is the only thing in the TUI that deletes a file of the vault's on purpose, and it
    deletes only below ``.bin/`` (D9, invariant 5), through
    :func:`mail_archive.core.bin.purge`; what else can delete is in the module docstring. Every
    error it can expect becomes a notification that gives the reason, and a purge that an
    earlier run was cut short in says so (#147), as do deletes it couldn't flush, and purges cut
    short after their deletes that its recovery finished (#284).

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
    # What the recovery it ran first found of purges cut short: those it held back, whole, and
    # those it finished, their files gone (#147, #180, #284).
    back, finished = _held_back(report), _purges_finished(report.finished)
    if report.purged:
        which = (
            "the whole bin"
            if everything
            else f"removed from your vault {count(days, 'day')} ago or more"
        )
        reporter.note(
            f"Purged {count(len(report.purged), 'file')} from the vault bin, "
            f"{size(report.bytes)}: {which}. They are gone for good.{stayed}{back}{finished}"
        )
    elif report.left:
        reporter.note(
            f"Nothing was purged: the purge was stopped before its first file.{stayed}{back}"
            f"{finished}",
            "warning",
        )
    elif not report.failed and not report.unflushed:
        # Nothing was due: the screen asks only once something is, so the bin has changed since
        # it read it, as when the recovery finished a purge the screen counted (#284).
        held = (
            "holds nothing a purge can take"
            if everything
            else f"holds nothing that has waited {count(days, 'day')}"
        )
        nothing = (
            f"{finished.lstrip()} Nothing else was purged" if finished else "Nothing was purged"
        )
        reporter.note(f"{nothing}: the vault bin {held}.{back}")
    elif back or finished:  # Said on their own, beside the notes of what it couldn't do.
        reporter.note(f"{back}{finished}".lstrip())
    unflushed = _unflushed(report)
    if unflushed is not None:
        reporter.note(unflushed, "warning")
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
    back, finished = _held_back(report), _purges_finished(report.finished)
    if report.purged:
        files = count(len(report.purged), "file")
        reporter.note(
            f"Purged {files} from the vault bin, {size(report.bytes)}: removed from your vault "
            f"{count(config.bin_retention_days, 'day')} ago or more.{back}{finished}"
        )
    elif back or finished:
        # Nothing was due: the held-back files wait until they are (#147), and the purges its
        # recovery finished are said all the same (#284).
        reporter.note(f"{back}{finished}".lstrip())
    unflushed = _unflushed(report)
    if unflushed is not None:
        reporter.note(unflushed, "warning")
    if report.failed:
        entry, why = report.failed[0]
        reporter.note(
            f"Couldn't purge {count(len(report.failed), 'file')} from the vault bin, such as "
            f"{entry.location}: {why}; mail-archive bin purge names each",
            "warning",
        )
