"""The vault bin: what leaves the vault waits in ``<vault>/.bin/`` until it is purged (#33).

Vault files are removed only on request, through ``.bin/`` (decisions D9, invariant 5). Three
kinds of file wait there (D2, "The vault bin"), each an :class:`Entry` with its :class:`Reason`:

- a file removed from the vault on request (:func:`remove`, or :func:`put` by its path), with
  the ``vault.db`` row that recorded it;
- a superseded draft revision (#20), through :func:`put`;
- a copy of plain-deleted mail that was cached but never archived (#9), through
  :func:`put_copies`, which keeps many in a batch (#339), or one alone through
  :func:`put_bytes`.

**Where.** Each entry has a directory of its own, ``.bin/<id>/``, and below it the path the file
had in the vault: ``Maildir/work/INBOX/cur/1700000001-5:2,S.eml`` waits as
``.bin/12/Maildir/work/INBOX/cur/1700000001-5:2,S.eml``. Ids are never given twice, so a path
removed twice, as mail archived again after it was removed, makes two entries that never meet.
Each entry is a row of ``vault.db``'s ``bin`` table (vault migration 0007): its reason, its
path, the size and sha256 of its bytes as they came in, when they came in, and the
``messages`` row that recorded the file, with the ids of the ``job_items`` that linked that row;
whether a purge of it was cut short (vault migration 0011, below); and whether its record beside
its file says all that (vault migration 0014, below).
A file that holds the same bytes for several copies (D2, "Copies with the same bytes") is one
row, which those items link, so removing it removes it for every copy it stands for.

**Moving.** A file goes in and out by a rename within the vault's volume, and the directories
on both sides are flushed to the disk, as the vault's writer flushes them (#4). The records
change in the same step, in two transactions around the rename: the first marks the entry
``moving`` or ``restoring``, and the second ends the move, taking the ``messages`` row out or
putting it back, once the directories are flushed. A crash between them leaves the mark, and
:func:`recover`, which every operation here runs first, finishes or undoes the move by where
the file is, flushing its directories first, as the crashed run may not have (#148). Before the
rename, each level of the directory the file goes into that the move found there, rather than
made, is flushed in its parent too, as a level made is when it is made: an earlier run may have
made it and stopped short of that flush (#215). A file is never in both places, nor, by this
module's doing, in neither. Nothing here ever replaces a vault file: a rename goes ahead only
once its target's name is checked to be free, under the vault's lock. Only an entry's record is
replaced, whole, by the one written after it (below).

**Records beside the files** (#130). ``vault.db`` can be lost, and ``rebuild-index`` makes it
again from ``Maildir/`` alone, so each entry's row, with the removal records it made (below), is
written beside its file too, as ``.bin/<id>/.entry.json`` (:data:`RECORD`): plain JSON, and no
more than ``vault.db`` holds. :func:`record_again` reads it to record the entry again under its
old id, so that the bin lists, restores and purges the entry as before, its retention counted from
when its file first came in. A record is written under a temporary name in the entry's
directory, flushed to the disk, renamed over the one before, and the directory flushed
(:func:`_write_record`), so a crash leaves it whole or absent, never part-written. A move into
the bin writes it in the transaction that holds the entry, before that commits, and a copy
writes it once its bytes read back whole, before it is held: a crash before then leaves the
entry moving, and the recovery that finishes the move, or keeps the copy, writes it. Whatever
changes what a held entry's record says marks the entry's row (``record_current``, vault
migration 0014), as holding back a cut-short purge does, and so is every entry a release before
this one made; the recovery each bin operation runs first writes those again
(:func:`_write_records`). A record goes with its entry's row, once the entry is restored or
purged (:func:`_prune`).

**Copies in batches** (#339). A plain delete keeps its copies through :func:`put_copies`, a
batch at a time: one recovery, one transaction that records every entry and one that holds
them, and two full flushes, with each copy's bytes, its record and every name made for it
handed to the drive before them by a plain ``fsync()``, where :func:`put_bytes` makes each
flush a full one. Each copy keeps :func:`put_bytes`'s promises, and a crash at any step leaves
what :func:`recover` settles as it settles a copy :func:`put_bytes` was writing.

**Restoring** (:func:`restore`) puts a file back at its path, and its row back as it was, under
its old id while that is free, with the journal's links to it. It refuses, changing nothing,
while the vault holds the message again: a file at its path, a row of its folder with its name
or its UIDVALIDITY and UID, on Gmail one with its X-GM-MSGID, or another file of the account
that holds the same bytes on the disk, which D2 says the vault holds once. A file rewritten to
other bytes, or gone, holds them no longer, though its row says it does; one that can't be read
may, so it stands in the way until it can be (#215).

**Reading.** A file in the vault or the bin is read, hashed or flushed through one descriptor,
opened without following a symbolic link or waiting on a FIFO, and found a regular file by
that descriptor before anything is read (:func:`~mail_archive.core.vault.open_regular`): so a
FIFO put where a file was, even just after a look at it, holds up nothing (#215). A file moved
into the bin has its length and its sha256 both taken from that one descriptor, which hashes
exactly the length it gives, so its entry records both of the same bytes; one whose length
changes while it is read is refused, and nothing moves
(:func:`~mail_archive.core.vault.size_and_sha256`, #309).

**What was removed** (#124). Removing a file from the vault also records each server copy it
stood for, in ``vault.db``'s ``removed_mail`` (vault migration 0008), in the transaction that
makes the entry: the copy its ``messages`` row named, and the ones the journal's items linked to
that row. An archive of a folder, an account or a date range, and anything automatic, skips
those copies while the server still has them, so mail the user took out of the vault isn't
saved again (:func:`removed_mail`, used by :mod:`mail_archive.core.jobs`). The records outlive
the purge of the entry, and go when the message comes back: an archive of the message itself, or
of a selection that holds it, drops them (:func:`drop_removals`), as restoring the entry does.

**Purging** (:func:`purge`) deletes the entries that have waited for the retention period its
caller gives, ``bin_retention_days`` in the config (30 days by default), oldest first, and stops
at a deadline, as the TUI's purge at startup asks, leaving the rest for next time.
Each entry is marked ``purging`` before its file goes. A crash there leaves the mark, and
:func:`recover` settles it by where the file is, as it settles a move: an entry whose file is
still in the bin is held back, whole, for a purge to take and report, and one whose file has
gone has its purge ended. So nothing but a purge deletes an entry's file (#147). The entry's row
records that it was held back so, in the transaction that holds it back
(:attr:`Entry.purge_cut_short`, vault migration 0011), so that whichever bin operation held it
back, the next purge names it, as ``bin list``, the bin screen and ``doctor`` do, until it is
purged or restored (#180). The end is
recorded only once the directory the file was deleted from is flushed, as the crashed run may
have stopped before it flushed that delete; and a delete whose flush fails leaves the mark too,
rather than the entry held as if its file were whole, for the next recovery to settle by where
its file is (#201). A purge names such an entry apart from those it couldn't delete
(:attr:`PurgeReport.unflushed`); and a purge or a restore whose recovery ends a purge cut short
after its delete, by a crash or by such a flush, names the entry as a purge it finished
(:attr:`PurgeReport.finished`, :attr:`Restored.finished`), as :func:`finished_purges` tells it
from what that recovery settled. The words for an entry left purging say neither that a crash
left it nor that mail-archive stopped (:data:`STATE_WORDS`, #284).
:func:`_delete` is the only code in mail-archive that deletes a file of the vault's, and it holds
its only delete call. It deletes a regular file only, below ``.bin/<id>/``, reached from
``.bin/`` a directory at a time and never through a symbolic link, so nothing outside ``.bin/``
can be reached; :func:`_prune` then removes the directories that leaves empty, up to
``.bin/<id>/``, and before them the entry's record, which isn't a vault file (#130). The only
callers of :func:`_delete` are the purge, and the clearing of a copy :func:`put_bytes` or
:func:`put_copies` was writing when it failed or a crash cut it short, which never became an
entry. Besides :func:`_prune`'s, the only other delete here takes a name, not a file: whatever
waits under a record's temporary name, before :func:`_write_record` makes the file it writes
there.

The caller holds :func:`~mail_archive.core.vault.vault_lock` around each operation here that
changes the vault, as for archiving. Nothing here writes to a server. Paths and what files say
are untrusted text (D20).

Typical usage example:

    with vault_lock(lock_dir, vault), closing(vault.open_db()) as vault_db:
        entry = remove(vault, vault_db, message_row)
        restore(vault, vault_db, entry.id)
        purge(vault, vault_db, older_than=timedelta(days=30))
"""

import contextlib
import dataclasses
import email.parser
import errno
import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
import threading
import time
import unicodedata
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email import policy
from enum import StrEnum
from pathlib import Path

from mail_archive.core.db import transaction
from mail_archive.core.vault import (
    BIN,
    LOCAL,
    MAILDIR,
    NotRegularFile,
    Vault,
    VaultError,
    VaultGone,
    _make_directories,
    check_vault_present,
    folder_at,
    folder_segments,
    fsync_directory,
    full_fsync,
    open_regular,
    read_file,
    sha256_file,
    size_and_sha256,
)

logger = logging.getLogger(__name__)


class Reason(StrEnum):
    """Why a file is in the bin: the values ``vault.db`` records."""

    REMOVED = "removed"
    DRAFT = "draft"
    DELETED = "deleted"


#: What each reason says, for lists and notes.
REASON_WORDS = {
    Reason.REMOVED: "removed from the vault",
    Reason.DRAFT: "a superseded draft revision",
    Reason.DELETED: "a copy of deleted mail",
}

#: An entry's states: ``held`` while it waits; the others only between a move's two
#: transactions, which :func:`recover` finishes, undoes or holds back.
HELD, MOVING, RESTORING, PURGING = "held", "moving", "restoring", "purging"

#: What a state other than ``held`` says, for lists and notes; nothing is said of the others,
#: ``held`` and any a hand-edited ``vault.db`` holds. A crash leaves an entry purging, and so does
#: a delete whose flush failed while mail-archive ran on (#201), so those words say neither (#284).
STATE_WORDS = {
    MOVING: "being moved when mail-archive stopped",
    RESTORING: "being restored when mail-archive stopped",
    PURGING: "left mid-purge",
}

#: What an entry :attr:`Entry.purge_cut_short` marks says, for lists and notes (#180).
CUT_SHORT_WORDS = "held back when its purge was cut short"

#: What :func:`recover`'s log says was cut short, by the state it found an entry in: a crash leaves
#: each so, and an error can, as a delete whose flush failed (#201), so it names neither (#284).
_CUT_SHORT = {MOVING: "move", RESTORING: "restore", PURGING: "purge"}

#: How much of a file :func:`describe` reads for its headers.
_HEAD_BYTES = 64 * 1024

#: An entry's record beside its file, in the entry's own directory: ``.bin/<id>/.entry.json``
#: (#130). Its name is hidden, as ``doctor``'s look for strays passes over hidden names.
RECORD = ".entry.json"

#: Where a record is written before it takes its name, in the same directory.
_RECORD_TEMPORARY = ".entry.json.tmp"

#: The form of the record this release writes, and the only one it reads.
_RECORD_FORMAT = 1

#: The most of a record that is read: a record is one row of ``vault.db``, far smaller.
_RECORD_LIMIT = 1 << 20

#: A record read whole, never through a symbolic link nor waiting on a FIFO; or written, to a
#: file the write makes, never one it finds there, as a link to another file (review of #393).
_RECORD_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_RECORD_WRITE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW

#: An entry's own directory, as :func:`_in_bin` names it: its id in decimal, as SQLite gives it.
_ENTRY_DIRECTORY = re.compile(r"[1-9][0-9]{0,18}")

#: The largest id SQLite gives.
_MAX_ID = 2**63 - 1

#: How far after the moment an entry is recorded again its record may say it came in: a day,
#: for a clock that ran ahead of this one, as another machine's the vault was used on may have.
#: A removal date before 1970, which a clock can't give, or later than that, which a purge of
#: the whole bin wouldn't take, nor bin list always show, records nothing (review of #393).
_CLOCK_AHEAD = timedelta(days=1)

#: A sha256, as an entry records it.
_SHA256 = re.compile(r"[0-9a-f]{64}")

#: A directory reached a level at a time, never through a symbolic link.
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

#: An account id, as D7 has them: the second level of a vault path names one.
_ACCOUNT = re.compile(r"[a-z0-9][a-z0-9-]*")

#: Where a message file's headers end.
_HEADER_END = re.compile(rb"\r?\n\r?\n")

_COLUMNS = (
    "id, reason, state, account, path, size, sha256, removed_at, written, message_row, "
    "message, links, note, purge_cut_short"
)


class BinError(Exception):
    """A bin operation was refused, or couldn't be done; it says why, and what changed."""


@dataclass(frozen=True, slots=True)
class Entry:
    """One file in the bin.

    Attributes:
        id: Its id, which names its directory, ``.bin/<id>/``.
        reason: Why it is there.
        state: :data:`HELD`, or the move or purge a crash cut short.
        account: The account it came from, when it came from one.
        path: Where it was in the vault, relative to it, with ``/`` between levels: where
            restoring puts it. Untrusted text (D20).
        size: Its length in bytes, as it came in.
        sha256: The sha256 of its bytes as they came in, in lowercase hex.
        removed_at: When it came in, in Unix seconds.
        written: Whether the bin wrote its bytes (:func:`put_bytes`), rather than moving it in.
        message_row: The id of the ``messages`` row that recorded the file, if one did.
        message: That row's columns, once it has left ``messages``; else None.
        links: The ids of the ``job_items`` that linked that row.
        note: What its caller said about it, if anything.
        purge_cut_short: Whether a purge of it was cut short, and a recovery held it back
            with its file whole rather than deleting it (#147). Its row says so from the
            transaction that held it back until it is purged or restored, whichever bin
            operation that was (#180).
    """

    id: int
    reason: Reason
    state: str
    account: str | None
    path: str
    size: int
    sha256: str
    removed_at: int
    written: bool = False
    message_row: int | None = None
    message: Mapping[str, object] | None = None
    links: tuple[int, ...] = ()
    note: Mapping[str, object] | None = None
    purge_cut_short: bool = False

    @property
    def location(self) -> str:
        """Where it waits, relative to the vault: ``.bin/<id>/<path>``."""
        return f"{BIN}/{self.id}/{self.path}"

    def purge_after(self, retention: timedelta) -> datetime:
        """Say when it may be purged.

        Args:
            retention: How long the bin keeps a file.

        Returns:
            The time, in UTC.
        """
        return datetime.fromtimestamp(self.removed_at, UTC) + retention


@dataclass(frozen=True, slots=True)
class Restored:
    """What :func:`restore` put back.

    Attributes:
        entry: The entry, which has left the bin.
        message_row: The ``messages`` row it put back, if the file had one: its old id while
            that was free, else a new one.
        held_back: Whether a purge of the entry had been cut short, and a recovery held its
            file back, whole, rather than deleting it (#147): the one the restore ran first,
            or any earlier bin operation's, as the entry's row said (#180).
        finished: Other entries whose purge had been cut short after its delete, by a crash or
            by a flush that failed (#201), which the recovery the restore ran first finished,
            their files gone, as they were (:func:`finished_purges`, #284).
    """

    entry: Entry
    message_row: int | None
    held_back: bool = False
    finished: tuple[Entry, ...] = ()


@dataclass(slots=True)
class PurgeReport:
    """What :func:`purge` did.

    Attributes:
        purged: The entries it deleted.
        left: How many more were due, which its deadline, or a request to stop, left for
            the next purge.
        failed: The entries it couldn't delete, each with why; they stay, held, to be tried
            again.
        unflushed: The entries whose files it deleted, but whose deletes it couldn't flush,
            each with why the flush failed: a power cut could bring a file back, so each stays
            marked purging, for the next bin operation's recovery to finish the purge once the
            directory flushes, or to hold the entry back if its file did come back (#201). They
            are neither purged nor failed (#284).
        held_back: The held entries whose own purge a crash had cut short, which a recovery
            held back with their files whole rather than deleting them (#147): the one it ran
            first, or any earlier bin operation's, as their rows say (#180), so none is taken
            for unstarted. Those of them that were due are in ``purged``, ``failed`` or
            ``unflushed`` too, as this purge did with each.
        finished: The entries whose purge had been cut short after its delete, by a crash or by
            a flush that failed, which the recovery it ran first finished, their files gone, as
            they were (:func:`finished_purges`, #284). It deleted none of their bytes, so
            :attr:`bytes` doesn't count them.
    """

    purged: list[Entry] = field(default_factory=list)
    left: int = 0
    failed: list[tuple[Entry, str]] = field(default_factory=list)
    unflushed: list[tuple[Entry, str]] = field(default_factory=list)
    held_back: list[Entry] = field(default_factory=list)
    finished: list[Entry] = field(default_factory=list)

    @property
    def bytes(self) -> int:
        """How many bytes it deleted."""
        return sum(entry.size for entry in self.purged)


@dataclass(slots=True)
class BinCheck:
    """What :func:`check` found in the bin, for ``doctor``. Paths are untrusted (D20).

    Attributes:
        entries: Every entry, oldest first.
        missing: Held entries whose file isn't in the bin.
        changed: Held entries whose bytes are no longer those that came in.
        unsettled: Entries a crash left between a move's or a purge's two transactions, whose
            places can be looked at, each with what the next bin operation does with it
            (#218): it finishes or undoes each move, holds back each purge whose file is
            whole (#147), and ends each whose file has gone.
        left: Entries a crash left so, which that bin operation leaves as they are, each with
            why (#218): its file is in the bin and at its path both
            (:attr:`Step.LEAVE_BOTH`), a restore's file is back with other bytes
            (:attr:`Step.LEAVE_OTHER_BYTES`), or ``vault.db`` records a restore's message
            again (:attr:`Step.LEAVE_RECORDED`). No bin operation settles one while it stays so.
        unreachable: Entries whose place can't be looked at, as in a directory this user may
            not read, each with what can't be, relative to the vault, and why (#149). A held
            one's file can't be checked; one a crash left unsettled stays so, since the next
            bin operation can't settle it either until it can be looked at, as one whose path
            no vault file has never can be.
        unreadable: Directories under ``.bin/`` that can't be listed, so the files in them
            can't be told from strays, each relative to the vault with why (#218); one an
            entry's own place leads through, which can't be looked at for the same reason, is
            left to that entry's line.
        strays: Files under ``.bin/`` that no entry names, relative to the vault.
        cut_short: Entries whose own purge a crash cut short, which a recovery held back
            rather than deleting them, as their rows say (:attr:`Entry.purge_cut_short`, #180):
            no problem, as a purge takes each once it is due, and says so.
    """

    entries: list[Entry] = field(default_factory=list)
    missing: list[Entry] = field(default_factory=list)
    changed: list[Entry] = field(default_factory=list)
    unsettled: list[tuple[Entry, Step]] = field(default_factory=list)
    left: list[tuple[Entry, Step]] = field(default_factory=list)
    unreachable: list[tuple[Entry, str]] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)
    strays: list[str] = field(default_factory=list)
    cut_short: list[Entry] = field(default_factory=list)

    @property
    def bytes(self) -> int:
        """How many bytes the entries hold."""
        return sum(entry.size for entry in self.entries)

    @property
    def problems(self) -> int:
        """How many missing, changed and stray files, entries that can't be looked at or that
        no bin operation settles, and directories that can't be read, there are."""
        return (
            len(self.missing)
            + len(self.changed)
            + len(self.unreachable)
            + len(self.left)
            + len(self.unreadable)
            + len(self.strays)
        )


# --- Paths ------------------------------------------------------------------------------------


def _now() -> datetime:
    """Tell the time.

    Returns:
        The current time, in UTC.
    """
    return datetime.now(UTC)


def _parts(path: str) -> tuple[str, ...]:
    """Split a vault file's path into its levels, refusing any that isn't one.

    A vault file is a message in a folder's ``cur/``, under ``Maildir/`` or ``Local/`` (D2), so
    nothing else of the vault's, such as ``vault.db`` or the bin itself, can go into the bin, and
    no level can climb out of the directory it is joined to.

    Args:
        path: The path, relative to the vault, with ``/`` between levels.

    Returns:
        Its levels.

    Raises:
        BinError: If it isn't a vault file's path.
    """
    parts = tuple(path.split("/"))
    if (
        len(parts) < 4
        or parts[0] not in (MAILDIR, LOCAL)
        or parts[-2] != "cur"
        or any(part in ("", ".", "..") or "\0" in part for part in parts)
    ):
        raise BinError(f"{path!r} isn't the path of a message file in the vault")
    return parts


def _relative(vault: Vault, path: Path | str) -> str:
    """Name a file by its path relative to the vault.

    Args:
        vault: The vault.
        path: An absolute path inside the vault, or a path relative to it.

    Returns:
        The relative path, with ``/`` between levels.

    Raises:
        BinError: If an absolute path isn't inside the vault.
    """
    if isinstance(path, Path) and path.is_absolute():
        try:
            return path.relative_to(vault.root).as_posix()
        except ValueError:
            raise BinError(f"{path} isn't in the vault at {vault.root}") from None
    return str(path)


def _account(parts: tuple[str, ...]) -> str | None:
    """Find the account a vault path is of: its second level, when that is an account id."""
    return parts[1] if _ACCOUNT.fullmatch(parts[1]) else None


def _check_levels(root: Path, parts: tuple[str, ...]) -> None:
    """Make sure each level of a path below a directory is a directory of its own.

    Args:
        root: The directory.
        parts: The levels, each a directory.

    Raises:
        BinError: If a level is a symbolic link, or not a directory.
        FileNotFoundError: If a level isn't there.
    """
    current = root
    for part in parts:
        current = current / part
        mode = os.lstat(current).st_mode
        if not stat.S_ISDIR(mode):
            what = "a symbolic link" if stat.S_ISLNK(mode) else "not a directory"
            raise BinError(f"{current} is {what}, so nothing is moved through it")


def _exists(path: Path) -> bool:
    """Say whether anything is at a path, without following a symbolic link.

    Only a name found missing (``ENOENT``, ``ENOTDIR``) is taken as nothing there. A path that
    can't be looked at, as in a folder this user may not search (``EACCES``) or on a failing disk
    (``EIO``), raises, so that no move is finished or undone, and no name taken as free, on a
    guess.

    Args:
        path: The path.

    Returns:
        Whether something is there.

    Raises:
        OSError: If the path can't be looked at.
    """
    try:
        os.lstat(path)
    except FileNotFoundError, NotADirectoryError:
        return False
    return True


def _regular_file(path: Path) -> os.stat_result | None:
    """Look at a file without following a symbolic link.

    Args:
        path: The file.

    Returns:
        What ``lstat`` says of it, or None when nothing is there.

    Raises:
        BinError: If something other than a regular file is there.
    """
    try:
        found = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(found.st_mode):
        raise BinError(f"{path} isn't a regular file, so it isn't moved")
    return found


def _in_bin(vault: Vault, entry: Entry) -> Path:
    """Where an entry's file waits."""
    return vault.root / BIN / str(entry.id) / Path(*_parts(entry.path))


def _at_home(vault: Vault, entry: Entry) -> Path:
    """Where an entry's file was in the vault, and goes back to."""
    return vault.root / Path(*_parts(entry.path))


# --- Records ----------------------------------------------------------------------------------


def _entry(found: tuple) -> Entry:
    """Read an entry from its ``bin`` row, as :data:`_COLUMNS` lists them."""
    entry_id, reason, state, account, path, size, sha256, removed_at = found[:8]
    written, message_row, message, links, note, purge_cut_short = found[8:]
    return Entry(
        id=entry_id,
        reason=Reason(reason),
        state=state,
        account=account,
        path=path,
        size=size,
        sha256=sha256,
        removed_at=removed_at,
        written=bool(written),
        message_row=message_row,
        message=json.loads(message) if message is not None else None,
        links=tuple(json.loads(links)) if links is not None else (),
        note=json.loads(note) if note is not None else None,
        purge_cut_short=bool(purge_cut_short),
    )


def entries(vault_db: sqlite3.Connection) -> list[Entry]:
    """List every entry, oldest first.

    Args:
        vault_db: ``vault.db``.

    Returns:
        The entries.
    """
    return [
        _entry(found)
        for found in vault_db.execute(
            f"SELECT {_COLUMNS} FROM bin ORDER BY removed_at, id"  # noqa: S608 - a constant
        )
    ]


def entry(vault_db: sqlite3.Connection, entry_id: int) -> Entry | None:
    """Read one entry.

    Args:
        vault_db: ``vault.db``.
        entry_id: Its id.

    Returns:
        The entry, or None when the bin has none of that id, as for one too large for
        ``vault.db`` to hold.
    """
    try:
        found = vault_db.execute(
            f"SELECT {_COLUMNS} FROM bin WHERE id = ?",  # noqa: S608 - a constant
            (entry_id,),
        ).fetchone()
    except OverflowError:  # More than 64 bits: no row has it.
        return None
    return _entry(found) if found is not None else None


def _read(vault_db: sqlite3.Connection, entry_id: int) -> Entry:
    """Read an entry this module has just made or changed.

    Raises:
        BinError: If it isn't there, as only another process could have done.
    """
    found = entry(vault_db, entry_id)
    if found is None:
        raise BinError(f"vault bin entry {entry_id} went while it was being moved")
    return found


def _cutoff(older_than: timedelta, now: datetime | None) -> int:
    """The latest time an entry may have come in to be purged, in Unix seconds.

    Raises:
        ValueError: If ``older_than`` is negative.
    """
    if older_than < timedelta(0):
        raise ValueError(f"a retention can't be negative: {older_than}")
    return int(((now or _now()) - older_than).timestamp())


def due(vault_db: sqlite3.Connection, *, older_than: timedelta, now: datetime | None = None) -> int:
    """Count the entries a purge would delete now, and those a crash left mid-move.

    Args:
        vault_db: ``vault.db``.
        older_than: The retention period.
        now: The time; the current time when None.

    Returns:
        How many there are: none means a purge has nothing to do.
    """
    (count,) = vault_db.execute(
        "SELECT (SELECT count(*) FROM bin WHERE state = 'held' AND removed_at <= ?) "
        "+ (SELECT count(*) FROM bin WHERE state IS NOT 'held')",
        (_cutoff(older_than, now),),
    ).fetchone()
    return count


def _message_row(vault_db: sqlite3.Connection, parts: tuple[str, ...]) -> int | None:
    """Find the ``messages`` row that records the file at a path, if one does.

    Only a file under ``Maildir/`` has one: its account's folder, by the folder's directory,
    and its file name. The directory is compared composed, as a disk that lists names
    decomposed (HFS+, exFAT, FAT32) may spell it the other way; the vault gives siblings that
    such a disk would take for one directory names that differ composed too (D2).
    """
    if parts[0] != MAILDIR or len(parts) < 5:
        return None
    wanted = _composed("/".join(parts[2:-2]))
    for folder_id, path in vault_db.execute(
        "SELECT id, path FROM folders WHERE account = ?", (parts[1],)
    ).fetchall():
        if _composed(path) == wanted:
            found = vault_db.execute(
                "SELECT id FROM messages WHERE folder_id = ? AND file_name = ?",
                (folder_id, parts[-1]),
            ).fetchone()
            if found is not None:
                return found[0]
    return None


def _composed(path: str) -> str:
    """Spell a path with its characters composed (NFC), to compare it with another."""
    return unicodedata.normalize("NFC", path)


def _new_entry(vault: Vault, vault_db: sqlite3.Connection, values: Mapping[str, object]) -> int:
    """Record a new entry, as moving, under an id whose directory isn't in ``.bin/``.

    AUTOINCREMENT gives no id twice, but a ``vault.db`` made again, as by ``rebuild-index``
    after the old one was lost, starts again above the ids it recorded again
    (:func:`record_again`), while ``.bin/`` may hold directories of the old one's that it
    couldn't record: an id whose directory is there is passed over.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        values: The entry's columns.

    Returns:
        Its id.
    """
    (entry_id,) = _new_entries(vault, vault_db, [values])
    return entry_id


def _new_entries(
    vault: Vault, vault_db: sqlite3.Connection, rows: Sequence[Mapping[str, object]]
) -> list[int]:
    """Record new entries, as moving, in one transaction, each as :func:`_new_entry` records
    one: a batch of copies (:func:`put_copies`, #339). None makes no transaction.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        rows: Each entry's columns.

    Returns:
        Their ids, in order.
    """
    if not rows:
        return []
    with transaction(vault_db):
        return [_insert_entry(vault, vault_db, values) for values in rows]


def _insert_entry(vault: Vault, vault_db: sqlite3.Connection, values: Mapping[str, object]) -> int:
    """Insert an entry's row, in the caller's transaction, under an id whose directory isn't in
    ``.bin/`` (:func:`_new_entry`)."""
    columns = ", ".join(values)
    marks = ", ".join(f":{name}" for name in values)
    while True:
        cursor = vault_db.execute(
            f"INSERT INTO bin ({columns}) VALUES ({marks})",  # noqa: S608 - our own names
            dict(values),
        )
        entry_id = cursor.lastrowid
        if entry_id is None:
            raise sqlite3.DatabaseError("an INSERT made no row")
        if not _exists(vault.root / BIN / str(entry_id)):
            return entry_id
        logger.warning("Passed over vault bin id %d: its directory is there already", entry_id)
        vault_db.execute("DELETE FROM bin WHERE id = ?", (entry_id,))


def _forget(vault: Vault, vault_db: sqlite3.Connection, entry: Entry) -> None:
    """Take back an entry whose file never moved: drop its row, and the directories made for it."""
    with transaction(vault_db):
        vault_db.execute("DELETE FROM bin WHERE id = ?", (entry.id,))
    _prune(vault, entry)


def _end_put(vault: Vault, vault_db: sqlite3.Connection, entry: Entry) -> None:
    """End a move into the bin: the file's row, if it had one, leaves ``messages`` with it.

    The row is read in the same transaction that deletes it, with the ids of the journal's items
    that link it (D2), which the delete unlinks, so the entry holds the row exactly as it last
    was. A file removed from the vault records the server copies it stood for in the same
    transaction (:func:`_record_removal`). The entry's record goes beside its file within it too,
    written and flushed before the entry counts as held (#130): if it can't be, the transaction
    is undone, and the entry stays moving, for the next recovery to finish.

    Raises:
        OSError: If the record can't be written; nothing in ``vault.db`` changes.
    """
    with transaction(vault_db):
        message = links = None
        if entry.message_row is not None:
            cursor = vault_db.execute("SELECT * FROM messages WHERE id = ?", (entry.message_row,))
            found = cursor.fetchone()
            if found is not None:
                names = [column[0] for column in cursor.description]
                values = dict(zip(names, found, strict=True))
                message = json.dumps(values, sort_keys=True)
                linked = [
                    item
                    for (item,) in vault_db.execute(
                        "SELECT id FROM job_items WHERE message = ? ORDER BY id",
                        (entry.message_row,),
                    )
                ]
                links = json.dumps(linked)
                vault_db.execute("DELETE FROM messages WHERE id = ?", (entry.message_row,))
                if entry.reason == Reason.REMOVED:
                    _record_removal(vault_db, entry, values, linked)
        vault_db.execute(
            "UPDATE bin SET message = ?, links = ? WHERE id = ?", (message, links, entry.id)
        )
        _write_record(vault, _record_of(vault_db, entry.id))
        vault_db.execute(
            "UPDATE bin SET state = 'held', record_current = 1 WHERE id = ?", (entry.id,)
        )


def _end_restore(vault_db: sqlite3.Connection, entry: Entry) -> int | None:
    """End a restore: the file's row goes back into ``messages``, and the entry leaves the bin.

    The row keeps its old id while no row has taken it; the journal's items that linked it, and
    link nothing else since, link it again. The records of what the removal took out of the
    vault go in the same transaction (#124): the message is in the vault again.

    Returns:
        The row's id, or None for a file that had none.

    Raises:
        sqlite3.IntegrityError: If ``vault.db`` records the message again; nothing changes.
    """
    with transaction(vault_db):
        row_id = None
        if entry.message is not None:
            known = {column[1] for column in vault_db.execute("PRAGMA table_info(messages)")}
            values = {name: value for name, value in entry.message.items() if name in known}
            taken = vault_db.execute(
                "SELECT 1 FROM messages WHERE id = ?", (values.get("id"),)
            ).fetchone()
            if taken is not None:
                del values["id"]
            columns = ", ".join(f'"{name}"' for name in values)
            marks = ", ".join("?" for _ in values)
            cursor = vault_db.execute(
                f"INSERT INTO messages ({columns}) VALUES ({marks})",  # noqa: S608 - its columns
                tuple(values.values()),
            )
            row_id = cursor.lastrowid
            vault_db.execute(
                "UPDATE job_items SET message = ? WHERE message IS NULL "
                "AND id IN (SELECT value FROM json_each(?))",
                (row_id, json.dumps(list(entry.links))),
            )
        drop_removals(vault_db, (entry.id,))
        vault_db.execute("DELETE FROM bin WHERE id = ?", (entry.id,))
    return row_id


def _recorded_again(vault_db: sqlite3.Connection, message: Mapping[str, object]) -> bool:
    """Say whether ``vault.db`` records an entry's message again, as after it was archived
    again: by its place, its folder's row with its file name or its UIDVALIDITY and UID, or by
    its account's X-GM-MSGID. Those are the keys :func:`_end_restore` refuses to record twice
    (``messages``' ``UNIQUE`` constraints); this only reads.

    Args:
        vault_db: ``vault.db``.
        message: The entry's ``messages`` row, as it left.
    """
    if vault_db.execute(
        "SELECT 1 FROM messages WHERE folder_id = ? AND (file_name = ? "
        "OR (uidvalidity = ? AND uid = ?))",
        (
            message.get("folder_id"),
            message.get("file_name"),
            message.get("uidvalidity"),
            message.get("uid"),
        ),
    ).fetchone():
        return True
    return (
        message.get("gm_msgid") is not None
        and vault_db.execute(
            "SELECT 1 FROM messages WHERE account = ? AND gm_msgid = ?",
            (message.get("account"), message.get("gm_msgid")),
        ).fetchone()
        is not None
    )


def _conflict(vault: Vault, vault_db: sqlite3.Connection, entry: Entry) -> str | None:
    """Say why the vault can't take an entry back as it was, if it can't.

    ``vault.db`` tells whether its folder's directory is recorded otherwise, and whether the
    message is recorded again, by its place or by its X-GM-MSGID. Another file of the account
    with the same bytes stands in the way only while it holds them on the disk (D2): a regular
    file at its row's path, of the length its row records, whose bytes have the sha256 its row
    records, as a removal tells one that keeps a message (:mod:`mail_archive.core.removal`).
    One rewritten to other bytes, or gone, doesn't, so the bin's copy, which may be the
    account's one whole file of those bytes, can go back (#215). One that can't be looked at or
    read may hold them, so it stands in the way, named, until it can be read: the vault keeps
    one file for the same bytes, and a guess could put a second beside it.

    Returns:
        Why, or None when nothing stands in the way.
    """
    message = entry.message
    again = "your vault holds this message again, as after it was archived again"
    if message is not None:
        folder = vault_db.execute(
            "SELECT account, path FROM folders WHERE id = ?", (message.get("folder_id"),)
        ).fetchone()
        parts = _parts(entry.path)
        if folder is None or (
            (MAILDIR, folder[0], _composed(folder[1]))
            != (parts[0], parts[1], _composed("/".join(parts[2:-2])))
        ):
            return "vault.db no longer records its folder's directory as it did"
        if _recorded_again(vault_db, message):
            return again
    if entry.account is None:
        return None
    # The bytes as they came in, and those its row says the server sent, which differ only for
    # a file that changed on disk before it was removed.
    recorded = message.get("sha256") if message is not None else None
    twins = vault_db.execute(
        "SELECT f.path, m.file_name, m.size, m.sha256 FROM messages m "
        "JOIN folders f ON f.id = m.folder_id WHERE m.account = ? AND m.sha256 IN (?, ?) "
        "AND m.missing_since IS NULL ORDER BY m.id",
        (entry.account, entry.sha256, recorded),
    ).fetchall()
    unread = None
    for folder_path, file_name, size, sha256 in twins:
        where = f"{MAILDIR}/{entry.account}/{folder_path}/cur/{file_name}"
        try:
            if sha256_file(vault.root / where, size=size) == sha256:
                return (
                    "your vault holds the same bytes again, in another file, and it keeps one "
                    "file for the same bytes"
                )
        except FileNotFoundError, NotADirectoryError, NotRegularFile:
            continue  # Gone, or nothing that holds bytes, as a FIFO or a symbolic link.
        except OSError as error:
            unread = unread or f"{where} ({error.strerror or error})"
    if unread is not None:
        return (
            f"another file of your vault, {unread}, can't be read to tell whether it holds the "
            "same bytes, and your vault keeps one file for the same bytes"
        )
    return None


# --- What was removed from the vault ----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RemovedMail:
    """The server copies of an account's mail the user has removed from the vault (#124).

    An archive of a folder, an account or a date range, and anything automatic, skips these
    while the server still has them, so that mail taken out of the vault isn't saved again. An
    archive of the message itself, or of a selection that holds it, saves it again instead, and
    drops its records (:func:`drop_removals`), as restoring its entry does.

    Attributes:
        by_copy: The removal each copy belongs to, by its folder's levels (:func:`_levels`), its
            UIDVALIDITY and its UID.
        by_gm_msgid: The removal each Gmail message belongs to, by its X-GM-MSGID, which
            survives a UIDVALIDITY change.
    """

    by_copy: Mapping[tuple[str, int, int], int] = field(default_factory=dict)
    by_gm_msgid: Mapping[int, int] = field(default_factory=dict)

    def __bool__(self) -> bool:
        """Whether the account has mail removed from the vault at all."""
        return bool(self.by_copy or self.by_gm_msgid)

    def removal(
        self,
        folder: str,
        delimiter: str | None,
        uidvalidity: int,
        uid: int,
        gm_msgid: int | None = None,
    ) -> int | None:
        """Say which removal took a server copy out of the vault, if one did.

        Args:
            folder: Its folder's name, as sync lists it.
            delimiter: That folder's hierarchy delimiter.
            uidvalidity: The folder's UIDVALIDITY.
            uid: The message's UID.
            gm_msgid: Its X-GM-MSGID on Gmail, else None.

        Returns:
            The id of the bin entry that removal made, which groups the copies it covered; or
            None when the copy was never removed.
        """
        if gm_msgid is not None and gm_msgid in self.by_gm_msgid:
            return self.by_gm_msgid[gm_msgid]
        levels = _levels(folder, delimiter)
        if levels is None:
            return None
        return self.by_copy.get((levels, uidvalidity, uid))


def _levels(folder: str, delimiter: str | None) -> str | None:
    """Key a server folder by its name's levels, as ``removed_mail`` records them.

    The levels are composed (NFC), as :func:`_composed` composes a path, so that a folder a
    disk spells decomposed is the same folder here.

    Args:
        folder: The folder's name.
        delimiter: The server's hierarchy delimiter.

    Returns:
        The levels as JSON, or None for a name with an empty level, which no vault file can
        have come from.
    """
    try:
        segments = folder_segments(folder, delimiter)
    except ValueError:
        return None
    return _composed(json.dumps(list(segments), ensure_ascii=False, separators=(",", ":")))


def removed_mail(vault_db: sqlite3.Connection, account: str) -> RemovedMail:
    """Read what the user has removed from an account's vault, for an archive's planning (#124).

    Args:
        vault_db: ``vault.db``.
        account: The account id.

    Returns:
        Each server copy a removed file stood for, with the removal that took it out.
    """
    by_copy: dict[tuple[str, int, int], int] = {}
    by_gm_msgid: dict[int, int] = {}
    for entry_id, segments, uidvalidity, uid, gm_msgid in vault_db.execute(
        "SELECT entry, segments, uidvalidity, uid, gm_msgid FROM removed_mail "
        "WHERE account = ? ORDER BY id",
        (account,),
    ):
        by_copy[(_composed(segments), uidvalidity, uid)] = entry_id
        if gm_msgid is not None:
            by_gm_msgid[gm_msgid] = entry_id
    return RemovedMail(by_copy, by_gm_msgid)


def drop_removals(vault_db: sqlite3.Connection, removals: Collection[int]) -> int:
    """Drop the records of some removals, as mail archived by hand, or restored, needs (#124).

    Every copy a removal covered goes, not only the one archived: the file stood for all of
    them (D2, "Copies with the same bytes"), and the message is in the vault again. An entry
    still in the bin whose records went has its record beside its file written again by the
    next bin operation, as it no longer says what ``vault.db`` does (#130).

    Args:
        vault_db: ``vault.db``, in the caller's transaction.
        removals: The ids of the bin entries those removals made.

    Returns:
        How many records went.
    """
    if not removals:
        return 0
    ids = json.dumps(sorted(removals))
    vault_db.execute(
        "UPDATE bin SET record_current = 0 WHERE id IN "
        "(SELECT entry FROM removed_mail WHERE entry IN (SELECT value FROM json_each(?)))",
        (ids,),
    )
    return vault_db.execute(
        "DELETE FROM removed_mail WHERE entry IN (SELECT value FROM json_each(?))", (ids,)
    ).rowcount


def _record_removal(
    vault_db: sqlite3.Connection,
    entry: Entry,
    message: Mapping[str, object],
    links: Collection[int],
) -> None:
    """Record the server copies a file removed from the vault stood for (#124).

    They are the copy the file's ``messages`` row named, and the ones the journal's items
    linked to that row (D2): one record each, under the entry the removal made, which groups
    them. A file of mail with no server copy, such as an import or a local draft, records
    nothing.

    Args:
        vault_db: ``vault.db``, in the transaction that makes the entry.
        entry: The entry; its account and the time it came in go into each record.
        message: The ``messages`` row as it last was, by column.
        links: The ids of the ``job_items`` that linked that row.
    """
    if entry.account is None:
        return  # Not a file of an account's Maildir, so no server has its copies.
    copies: dict[tuple[str, int, int], int | None] = {}
    uidvalidity, uid = message.get("uidvalidity"), message.get("uid")
    if isinstance(uidvalidity, int) and isinstance(uid, int):
        found = vault_db.execute(
            "SELECT segments FROM folders WHERE id = ?", (message.get("folder_id"),)
        ).fetchone()
        if found is not None:
            gm_msgid = message.get("gm_msgid")
            copies[(_composed(found[0]), uidvalidity, uid)] = (
                gm_msgid if isinstance(gm_msgid, int) else None
            )
    for folder, delimiter, item_uidvalidity, item_uid, item_gm_msgid in vault_db.execute(
        "SELECT folder, delimiter, uidvalidity, uid, gm_msgid FROM job_items "
        "WHERE id IN (SELECT value FROM json_each(?))",
        (json.dumps(sorted(links)),),
    ).fetchall():
        levels = _levels(folder, delimiter)
        if levels is not None:
            copies[(levels, item_uidvalidity, item_uid)] = item_gm_msgid
    vault_db.executemany(
        "INSERT INTO removed_mail (entry, account, segments, uidvalidity, uid, gm_msgid, "
        "removed_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (entry.id, entry.account, segments, uidvalidity, uid, gm_msgid, entry.removed_at)
            for (segments, uidvalidity, uid), gm_msgid in copies.items()
        ],
    )


# --- Into the bin -----------------------------------------------------------------------------


def remove(
    vault: Vault, vault_db: sqlite3.Connection, message_row: int, *, now: datetime | None = None
) -> Entry:
    """Remove a vault file from the vault, to the bin, with the row that records it.

    The file is removed for every copy it stands for (D2): the journal's items that linked its
    row link nothing until it is restored.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        message_row: The file's row in ``messages``.
        now: When it is removed; the current time when None.

    Returns:
        Its entry.

    Raises:
        BinError: If the row isn't there, its file is missing, changed while it was read, or
            can't be moved; the vault is then as it was.
        VaultGone: If the vault's directory or marker is gone.
        OSError: If the file can't be read or moved; or its record written once it has moved,
            which leaves the entry moving, for the next bin operation to finish (#130).
    """
    recover(vault, vault_db)
    found = vault_db.execute(
        "SELECT m.account, f.path, m.file_name, m.missing_since FROM messages m "
        "JOIN folders f ON f.id = m.folder_id WHERE m.id = ?",
        (message_row,),
    ).fetchone()
    if found is None:
        raise BinError(f"vault.db has no message {message_row}, so nothing was removed")
    account, folder_path, file_name, missing_since = found
    path = "/".join((MAILDIR, account, *folder_path.split("/"), "cur", file_name))
    if missing_since is not None:
        raise BinError(f"{path} is missing, as rebuild-index found, so nothing was removed")
    return _move_in(vault, vault_db, _parts(path), Reason.REMOVED, message_row, None, now)


def put(
    vault: Vault,
    vault_db: sqlite3.Connection,
    path: Path | str,
    reason: Reason,
    *,
    note: Mapping[str, object] | None = None,
    now: datetime | None = None,
) -> Entry:
    """Move a file of the vault into the bin, as a draft's superseded revision goes (#20).

    The ``messages`` row that records the file, if one does, goes with it, as :func:`remove`
    takes it.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        path: The file: absolute, inside the vault, or relative to it, such as
            ``Local/work/Drafts/cur/L0123456789abcdef:2,D.eml``.
        reason: Why it goes.
        note: What to record about it, as JSON.
        now: When it goes; the current time when None.

    Returns:
        Its entry.

    Raises:
        BinError: If it isn't a message file in the vault, changed while it was read, or can't
            be moved; the vault is then as it was.
        VaultGone: If the vault's directory or marker is gone.
        OSError: If the file can't be read or moved; or its record written once it has moved,
            which leaves the entry moving, for the next bin operation to finish (#130).
    """
    recover(vault, vault_db)
    parts = _parts(_relative(vault, path))
    return _move_in(vault, vault_db, parts, reason, _message_row(vault_db, parts), note, now)


def _move_in(
    vault: Vault,
    vault_db: sqlite3.Connection,
    parts: tuple[str, ...],
    reason: Reason,
    message_row: int | None,
    note: Mapping[str, object] | None,
    now: datetime | None,
) -> Entry:
    """Move a file into the bin, in two transactions around the rename (module docstring).

    The length and sha256 its entry records are taken from the one descriptor that found it a
    regular file, after a look by its name found one there, so the two describe the same bytes,
    whatever happens at its name meanwhile; a file whose length changes while it is read is
    refused, and nothing moves (#309).
    """
    check_vault_present(vault.root)
    source = vault.root / Path(*parts)
    try:
        _check_levels(vault.root, parts[:-1])
        found = _regular_file(source)
    except FileNotFoundError:
        found = None
    if found is None:
        raise BinError(f"{source} isn't there, so nothing was removed")
    measured = size_and_sha256(source)
    if measured is None:
        raise BinError(f"{source} changed while it was read, so nothing was removed; try again")
    size, sha256 = measured
    values = {
        "reason": str(reason),
        "account": _account(parts),
        "path": "/".join(parts),
        "size": size,
        "sha256": sha256,
        "removed_at": int((now or _now()).timestamp()),
        "message_row": message_row,
        "note": json.dumps(dict(note), sort_keys=True) if note is not None else None,
    }
    made = _read(vault_db, _new_entry(vault, vault_db, values))
    target = _in_bin(vault, made)
    try:
        _make_flushed(vault, target.parent)
        if _exists(target):  # Its directory is new; checked all the same.
            raise BinError(f"{target} is taken, so nothing was removed")
        os.rename(source, target)
    except BaseException as error:
        _settle_now(vault, vault_db, made)
        if isinstance(error, OSError) and error.errno == errno.EXDEV:
            raise BinError(
                f"{source} is on another disk than the vault's .bin/, so it can't be moved "
                "there; nothing was removed"
            ) from None
        raise
    fsync_directory(source.parent)
    fsync_directory(target.parent)
    _end_put(vault, vault_db, made)
    held = _read(vault_db, made.id)
    logger.info("Moved a vault file into the bin as entry %d (%s)", held.id, held.reason)
    return held


def _make_flushed(vault: Vault, directory: Path) -> None:
    """Make the directory a move puts a file in, and flush in its parent each level of it that
    was there already, once a move, before the file goes in (#215).

    :func:`~mail_archive.core.vault._make_directories` flushes each level it makes. One it finds
    may be one an earlier run made, then stopped or failed before it flushed its name; on exFAT
    or FAT32, which a vault on an external drive may use (D2), nothing else orders that name
    before the move, so a power cut could lose the level, and the file the move put in it,
    while ``vault.db`` records the file there.

    Raises:
        VaultGone: If the vault's directory or marker is gone.
        VaultError: If a level is a symbolic link, or not a directory.
        OSError: If a level can't be made or flushed.
    """
    for level in _make_directories(directory, vault.root):
        fsync_directory(level.parent)


def _settle_now(vault: Vault, vault_db: sqlite3.Connection, made: Entry) -> None:
    """Finish or undo a move that an error cut short, by where its file is, as :func:`recover`
    would: the rename may have happened just before the error. A failure to do so is logged,
    and left to the next bin operation."""
    try:
        _settle(vault, vault_db, made, set())
    except Exception:
        logger.exception("Couldn't settle vault bin entry %d; the next bin operation will", made.id)


def put_bytes(
    vault: Vault,
    vault_db: sqlite3.Connection,
    data: bytes,
    *,
    path: str,
    reason: Reason = Reason.DELETED,
    note: Mapping[str, object] | None = None,
    now: datetime | None = None,
) -> Entry:
    """Keep one copy of bytes the vault doesn't hold in the bin, alone.

    The file is written below its entry's directory, flushed to the disk, and read back before
    the entry is held: a copy that reads back other bytes, or whose writing a crash cuts
    short, never becomes an entry. Its record goes beside it then, before the entry is held
    too (#130). Each step's flush is a full one, so a copy costs several, and two transactions;
    a plain delete keeps its copies of plain-deleted mail (#9) through :func:`put_copies`
    instead, which shares those among a batch's copies (#339).

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        data: The bytes, exactly as the server sent them.
        path: Where the file would be in the vault, relative to it, and where restoring puts
            it, such as ``Maildir/work/INBOX/cur/1700000001-5:2,S.eml``.
        reason: Why it is kept.
        note: What to record about it, as JSON, such as its folder and UID.
        now: When it is kept; the current time when None.

    Returns:
        Its entry.

    Raises:
        BinError: If the path isn't a message file's, or the copy reads back other bytes;
            nothing is then kept.
        VaultGone: If the vault's directory or marker is gone.
        OSError: If the copy, or its record, can't be written; nothing is then kept.
    """
    recover(vault, vault_db)
    check_vault_present(vault.root)
    parts = _parts(path)
    digest = hashlib.sha256(data).hexdigest()
    values = {
        "reason": str(reason),
        "account": _account(parts),
        "path": "/".join(parts),
        "size": len(data),
        "sha256": digest,
        "removed_at": int((now or _now()).timestamp()),
        "written": 1,
        "note": json.dumps(dict(note), sort_keys=True) if note is not None else None,
    }
    made = _read(vault_db, _new_entry(vault, vault_db, values))
    target = _in_bin(vault, made)
    try:
        _make_flushed(vault, target.parent)
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as file:
            file.write(data)
            file.flush()
            full_fsync(file.fileno())
        fsync_directory(target.parent)
        if sha256_file(target) != digest:
            raise BinError(f"{target} reads back other bytes than were written; nothing was kept")
        _write_record(vault, _record_of(vault_db, made.id))
    except BaseException:
        try:
            _discard(vault, vault_db, made)
        except Exception:
            logger.exception(
                "Couldn't clear vault bin entry %d; the next bin operation will", made.id
            )
        raise
    with transaction(vault_db):
        vault_db.execute(
            "UPDATE bin SET state = 'held', record_current = 1 WHERE id = ?", (made.id,)
        )
    return _read(vault_db, made.id)


def _discard(vault: Vault, vault_db: sqlite3.Connection, made: Entry) -> None:
    """Clear a copy whose writing didn't finish: its file, if any, and its entry.

    Raises:
        OSError: If the file can't be deleted, or was but its delete couldn't be flushed
            (:class:`_Unflushed`); the entry is then left, for the next recovery to clear (#201).
    """
    _delete(vault, made)
    _forget(vault, vault_db, made)


@dataclass(frozen=True, slots=True)
class Copy:
    """Bytes the vault doesn't hold, to keep in the bin as an entry of their own, as a plain
    delete keeps those of mail that was never archived (:func:`put_copies`, #339).

    Attributes:
        data: The bytes, exactly as the server sent them.
        path: Where the file would be in the vault, relative to it, and where restoring puts
            it, such as ``Maildir/work/INBOX/cur/1700000001-5:2,S.eml``.
        reason: Why it is kept.
        note: What to record about it, as JSON, such as its folder and UID.
    """

    data: bytes
    path: str
    reason: Reason = Reason.DELETED
    note: Mapping[str, object] | None = None


def put_copies(
    vault: Vault,
    vault_db: sqlite3.Connection,
    copies: Sequence[Copy],
    *,
    now: datetime | None = None,
) -> list[Entry | Exception]:
    """Keep copies of bytes the vault doesn't hold in the bin, as a batch: a plain delete keeps
    those of the mail it deletes so (#9, #339).

    Each copy becomes an entry as :func:`put_bytes` makes one, and what :func:`put_bytes`
    promises holds for each: its bytes and its record (#130) are on the disk, and it has read
    back whole, before its entry is held; one that reads back other bytes, or whose writing a
    crash cuts short, never becomes an entry; and the next bin operation's recovery keeps each
    copy a crash left that reads back whole, and clears the rest, flushing what it settles
    (#148, #201). What the copies share is the rest: one recovery, one transaction that records
    every entry, moving, and one that holds them, and full flushes once a batch rather than
    several a copy. In order:

    1. Each entry's directory, ``.bin/<id>/``, and the levels of its path below it are made, and
       each level's name is handed to the drive in its parent (``fsync()``): the vault's
       directory, for ``.bin/``, and ``.bin/`` itself once for the batch (#215), each level of
       an entry's own once.
    2. Each copy is written, in a file the write makes, then handed to the drive with its name,
       and read back.
    3. The record of each copy that read back whole is written under its temporary name, and
       handed to the drive.
    4. A full flush of ``.bin/`` (:func:`full_fsync`): every byte and name handed to the drive
       so far is on the disk, each record's bytes before the record takes its name.
    5. Each record takes its name, and its entry's directory is handed to the drive again.
    6. A second full flush, and one transaction holds every entry.

    That rests on what ``F_FULLFSYNC`` does on macOS: a plain ``fsync()`` hands data to the
    drive only, and ``F_FULLFSYNC`` on one descriptor asks the drive to write out its whole
    cache, so "data that had been fsync'd on the same device before is guaranteed to be
    persisted when this call returns" (fcntl(2)). A file system that can't do it, as an exFAT
    drive may not, gets a plain ``fsync()`` there, as it does for every flush of
    :func:`put_bytes`. On Linux, Python offers no call that hands data to the drive alone:
    ``fsync()`` itself has ext4, XFS and Btrfs send the drive a cache flush, so there each copy,
    its record and each directory a name went into keep a full flush of their own, and the
    batch saves the commits, the recoveries and the shared directories' flushes. Since every
    level's name is handed to the drive before anything is written below it, the recovery that
    keeps a copy a crash left, flushing it and its directory with ``F_FULLFSYNC``, puts those
    names on the disk too, as it would those of a copy :func:`put_bytes` was writing (#215).

    A copy that can't be kept is left out alone: one whose path isn't a message file's, whose
    directory, file or record can't be made, written or handed to the drive, or that reads
    back other bytes. Its entry is cleared at once, as :func:`put_bytes` clears its own, and
    the other copies go on. An error no copy can get past, at the vault's directory, at
    ``.bin/`` or at a full flush, clears every copy not yet held, and raises.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        copies: The copies, in the order their entries are made.
        now: When they are kept; the current time when None.

    Returns:
        For each copy, in order, its entry, held; or why it was left out: a :class:`BinError`,
        a :class:`~mail_archive.core.vault.VaultError` or an :class:`OSError`.

    Raises:
        VaultGone: If the vault's directory or marker is gone; nothing is then kept.
        OSError: If the vault's directory or ``.bin/`` can't be handed to the drive, or a full
            flush fails; nothing is then kept.
        sqlite3.Error: If ``vault.db`` can't record the entries, or hold them. Those a hold
            that failed leaves moving are on the disk, whole, for the next bin operation's
            recovery to keep, as :func:`put_bytes` leaves one.
    """
    recover(vault, vault_db)
    check_vault_present(vault.root)
    removed_at = int((now or _now()).timestamp())
    left_out: dict[int, Exception] = {}
    rows: dict[int, dict[str, object]] = {}
    for index, copy in enumerate(copies):
        try:
            parts = _parts(copy.path)
        except BinError as error:
            left_out[index] = error
            continue
        rows[index] = {
            "reason": str(copy.reason),
            "account": _account(parts),
            "path": "/".join(parts),
            "size": len(copy.data),
            "sha256": hashlib.sha256(copy.data).hexdigest(),
            "removed_at": removed_at,
            "written": 1,
            "note": json.dumps(dict(copy.note), sort_keys=True) if copy.note is not None else None,
        }
    ids = _new_entries(vault, vault_db, list(rows.values()))
    made = {index: _read(vault_db, entry_id) for index, entry_id in zip(rows, ids, strict=True)}
    try:
        _write_copies(vault, vault_db, copies, made, left_out)
    except BaseException:
        for index, entry in made.items():
            if index not in left_out:
                _clear(vault, vault_db, entry)
        raise
    written = [(entry.id,) for index, entry in made.items() if index not in left_out]
    if written:
        with transaction(vault_db):
            vault_db.executemany(
                "UPDATE bin SET state = 'held', record_current = 1 WHERE id = ?", written
            )
    return [
        left_out[index] if index in left_out else _read(vault_db, made[index].id)
        for index in range(len(copies))
    ]


def _write_copies(
    vault: Vault,
    vault_db: sqlite3.Connection,
    copies: Sequence[Copy],
    made: Mapping[int, Entry],
    left_out: dict[int, Exception],
) -> None:
    """Take steps 1 to 5 of :func:`put_copies`, and its second full flush.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        copies: The copies.
        made: Each copy's entry, moving, by its place in ``copies``.
        left_out: Why each copy was left out, by its place; each this leaves out is added, its
            entry cleared.

    Raises:
        VaultGone: If the vault's directory or marker is gone.
        OSError: If the vault's directory or ``.bin/`` can't be handed to the drive, or a full
            flush fails.
        sqlite3.Error: If ``vault.db`` can't be read.
    """

    def going() -> list[tuple[int, Entry]]:
        return [(index, entry) for index, entry in made.items() if index not in left_out]

    def leave_out(index: int, error: Exception) -> None:
        left_out[index] = error
        _clear(vault, vault_db, made[index])

    levels: dict[int, list[Path]] = {}
    for index, entry in going():  # 1.
        parts = _parts(entry.path)
        own = vault.root / BIN / str(entry.id)
        try:
            _make_directories(own.joinpath(*parts[:-1]), vault.root, flush=False)
        except VaultGone:
            raise
        except (OSError, VaultError) as error:
            leave_out(index, error)
            continue
        levels[index] = [own.joinpath(*parts[:depth]) for depth in range(len(parts) - 1)]
    if not levels:
        return
    _hand_over_directory(vault.root)  # .bin/'s name, made or found.
    _hand_over_directory(vault.root / BIN)  # Each entry's own directory's.
    for index, parents in levels.items():
        try:
            for parent in parents:
                _hand_over_directory(parent)
        except OSError as error:
            leave_out(index, error)
    for index, entry in going():  # 2.
        target = _in_bin(vault, entry)
        try:
            _write_copy(target, copies[index].data)
            if sha256_file(target) != entry.sha256:
                raise BinError(
                    f"{target} reads back other bytes than were written; nothing was kept"
                )
        except (OSError, BinError) as error:
            leave_out(index, error)
    for index, entry in going():  # 3.
        try:
            _write_temporary_record(vault, _record_of(vault_db, entry.id), _hand_over)
        except (OSError, BinError) as error:
            leave_out(index, error)
    if not going():
        return
    fsync_directory(vault.root / BIN)  # 4.
    for index, entry in going():  # 5.
        try:
            _name_record(vault, str(entry.id), _hand_over)
        except OSError as error:
            leave_out(index, error)
    if going():
        fsync_directory(vault.root / BIN)  # 6.


def _write_copy(target: Path, data: bytes) -> None:
    """Write a copy of a batch in the file the write makes, and hand it, then its name, to the
    drive (:func:`put_copies`).

    Raises:
        OSError: If it can't be written or handed over, as when a file is at its path.
    """
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as file:
        file.write(data)
        file.flush()
        _hand_over(file.fileno())
    _hand_over_directory(target.parent)


def _hand_over(descriptor: int) -> None:
    """Hand an open file's or directory's changes to the drive, for a batch's full flush to put
    on the disk (:func:`put_copies`): a plain ``fsync()``, which on macOS doesn't ask the drive
    to write out its cache, as :func:`full_fsync` does; on Linux it does.

    Raises:
        OSError: If they can't be handed over.
    """
    os.fsync(descriptor)


def _hand_over_directory(directory: Path) -> None:
    """Hand a directory's names to the drive (:func:`_hand_over`). It is opened as a directory
    only, so that anything else at its path fails at once, as :func:`fsync_directory` opens one
    (#215).

    Raises:
        OSError: If it can't be opened or handed over, as when it isn't a directory.
    """
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        _hand_over(descriptor)
    finally:
        os.close(descriptor)


def _clear(vault: Vault, vault_db: sqlite3.Connection, made: Entry) -> None:
    """Clear a copy of a batch that won't be kept (:func:`_discard`), as :func:`put_bytes` clears
    its own; one that can't be is logged, and left for the next bin operation's recovery."""
    try:
        _discard(vault, vault_db, made)
    except Exception:
        logger.exception("Couldn't clear vault bin entry %d; the next bin operation will", made.id)


# --- Out of the bin ---------------------------------------------------------------------------


def restore(vault: Vault, vault_db: sqlite3.Connection, entry_id: int) -> Restored:
    """Put an entry's file back at its path in the vault, and its row back in ``vault.db``.

    The bytes are the same file's, moved back, so they are those that came in; the row is the
    one that went out, under its old id while that is free, with the journal's links to it.

    The recovery it runs first settles the move or purge a crash cut short, and deletes
    nothing: an entry whose purge was cut short with its file whole is held back, and goes
    back from there, which :attr:`Restored.held_back` says (#147), as it does for one an
    earlier bin operation held back, whose row says so (#180). A purge it finishes, its file
    gone, is named in :attr:`Restored.finished`, or in the refusal, when it is this entry's
    (#284).

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        entry_id: The entry.

    Returns:
        What it put back.

    Raises:
        BinError: If the bin has no such entry, its file isn't in the bin, the vault holds the
            message again (module docstring), or a crash or an error left it unsettled and the
            recovery couldn't settle it, as while where its file is can't be looked at (#149),
            or a purge's delete can't be flushed (#201); nothing then changes.
        VaultGone: If the vault's directory or marker is gone.
        OSError: If the file can't be moved.
    """
    settled = recover(vault, vault_db)
    check_vault_present(vault.root)
    finished = finished_purges(vault_db, settled)
    found = entry(vault_db, entry_id)
    if found is None:
        # Its own purge, cut short after its delete by a crash or a flush that failed, which
        # the recovery finished, since its file had gone; one held back would still have its row.
        if any(each.id == entry_id for each in finished):
            raise BinError(
                f"entry {entry_id}'s purge had been cut short after its file was deleted, so "
                "this finished purging it, and there is nothing to put back"
            )
        raise BinError(f"the vault bin has no entry {entry_id}")
    if found.state != HELD:
        # The recovery above couldn't settle it. A purge has only the bin to look in, so it was
        # left because that can't be looked at, or because the directory its file was deleted
        # from can't be flushed (#201); a move or a restore can be left for the first too, or
        # with its file in both places, or back at its path with other bytes (_settle).
        said = STATE_WORDS.get(found.state, STATE_WORDS[MOVING])
        where = (
            "its place in the bin can't be looked at or flushed"
            if found.state == PURGING
            else "its file is in neither place or both, or can't be looked at"
        )
        raise BinError(f"entry {entry_id} was {said}, and {where}: see mail-archive doctor")
    source, target = _in_bin(vault, found), _at_home(vault, found)
    try:
        _check_levels(vault.root, (BIN, str(found.id), *_parts(found.path)[:-1]))
        there = _regular_file(source)
    except FileNotFoundError:
        there = None
    if there is None:
        raise BinError(f"entry {entry_id}'s file isn't in the vault bin: {source}")
    if _exists(target):
        raise BinError(f"a file is at its path again, so it wasn't restored: {target}")
    why = _conflict(vault, vault_db, found)
    if why is not None:
        raise BinError(f"entry {entry_id} wasn't restored: {why}")
    with transaction(vault_db):
        vault_db.execute("UPDATE bin SET state = 'restoring' WHERE id = ?", (found.id,))
    restoring = dataclasses.replace(found, state=RESTORING)
    try:
        _make_flushed(vault, target.parent)
        if _exists(target):
            raise BinError(f"a file is at its path again, so it wasn't restored: {target}")
        os.rename(source, target)
    except BaseException:
        _settle_now(vault, vault_db, restoring)
        raise
    fsync_directory(target.parent)
    fsync_directory(source.parent)
    row = _put_back(vault, vault_db, found)
    _prune(vault, found)
    logger.info("Restored vault bin entry %d", found.id)
    return Restored(found, row, found.purge_cut_short, tuple(finished))


def _put_back(vault: Vault, vault_db: sqlite3.Connection, found: Entry) -> int | None:
    """End a restore whose file is back, or move the file to the bin again if its row can't be.

    The move back is a rename too, so both its directories are flushed before the entry is
    recorded held again (#148).

    Raises:
        BinError: If ``vault.db`` records the message again after all.
        OSError: If the file can't be moved back, or its directories flushed; the entry is
            then left restoring, as a crash would leave it.
    """
    try:
        return _end_restore(vault_db, found)
    except sqlite3.IntegrityError:
        home, waiting = _at_home(vault, found), _in_bin(vault, found)
        os.rename(home, waiting)
        fsync_directory(home.parent)
        fsync_directory(waiting.parent)
        with transaction(vault_db):
            vault_db.execute("UPDATE bin SET state = 'held' WHERE id = ?", (found.id,))
        raise BinError(
            f"entry {found.id} wasn't restored: vault.db records the message again"
        ) from None


# --- Recovering from a crash ------------------------------------------------------------------


def recover(vault: Vault, vault_db: sqlite3.Connection) -> list[Entry]:
    """Finish or undo the moves a crash left between their two transactions.

    By where each file is: a move into the bin whose file is in the bin is finished, and one
    whose file is still in the vault is undone; a restore whose file is back is finished, and
    one whose file is still in the bin is undone; a purge whose file has gone is ended, and one
    whose file is still in the bin is held back, whole, for a purge to take and report (#147),
    so that nothing but a purge deletes an entry's file. The entry's row records that, in the
    transaction that holds it back (:attr:`Entry.purge_cut_short`), so the purge that takes it
    names it whichever bin operation ran this (#180). A copy :func:`put_bytes` was writing, or
    each of a batch :func:`put_copies` was writing (#339), is kept if it reads back whole, and
    else cleared. An entry whose file is in both places, or a restore's file at its path with
    other bytes, is left as it is, for ``doctor`` to report, as is one whose place can't be
    looked at, which :func:`check` counts as a problem (#149).

    Before it records a move or a restore settled, it flushes both directories of its rename,
    which the crashed run may not have flushed, and before it keeps a copy, the copy's bytes
    and directory: each directory once, however many entries it settles there (#148). Before it
    ends a purge whose file has gone, or forgets a copy whose file has gone, it flushes the
    directory the file was deleted from, as the crashed run may have stopped between the delete
    and its flush (#201).

    Then it writes the record beside the file of each held entry whose record doesn't say what
    its row does (:func:`_write_records`, #130): one it held back, one an earlier release made,
    or one whose removal records went.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.

    Returns:
        The entries it finished, undid, ended or held back, as they were: of those a crash or a
        delete whose flush failed (#201) left purging, the ones held back still have their rows,
        which say so; the ones ended don't, as :func:`finished_purges` tells (#284).
    """
    settled = []
    flushed: set[Path] = set()
    for found in [
        _entry(row)
        for row in vault_db.execute(
            f"SELECT {_COLUMNS} FROM bin WHERE state IS NOT 'held' ORDER BY id"  # noqa: S608
        )
    ]:
        try:
            done = _settle(vault, vault_db, found, flushed)
        except (OSError, BinError) as error:
            logger.warning("Vault bin entry %d stays unsettled: %s", found.id, error)
            continue
        if done:
            settled.append(found)
    _write_records(vault, vault_db)
    return settled


def finished_purges(vault_db: sqlite3.Connection, settled: Iterable[Entry]) -> list[Entry]:
    """Pick out the purges a recovery finished, of the entries it settled (#284).

    A purge cut short after its delete, by a crash or by a flush that failed (#201), leaves its
    entry purging with its file gone. Recovery ends it once the directory the file was deleted
    from flushes (:attr:`Step.END_PURGE`), and its row goes. One whose file was whole was held
    back instead, and keeps its row, which says so (#147, #180): it isn't one of these.

    It only reads, so a bin operation can say what the recovery it ran first finished.

    Args:
        vault_db: ``vault.db``, as that recovery left it.
        settled: What it settled, as it found them (:func:`recover`).

    Returns:
        The entries, as they were, in the order it settled them.
    """
    return [each for each in settled if each.state == PURGING and entry(vault_db, each.id) is None]


def _settle(vault: Vault, vault_db: sqlite3.Connection, found: Entry, flushed: set[Path]) -> bool:
    """Finish, undo or hold back one entry's move or purge, as :func:`recover` says.

    What it does is decided first, by looking alone (:func:`_settling`), so that nothing is
    changed for an entry whose place can't be looked at.

    Before a move or a restore is recorded settled with its file in one place, both directories
    of its rename are flushed, as the crashed run may have stopped short of flushing them, and
    before a copy is kept, its bytes and its directory (#148). A restore undone with its file
    in the bin is flushed too, as :func:`_put_back` may have moved the file back. A move into
    the bin whose file never left the vault renamed nothing, and a purge held back deleted
    nothing, so nothing is flushed before they are recorded. A purge ended, and a copy cleared,
    whose file has gone, have the directory it was deleted from flushed first, as the crashed
    run may have stopped between the delete and that flush (#201); a copy cleared whose file is
    still there is flushed by :func:`_delete`, after it deletes the file. A move finished, and a
    copy kept, have their records written beside their files in the transaction that holds
    them, before it commits (#130).

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        found: The entry.
        flushed: The directories the recovery has flushed so far (:func:`_flush`).

    Returns:
        Whether it did.

    Raises:
        OSError: If where its file is can't be looked at, or it can't be moved, flushed or
            deleted, or its record written; the entry is then left for the next bin operation.
        BinError: If its path isn't a vault file's; the entry is left so too.
    """
    step, changed = _settling(vault, found)
    if step is Step.LEAVE_OTHER_BYTES:
        logger.warning("Vault bin entry %d: the file at its path has other bytes", found.id)
        return False
    if step is Step.LEAVE_BOTH:
        logger.warning("Vault bin entry %d is in the bin and at its path both", found.id)
        return False
    if step is Step.KEEP_COPY:
        # put_bytes() may have stopped before it flushed the bytes, or the copy's name. Through
        # a descriptor that finds the copy a regular file, so that nothing put at its path since
        # it was hashed, as a FIFO, is waited on (#215).
        with open_regular(_in_bin(vault, found)) as (descriptor, _):
            full_fsync(descriptor)
    _flush(flushed, *changed)
    if step is Step.HOLD_BACK:
        # Recorded with the hold, so no bin operation's own recovery is needed to tell (#180);
        # its record beside its file, which doesn't say so yet, is written after (#130).
        with transaction(vault_db):
            vault_db.execute(
                "UPDATE bin SET state = 'held', purge_cut_short = 1, record_current = 0 "
                "WHERE id = ?",
                (found.id,),
            )
    elif step is Step.KEEP_COPY:
        # Its record beside it, flushed before it counts as held, as put_bytes() writes it (#130).
        with transaction(vault_db):
            _write_record(vault, _record_of(vault_db, found.id))
            vault_db.execute(
                "UPDATE bin SET state = 'held', record_current = 1 WHERE id = ?", (found.id,)
            )
    elif step is Step.UNDO_RESTORE:  # A restore leaves its record beside it until it ends.
        with transaction(vault_db):
            vault_db.execute("UPDATE bin SET state = 'held' WHERE id = ?", (found.id,))
    elif step is Step.END_PURGE:
        with transaction(vault_db):
            vault_db.execute("DELETE FROM bin WHERE id = ?", (found.id,))
        _prune(vault, found)
    elif step is Step.CLEAR_COPY:
        _discard(vault, vault_db, found)
    elif step is Step.FINISH_MOVE:
        _end_put(vault, vault_db, found)
    elif step is Step.UNDO_MOVE:
        _forget(vault, vault_db, found)
    else:  # Step.FINISH_RESTORE
        try:
            _end_restore(vault_db, found)
        except sqlite3.IntegrityError:
            logger.warning("Vault bin entry %d: vault.db records its file again", found.id)
            return False
        _prune(vault, found)
    # A crash leaves an entry so, and so can an error, as a delete whose flush failed (#284).
    logger.info(
        "Settled vault bin entry %d, whose %s was cut short: %s",
        found.id,
        _CUT_SHORT.get(found.state, found.state),
        step,
    )
    return True


class Step(StrEnum):
    """How :func:`recover` settles an entry a crash left unsettled, by where its file is, or
    why it leaves the entry as it is; :func:`check` says which, for ``doctor`` (#218)."""

    #: A purge whose file is still in the bin: held back, whole, rather than deleted (#147),
    #: and its row marked so (#180).
    HOLD_BACK = "hold back"
    #: A purge whose file has gone: ended, its row dropped.
    END_PURGE = "end purge"
    #: A copy :func:`put_bytes` or :func:`put_copies` was writing that reads back whole: kept,
    #: and held.
    KEEP_COPY = "keep copy"
    #: One that doesn't, or isn't there: cleared.
    CLEAR_COPY = "clear copy"
    #: A move into the bin whose file is in the bin: finished.
    FINISH_MOVE = "finish move"
    #: One whose file never left the vault: undone, its entry forgotten.
    UNDO_MOVE = "undo move"
    #: A restore whose file is back at its path: finished.
    FINISH_RESTORE = "finish restore"
    #: One whose file isn't: undone, the entry held again.
    UNDO_RESTORE = "undo restore"
    #: A move or a restore whose file is in the bin and at its path both: left as it is.
    LEAVE_BOTH = "leave both"
    #: A restore whose file is back at its path with other bytes: left as it is.
    LEAVE_OTHER_BYTES = "leave other bytes"
    #: A restore whose file is back, whose row ``vault.db`` records again: left as it is, as
    #: :func:`_end_restore` refuses to record it twice. :func:`_settling` looks at files alone,
    #: so it says :attr:`FINISH_RESTORE`, and :func:`_settle` finds this out as it tries;
    #: :func:`check` tells it by reading ``vault.db`` (#218).
    LEAVE_RECORDED = "leave recorded"


#: What :func:`recover` leaves as it is, which no bin operation settles while it stays so.
_LEAVES = frozenset({Step.LEAVE_BOTH, Step.LEAVE_OTHER_BYTES, Step.LEAVE_RECORDED})


def _settling(vault: Vault, found: Entry) -> tuple[Step, tuple[Path, ...]]:
    """Decide how recovery settles an entry a crash left unsettled, by looking alone.

    Where its file is is looked at only where that decides, and only a name found missing
    counts as nothing there (:func:`_exists`). A purge, and a copy :func:`put_bytes` was
    writing, are settled by what is in the bin alone. A copy, and a restore's file back at its
    path, are read to compare their bytes, each through a descriptor that finds it a regular
    file: anything else there, as a FIFO, raises at once rather than be waited on, and the entry
    is left as one that can't be read is (#215). Nothing changes: :func:`check` decides the same
    way, to tell an entry the next bin operation settles from one it can't (#149).

    Args:
        vault: The vault.
        found: The entry.

    Returns:
        What recovery does, and the directories it flushes before it records that (#148, #201).

    Raises:
        NotRegularFile: If a file it reads isn't a regular file.
        OSError: If where its file is can't be looked at, or a file can't be read.
        BinError: If its path isn't a vault file's, as only a hand-edited ``vault.db``'s is.
    """
    in_bin = _in_bin(vault, found)
    if found.state == PURGING:
        # A delete either happened or didn't, so a name in the bin is the file as it waited.
        # It is held back, as a cut-short move with a whole file is, rather than deleted here:
        # only a purge deletes, and it says that this entry's own purge was cut short (#147).
        if _exists(in_bin):
            return Step.HOLD_BACK, ()
        return Step.END_PURGE, (_deleted_from(vault, found),)
    if found.state == MOVING and found.written:
        if not _exists(in_bin):  # Never written, or its clearing was cut short after the delete.
            return Step.CLEAR_COPY, (_deleted_from(vault, found),)
        if sha256_file(in_bin) == found.sha256:
            return Step.KEEP_COPY, (in_bin.parent,)
        return Step.CLEAR_COPY, ()  # _delete() flushes the directory after it deletes the copy.
    home = _at_home(vault, found)
    there, back = _exists(in_bin), _exists(home)
    renamed = (home.parent, in_bin.parent)
    if found.state == MOVING and there and not back:
        return Step.FINISH_MOVE, renamed
    if found.state == MOVING and not there:
        return Step.UNDO_MOVE, ()
    if found.state == RESTORING and back and not there:
        if sha256_file(home) != found.sha256:
            return Step.LEAVE_OTHER_BYTES, ()
        return Step.FINISH_RESTORE, renamed
    if found.state == RESTORING and not back:
        return Step.UNDO_RESTORE, renamed
    return Step.LEAVE_BOTH, ()


def _deleted_from(vault: Vault, found: Entry) -> Path:
    """Find the directory to flush before recovery records that an entry's file has gone (#201).

    That is the directory in the bin the file was deleted from, whose flush makes the delete
    last. Where that directory isn't there either, as it wouldn't be once :func:`_prune` had
    taken it away, it is the nearest directory above it that is, up to ``.bin/``: the one the
    highest directory removed was removed from, which a power cut could otherwise bring back
    with the file in it. Only a name found missing (``ENOENT``, ``ENOTDIR``) counts as not
    there, as :func:`_exists` takes it; a level that is there but isn't a directory, as a
    symbolic link, is passed over upward too.

    Args:
        vault: The vault.
        found: The entry, whose file isn't in the bin.

    Returns:
        The directory; ``.bin/`` itself when no level below it is there.

    Raises:
        OSError: If a level can't be looked at.
    """
    directory, top = _in_bin(vault, found).parent, vault.root / BIN
    while directory != top:
        try:
            if stat.S_ISDIR(os.lstat(directory).st_mode):
                return directory
        except FileNotFoundError, NotADirectoryError:
            pass
        directory = directory.parent
    return top


def _flush(flushed: set[Path], *directories: Path) -> None:
    """Flush the directories a cut-short move, purge or clearing changed, each once in a
    recovery (#148, #201).

    A directory the recovery has flushed already is passed over: a recovery moves nothing, so
    that flush came after every move it settles there. One that isn't there (``ENOENT``,
    ``ENOTDIR``) has no name in it to keep, and is passed over too, as a folder's directory a
    restore was cut short before making, or ``.bin/`` once it has gone; so is anything else at
    its path, as a FIFO named ``.bin``, which :func:`fsync_directory` refuses at once, as not a
    directory, rather than wait on it (#215).

    Args:
        flushed: The directories the recovery has flushed; each one this flushes is added.
        *directories: The directories.

    Raises:
        OSError: If one can't be opened or flushed.
    """
    for directory in directories:
        if directory in flushed:
            continue
        try:
            fsync_directory(directory)
        except FileNotFoundError, NotADirectoryError:
            continue
        flushed.add(directory)


# --- Purging ----------------------------------------------------------------------------------


def purge(
    vault: Vault,
    vault_db: sqlite3.Connection,
    *,
    older_than: timedelta,
    now: datetime | None = None,
    deadline: float | None = None,
    stop: threading.Event | None = None,
) -> PurgeReport:
    """Delete the entries that have waited for the retention period, oldest first.

    An entry is due once it has waited ``older_than``: one removed 30 days ago to the second is
    due under a 30-day retention, and one removed a second later isn't. Each is marked purging,
    its file deleted (:func:`_delete`), and its row dropped. A crash in between leaves the mark,
    and a recovery holds such an entry back while its file is whole, and marks its row so: the
    one this runs first, or an earlier bin operation's, such as a restore of another entry.
    :attr:`PurgeReport.held_back` names every entry so marked, rather than taking it for
    unstarted, and this purge deletes those that are due (#147, #180).

    A delete whose directory can't be flushed after it leaves the mark as such a crash would,
    rather than holding the entry again as if its file were whole: its file has gone, but a
    power cut could bring it back. The next bin operation's recovery ends that purge once it
    can flush the directory, or holds the entry back if its file did come back (#201). Such an
    entry is in :attr:`PurgeReport.unflushed`, with why the flush failed, apart from those it
    couldn't delete, which stay held (#284).

    A purge cut short after its delete, by a crash or by such a flush, that the recovery this
    runs first ends is in :attr:`PurgeReport.finished` (:func:`finished_purges`, #284), so the
    purge that finishes it says so.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        older_than: The retention period; ``timedelta(0)`` purges every entry.
        now: The time; the current time when None.
        deadline: A :func:`time.monotonic` time after which it starts no other entry.
        stop: Set to ask it to start no other entry.

    Returns:
        What it did.

    Raises:
        ValueError: If ``older_than`` is negative.
        VaultGone: If the vault's directory or marker is gone.
    """
    cutoff = _cutoff(older_than, now)
    settled = recover(vault, vault_db)
    check_vault_present(vault.root)
    # A cut-short purge whose file had gone was ended, and its row with it, which is named as
    # finished (#284); one whose file was held back, by that recovery or an earlier one, is
    # marked so, and is a purge's to take (#147, #180). One the recovery couldn't settle is no
    # purge's to take, and isn't named.
    report = PurgeReport(
        held_back=[
            _entry(row)
            for row in vault_db.execute(
                f"SELECT {_COLUMNS} FROM bin WHERE purge_cut_short = 1 "  # noqa: S608
                "AND state = 'held' ORDER BY removed_at, id"
            )
        ],
        finished=finished_purges(vault_db, settled),
    )
    found = [
        _entry(row)
        for row in vault_db.execute(
            f"SELECT {_COLUMNS} FROM bin WHERE state = 'held' AND removed_at <= ? "  # noqa: S608
            "ORDER BY removed_at, id",
            (cutoff,),
        )
    ]
    for index, each in enumerate(found):
        if (deadline is not None and time.monotonic() >= deadline) or (
            stop is not None and stop.is_set()
        ):
            report.left = len(found) - index
            break
        with transaction(vault_db):
            vault_db.execute("UPDATE bin SET state = 'purging' WHERE id = ?", (each.id,))
        try:
            _delete(vault, each)
        except _Unflushed as error:  # Its file has gone, but the delete may not last (#201).
            report.unflushed.append((each, error.strerror or str(error)))
            continue
        except (OSError, BinError) as error:
            with transaction(vault_db):
                vault_db.execute("UPDATE bin SET state = 'held' WHERE id = ?", (each.id,))
            why = error.strerror if isinstance(error, OSError) else None
            report.failed.append((each, why or str(error)))
            continue
        with transaction(vault_db):
            vault_db.execute("DELETE FROM bin WHERE id = ?", (each.id,))
        _prune(vault, each)
        report.purged.append(each)
    if report.purged:
        logger.info("Purged %d vault bin entries", len(report.purged))
    return report


def drop_copies(
    vault: Vault, vault_db: sqlite3.Connection, entry_ids: Collection[int]
) -> list[int]:
    """Delete copies a plain delete kept of mail the server then kept after all (#15).

    Bulk Delete keeps the bytes of cached mail that was never archived in the bin before it sends
    a delete, so that an expunge can't leave the mail nowhere (:func:`put_copies`); a message
    the server keeps doesn't need that copy. Each entry named goes as :func:`purge` deletes one
    that is due: marked purging, its file deleted, its row dropped; so a crash between leaves
    what a cut-short purge leaves, for the next bin operation's recovery (#147, #201). Only a
    held ``deleted`` entry is dropped; any other is left as it is, and so is one whose file
    can't be deleted, which is logged.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        entry_ids: The entries.

    Returns:
        The entries dropped.

    Raises:
        VaultGone: If the vault's directory or marker is gone.
    """
    if not entry_ids:
        return []
    recover(vault, vault_db)
    check_vault_present(vault.root)
    dropped: list[int] = []
    for entry_id in sorted(set(entry_ids)):
        found = entry(vault_db, entry_id)
        if found is None or found.state != "held" or found.reason != Reason.DELETED:
            continue
        with transaction(vault_db):
            vault_db.execute("UPDATE bin SET state = 'purging' WHERE id = ?", (entry_id,))
        try:
            _delete(vault, found)
        except _Unflushed as error:  # Gone, but the delete may not last: recovery ends it (#201).
            logger.warning("vault bin entry %d: %s", entry_id, error.strerror or error)
            continue
        except (OSError, BinError) as error:
            with transaction(vault_db):
                vault_db.execute("UPDATE bin SET state = 'held' WHERE id = ?", (entry_id,))
            logger.warning("couldn't drop vault bin entry %d: %s", entry_id, error)
            continue
        with transaction(vault_db):
            vault_db.execute("DELETE FROM bin WHERE id = ?", (entry_id,))
        _prune(vault, found)
        dropped.append(entry_id)
    return dropped


@contextlib.contextmanager
def _directories(vault: Vault, names: tuple[str, ...]) -> Iterator[list[int]]:
    """Open ``.bin/`` and the directories below it a level at a time, never following a link.

    Yields:
        The descriptors: ``.bin/``'s, then each level's, the last the deepest.

    Raises:
        FileNotFoundError: If a level isn't there.
        OSError: If a level is a symbolic link (``ELOOP``), or not a directory.
    """
    opened: list[int] = []
    try:
        root = os.open(vault.root, os.O_RDONLY | os.O_DIRECTORY)  # The vault's may be a link.
        try:
            opened.append(os.open(BIN, _DIRECTORY, dir_fd=root))
        finally:
            os.close(root)
        for name in names:
            opened.append(os.open(name, _DIRECTORY, dir_fd=opened[-1]))
        yield opened
    finally:
        for descriptor in reversed(opened):
            os.close(descriptor)


class _Unflushed(OSError):
    """:func:`_delete` deleted a file, but couldn't flush the directory it was in after: the
    file has gone, but a power cut could bring it back, so its entry is neither whole nor purged
    (#201). Its ``errno`` and ``strerror`` are the flush's."""


def _delete(vault: Vault, entry: Entry) -> None:
    """Delete an entry's file from the bin: the only delete call for a vault file (D9, 5).

    The file is reached from ``.bin/`` a directory at a time, by the entry's id and path, each
    level opened without following a symbolic link, and only a regular file is deleted, so
    nothing outside ``.bin/<id>/`` can be. A file that isn't there is taken as deleted. The
    directory it was in is flushed after the delete, so that the delete lasts.

    Args:
        vault: The vault.
        entry: The entry.

    Raises:
        _Unflushed: If the file was deleted, but that flush failed (#201).
        OSError: If it can't be deleted, or something other than a regular file is there; the
            file is then as it was.
    """
    names = (str(entry.id), *_parts(entry.path))
    try:
        with _directories(vault, names[:-1]) as opened:
            directory = opened[-1]
            try:
                mode = os.stat(names[-1], dir_fd=directory, follow_symlinks=False).st_mode
            except FileNotFoundError:
                return
            if not stat.S_ISREG(mode):
                raise OSError(errno.EPERM, "not a regular file, so the purge leaves it")
            os.unlink(names[-1], dir_fd=directory)  # The one delete call (D9, invariant 5).
            try:
                full_fsync(directory)
            except OSError as error:
                raise _Unflushed(error.errno, error.strerror or str(error)) from error
    except FileNotFoundError:
        return


def _prune(vault: Vault, entry: Entry) -> None:
    """Remove the directories below ``.bin/`` that an entry's file leaves empty, deepest first,
    up to and including ``.bin/<id>/``; a directory that holds anything stays.

    It is called once the entry's row has gone, so the entry's record goes first, and any part of
    one a crash left under its temporary name (#130), reached as :func:`_delete` reaches a file.
    Its delete isn't flushed on its own: once ``.bin/<id>/`` is removed, the flush of ``.bin/``
    makes that last, and a record a power cut brought back, beside no file, records nothing
    again (:func:`record_again`).
    """
    try:
        with _directories(vault, (str(entry.id),)) as opened:
            for name in (RECORD, _RECORD_TEMPORARY):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=opened[-1])  # A record, never a vault file.
    except OSError as error:
        logger.debug("Left vault bin entry %d's record: %s", entry.id, error)
    names = (str(entry.id), *_parts(entry.path)[:-1])
    try:
        with _directories(vault, names) as opened:
            for depth in range(len(names) - 1, -1, -1):
                try:
                    os.rmdir(names[depth], dir_fd=opened[depth])
                except OSError:
                    break
            full_fsync(opened[0])
    except OSError as error:
        logger.debug("Left vault bin entry %d's directories: %s", entry.id, error)


# --- Records beside the files (#130) ----------------------------------------------------------


@dataclass(slots=True)
class RecordedAgain:
    """What :func:`record_again` did. Paths are relative to the vault, and untrusted (D20).

    Attributes:
        recorded: The entries it recorded again, held, oldest first.
        unrecorded: The directories in ``.bin/`` whose entry it couldn't record, each with why;
            or ``.bin/`` itself, when it can't be listed. ``doctor`` reports their files as
            strays, and nothing deletes them.
    """

    recorded: list[Entry] = field(default_factory=list)
    unrecorded: list[tuple[str, str]] = field(default_factory=list)


class _Unrecorded(Exception):
    """An entry's directory holds no record that records it again: why, in a few words."""


def _record_of(vault_db: sqlite3.Connection, entry_id: int) -> dict[str, object]:
    """Say what an entry's record holds: its row, as ``vault.db`` has it, but for its state,
    which is held once the record is read again; and the removal records it made (#124).

    Args:
        vault_db: ``vault.db``.
        entry_id: The entry.

    Returns:
        The record, as JSON takes it.

    Raises:
        BinError: If the entry isn't there, as only another process could have done.
    """
    found = entry(vault_db, entry_id)
    if found is None:
        raise BinError(f"vault bin entry {entry_id} went while its record was being written")
    removals = [
        {
            "account": account,
            "segments": segments,
            "uidvalidity": uidvalidity,
            "uid": uid,
            "gm_msgid": gm_msgid,
            "removed_at": removed_at,
        }
        for account, segments, uidvalidity, uid, gm_msgid, removed_at in vault_db.execute(
            "SELECT account, segments, uidvalidity, uid, gm_msgid, removed_at FROM removed_mail "
            "WHERE entry = ? ORDER BY id",
            (entry_id,),
        )
    ]
    return {
        "format": _RECORD_FORMAT,
        "id": found.id,
        "reason": str(found.reason),
        "account": found.account,
        "path": found.path,
        "size": found.size,
        "sha256": found.sha256,
        "removed_at": found.removed_at,
        "written": found.written,
        "message_row": found.message_row,
        "message": dict(found.message) if found.message is not None else None,
        "links": list(found.links) if found.message is not None else None,
        "note": dict(found.note) if found.note is not None else None,
        "purge_cut_short": found.purge_cut_short,
        "removals": removals,
    }


def _write_record(vault: Vault, record: Mapping[str, object]) -> None:
    """Write an entry's record beside its file, whole (module docstring).

    It is written under a temporary name in the entry's directory, flushed to the disk, renamed
    over the record before it, if any, and the directory flushed: a crash leaves the record as
    it was or as it is now, never part-written, and at most a part-written temporary file. The
    temporary file is one the write makes (``O_EXCL``), never one it finds: whatever is under
    that name first, as what a crash left, or a hard or symbolic link to another file, loses
    that name alone, so no file it reaches is written through (review of #393); :func:`_prune`
    deletes one left at the end. The entry's directory is reached from ``.bin/``, and each name
    in it opened, never through a symbolic link (:func:`_directories`). A batch of copies takes
    the same two steps, each for every copy before the next, handing the bytes and the names to
    the drive with one full flush between the steps (:func:`put_copies`, #339).

    Args:
        vault: The vault.
        record: The record, as :func:`_record_of` says it.

    Raises:
        OSError: If it can't be written or flushed, as when the entry's directory isn't there,
            or a directory is under the temporary name.
    """
    _write_temporary_record(vault, record, full_fsync)
    _name_record(vault, str(record["id"]), full_fsync)


def _write_temporary_record(
    vault: Vault, record: Mapping[str, object], flush: Callable[[int], None]
) -> None:
    """Write an entry's record under its temporary name, in a file the write makes, and flush it
    (:func:`_write_record`).

    Args:
        vault: The vault.
        record: The record, as :func:`_record_of` says it.
        flush: How its bytes are flushed: :func:`full_fsync`, or for a batch, :func:`_hand_over`.

    Raises:
        OSError: If it can't be written or flushed.
    """
    data = json.dumps(record, sort_keys=True).encode()  # ASCII: every other character escaped.
    with _directories(vault, (str(record["id"]),)) as opened:
        directory = opened[-1]
        with contextlib.suppress(FileNotFoundError):
            os.unlink(_RECORD_TEMPORARY, dir_fd=directory)  # A name, never a vault file.
        descriptor = os.open(_RECORD_TEMPORARY, _RECORD_WRITE, 0o600, dir_fd=directory)
        with os.fdopen(descriptor, "wb") as file:
            file.write(data)
            file.flush()
            flush(file.fileno())


def _name_record(vault: Vault, name: str, flush: Callable[[int], None]) -> None:
    """Give the record written under its temporary name the record's own, over the one before,
    if any, and flush the entry's directory (:func:`_write_record`).

    Args:
        vault: The vault.
        name: The entry's directory's name in ``.bin/``: its id.
        flush: How the directory is flushed: :func:`full_fsync`, or for a batch,
            :func:`_hand_over`.

    Raises:
        OSError: If it can't be renamed or flushed.
    """
    with _directories(vault, (name,)) as opened:
        directory = opened[-1]
        os.replace(_RECORD_TEMPORARY, RECORD, src_dir_fd=directory, dst_dir_fd=directory)
        flush(directory)


def _write_records(vault: Vault, vault_db: sqlite3.Connection) -> None:
    """Write the record of each held entry whose row says its record isn't current (#130).

    Each in a transaction of its own, which reads the row the record is written from, and marks
    it current once the record is flushed. One that can't be written stays as it is, for the
    next bin operation to try again, and is logged: as one whose directory has gone with its
    file, which ``doctor`` reports missing.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
    """
    for (entry_id,) in vault_db.execute(
        "SELECT id FROM bin WHERE record_current = 0 AND state = 'held' ORDER BY id"
    ).fetchall():
        try:
            with transaction(vault_db):
                _write_record(vault, _record_of(vault_db, entry_id))
                vault_db.execute("UPDATE bin SET record_current = 1 WHERE id = ?", (entry_id,))
        except FileNotFoundError, NotADirectoryError:
            logger.debug("Vault bin entry %d has no directory for its record", entry_id)
        except (OSError, BinError) as error:
            logger.warning("Vault bin entry %d's record wasn't written: %s", entry_id, error)


def record_again(
    vault: Vault, vault_db: sqlite3.Connection, *, now: datetime | None = None
) -> RecordedAgain:
    """Record again each entry whose row ``vault.db`` lacks, from the record beside its file.

    For ``rebuild-index``, once it has made a ``vault.db`` that was lost again from
    ``Maildir/`` alone (:func:`~mail_archive.core.vault.rebuild_index`), as #130 asks: each
    directory of ``.bin/`` named by an id that has no row, whose record can be read and whose
    file is where the record says, becomes that entry again, held, under its id, with the
    removal records it made. So its retention counts from when its file first came in, an
    archive skips its mail as before, and a restore gives back its row as it was. What the
    record says that the new ``vault.db`` can't take is put right first:

    - its message's row goes back, on a restore, under the folder row of the entry's path in the
      new ``vault.db``: the one ``rebuild-index`` made from the folder's directory, or, where the
      directory has gone, one made as ``rebuild-index`` makes one
      (:func:`~mail_archive.core.vault.folder_at`); without one, a restore refuses it;
    - the journal's items that linked that row went with the old ``vault.db``, so it links none.

    Rows ``vault.db`` has are left as they are. A directory whose record is missing, can't be
    read or says what no entry can, or whose file isn't where it says, records nothing, and is
    named with why; so is ``.bin/`` when it can't be listed. A record says what no entry can when
    it says the entry came in before 1970, or more than a day after ``now`` (``_CLOCK_AHEAD``).
    ``doctor`` reports their files as strays, and nothing deletes them. A directory that holds
    no file ``doctor`` would name, as what a crash leaves of an entry restored or purged, beside
    its record, is passed over. Nothing in the vault's files changes, and no file is deleted:
    ``vault.db`` alone changes, in one transaction. The caller holds
    :func:`~mail_archive.core.vault.vault_lock`.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        now: The time; the current time when None.

    Returns:
        What it recorded, and what it couldn't.
    """
    report = RecordedAgain()
    try:
        with _directories(vault, ()) as opened:
            names = os.listdir(opened[0])
    except FileNotFoundError:
        return report  # Nothing has ever left the vault.
    except OSError as error:
        report.unrecorded.append((BIN, error.strerror or str(error)))
        return report
    known = {entry_id for (entry_id,) in vault_db.execute("SELECT id FROM bin")}
    ids = sorted(
        int(name)
        for name in names
        if _ENTRY_DIRECTORY.fullmatch(name) and int(name) <= _MAX_ID and int(name) not in known
    )
    if not ids:
        return report
    columns = {
        name: kind.upper()
        for _, name, kind, *_ in vault_db.execute("PRAGMA table_info(messages)").fetchall()
    }
    latest = int(((now or _now()) + _CLOCK_AHEAD).timestamp())
    made: set[int] = set()
    with transaction(vault_db):
        for entry_id in ids:
            where = f"{BIN}/{entry_id}"
            try:
                values, removals = _recorded(vault, entry_id, columns, latest)
            except _Unrecorded as why:
                report.unrecorded.append((where, str(why)))
                continue
            if values is None:
                continue  # Nothing doctor would name: no entry's file is here.
            try:
                _insert_again(vault_db, values, removals)
            except sqlite3.IntegrityError as error:
                why = f"vault.db can't take what its record says: {error}"
                report.unrecorded.append((where, why))
                continue
            made.add(entry_id)
    report.recorded = [each for each in entries(vault_db) if each.id in made]
    if made:
        logger.info("Recorded %d vault bin entries again from their records", len(made))
    return report


def _recorded(
    vault: Vault, entry_id: int, columns: Mapping[str, str], latest: int
) -> tuple[dict[str, object] | None, list[dict[str, object]]]:
    """Read what an entry's directory says of it, to record it again.

    Args:
        vault: The vault.
        entry_id: The entry.
        columns: Each column of ``messages``, with its type, which its message must fit.
        latest: The latest time its record may say it came in, in Unix seconds.

    Returns:
        Its row's values and its removal records; or no values when the directory holds no
        file ``doctor`` would name, so there is nothing to keep.

    Raises:
        _Unrecorded: If the directory holds such a file, but no record that records it again.
    """
    record = _read_record(vault, entry_id)
    if record is None:
        if _holds_files(vault, entry_id):
            raise _Unrecorded("no record of its entry is beside its file")
        return None, []
    values, removals = _from_record(record, entry_id, columns, latest)
    parts = _parts(str(values["path"]))
    try:
        _check_levels(vault.root, (BIN, str(entry_id), *parts[:-1]))
        there = _regular_file(vault.root / BIN / str(entry_id) / Path(*parts)) is not None
    except FileNotFoundError:
        there = False
    except BinError:
        raise _Unrecorded(
            "its file isn't a regular file where its record says, each level a directory"
        ) from None
    except OSError as error:
        raise _Unrecorded(f"its file can't be looked at: {error.strerror or error}") from None
    if there:
        return values, removals
    if _holds_files(vault, entry_id):
        raise _Unrecorded("its file isn't where its record says")
    return None, []


def _read_record(vault: Vault, entry_id: int) -> object:
    """Read an entry's record from its directory, as JSON, never through a symbolic link nor
    waiting on a FIFO.

    Returns:
        What it holds; None when there is none.

    Raises:
        _Unrecorded: If it can't be read, isn't a regular file, is far larger than a record, or
            isn't JSON.
    """
    try:
        with _directories(vault, (str(entry_id),)) as opened:
            try:
                descriptor = os.open(RECORD, _RECORD_READ, dir_fd=opened[-1])
            except FileNotFoundError:
                return None
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise _Unrecorded("its record isn't a regular file")
                data = b""
                while chunk := os.read(descriptor, _RECORD_LIMIT + 1 - len(data)):
                    data += chunk
                    if len(data) > _RECORD_LIMIT:
                        raise _Unrecorded("its record is far larger than a record")
            finally:
                os.close(descriptor)
    except FileNotFoundError:
        return None  # Its directory went meanwhile.
    except OSError as error:
        raise _Unrecorded(f"its record can't be read: {error.strerror or error}") from None
    try:
        return json.loads(data)
    except ValueError, RecursionError:  # Not JSON, not UTF-8, or nested past what it reads.
        raise _Unrecorded("its record isn't JSON") from None


def _holds_files(vault: Vault, entry_id: int) -> bool:
    """Say whether an entry's directory holds a file ``doctor`` would name, looking as
    :func:`check` looks: at the names that aren't hidden, below directories that aren't."""
    for _, directories, files in os.walk(vault.root / BIN / str(entry_id)):
        directories[:] = [name for name in directories if not name.startswith(".")]
        if any(not name.startswith(".") for name in files):
            return True
    return False


def _whole(value: object) -> bool:
    """Say whether a record's value is a whole number ``vault.db`` can hold, not a truth value."""
    return type(value) is int and -_MAX_ID - 1 <= value <= _MAX_ID


def _from_record(
    record: object, entry_id: int, columns: Mapping[str, str], latest: int
) -> tuple[dict[str, object], list[dict[str, object]]]:
    """Read an entry's row and its removal records from its record, each value one its row
    can hold, as :func:`_record_of` writes them; and its message's, each one its column of
    ``messages`` can hold, so that a restore puts the row back or refuses, as for any entry.
    Each text in it must be Unicode, as a file name and ``vault.db`` take it, and none of it
    nested deeper than JSON writes back. When it came in must be from 1970 to ``latest``, so
    that ``bin list`` shows it and a purge of the whole bin takes it (``_CLOCK_AHEAD``).

    Args:
        record: The record, as JSON gives it.
        entry_id: The id its directory names.
        columns: Each column of ``messages``, with its type.
        latest: The latest time it may say it came in, in Unix seconds.

    Returns:
        The row's values, its message's as JSON takes them, and the removal records.

    Raises:
        _Unrecorded: If the record says what no entry can.
    """
    if not isinstance(record, dict):
        raise _Unrecorded("its record isn't a JSON object")
    # Every text of it, as a file name or vault.db takes it: a lone surrogate, which JSON can say,
    # can't be either, nor can what is nested deeper than JSON writes back (review of #393).
    try:
        json.dumps(record, ensure_ascii=False).encode()
    except UnicodeEncodeError:
        raise _Unrecorded("its record holds text that isn't Unicode") from None
    except RecursionError:
        raise _Unrecorded("its record is nested deeper than it can be written back") from None
    if not _whole(record.get("format")) or record["format"] != _RECORD_FORMAT:
        raise _Unrecorded("its record is in a form this release doesn't read")
    wrong = next(
        (
            name
            for name, kind in _RECORD_FIELDS.items()
            if name not in record or not kind(record[name])
        ),
        None,
    )
    if wrong is not None:
        raise _Unrecorded(f"its record's {wrong} isn't one an entry can have")
    if record["id"] != entry_id:
        raise _Unrecorded(f"its record is entry {record['id']}'s")
    if not 0 <= record["removed_at"] <= latest:
        raise _Unrecorded("its record says it was removed before 1970, or more than a day from now")
    try:
        parts = _parts(record["path"])
    except BinError:
        raise _Unrecorded("its record's path isn't a vault file's") from None
    account = record["account"]
    message, links = record["message"], record["links"]
    if account != _account(parts):
        raise _Unrecorded("its record's account isn't its path's")
    if (message is None) != (links is None) or (
        message is not None
        and (
            record["message_row"] is None
            or message.get("account") != account
            or message.get("file_name") != parts[-1]
            or not all(kind(message.get(name)) for name, kind in _MESSAGE_FIELDS.items())
            or (message.get("uidvalidity") is None) != (message.get("uid") is None)
            or not all(_fits(columns.get(name), value) for name, value in message.items())
        )
    ):
        raise _Unrecorded("its record's message isn't its file's")
    values: dict[str, object] = {
        "id": entry_id,
        "reason": record["reason"],
        "state": HELD,
        "account": account,
        "path": record["path"],
        "size": record["size"],
        "sha256": record["sha256"],
        "removed_at": record["removed_at"],
        "written": int(record["written"]),
        "message_row": record["message_row"],
        "message": message,
        "note": json.dumps(record["note"], sort_keys=True) if record["note"] is not None else None,
        "purge_cut_short": int(record["purge_cut_short"]),
    }
    return values, record["removals"]


def _fits(column: str | None, value: object) -> bool:
    """Say whether a value of a record's message fits its column of ``messages``, by the type
    it is declared with: None in any, a whole number in an integer one, text in a text one.
    A name ``messages`` has no column of fits too, as a restore leaves it out."""
    if column is None or value is None:
        return True
    return _whole(value) if column == "INTEGER" else column == "TEXT" and isinstance(value, str)


def _optional(kind: Callable[[object], bool]) -> Callable[[object], bool]:
    """Take None, as well as what ``kind`` takes."""
    return lambda value: value is None or kind(value)


def _text(value: object) -> bool:
    """Say whether a record's value is text."""
    return isinstance(value, str)


def _flag(value: object) -> bool:
    """Say whether a record's value is a truth value."""
    return isinstance(value, bool)


def _removal(value: object) -> bool:
    """Say whether a record's value is a removal record, as :func:`_record_of` writes one."""
    return isinstance(value, dict) and all(
        name in value and kind(value[name]) for name, kind in _REMOVAL_FIELDS.items()
    )


#: Each field of a record, with what it takes.
_RECORD_FIELDS: dict[str, Callable[[object], bool]] = {
    "id": _whole,
    "reason": lambda value: isinstance(value, str) and value in {str(each) for each in Reason},
    "account": _optional(_text),
    "path": _text,
    "size": lambda value: _whole(value) and value >= 0,
    "sha256": lambda value: isinstance(value, str) and _SHA256.fullmatch(value) is not None,
    "removed_at": _whole,
    "written": _flag,
    "message_row": _optional(_whole),
    "message": _optional(lambda value: isinstance(value, dict)),
    "links": _optional(lambda value: isinstance(value, list) and all(map(_whole, value))),
    "note": _optional(lambda value: isinstance(value, dict)),
    "purge_cut_short": _flag,
    "removals": lambda value: isinstance(value, list) and all(map(_removal, value)),
}

#: The fields of a record's message that its ``messages`` row can't be without, with what each
#: takes: its folder's comes from the ``vault.db`` it goes back to.
_MESSAGE_FIELDS: dict[str, Callable[[object], bool]] = {
    "id": _whole,
    "size": _whole,
    "sha256": _text,
    "archived_at": _whole,
}

#: Each field of a removal record, as ``removed_mail`` holds it (vault migration 0008).
_REMOVAL_FIELDS: dict[str, Callable[[object], bool]] = {
    "account": _text,
    "segments": _text,
    "uidvalidity": _whole,
    "uid": _whole,
    "gm_msgid": _optional(_whole),
    "removed_at": _whole,
}


def _insert_again(
    vault_db: sqlite3.Connection, values: Mapping[str, object], removals: list[dict[str, object]]
) -> None:
    """Record an entry again, with its removal records, in the transaction :func:`record_again`
    has open: all of it, or none of it.

    Its message's row takes the folder row of its path, made where none is
    (:func:`~mail_archive.core.vault.folder_at`), and links no journal item. Removal records are
    added only where ``vault.db`` has none of the entry's.

    Raises:
        sqlite3.IntegrityError: If ``vault.db`` can't take a value; nothing then changes.
    """
    row = dict(values)
    message = row.pop("message")
    row["record_current"] = 1
    vault_db.execute("SAVEPOINT record_again")
    try:
        if isinstance(message, dict):
            parts = _parts(str(row["path"]))
            folder = folder_at(vault_db, parts[1], parts[2:-2]) if _in_a_folder(parts) else None
            row["message"] = json.dumps({**message, "folder_id": folder}, sort_keys=True)
            row["links"] = "[]"  # The journal it linked went with the old vault.db.
        else:
            row["message"] = row["links"] = None
        columns = ", ".join(row)
        marks = ", ".join(f":{name}" for name in row)
        vault_db.execute(f"INSERT INTO bin ({columns}) VALUES ({marks})", row)  # noqa: S608
        if not vault_db.execute(
            "SELECT 1 FROM removed_mail WHERE entry = ?", (row["id"],)
        ).fetchone():
            vault_db.executemany(
                "INSERT INTO removed_mail (entry, account, segments, uidvalidity, uid, gm_msgid, "
                "removed_at) VALUES (:entry, :account, :segments, :uidvalidity, :uid, "
                ":gm_msgid, :removed_at)",
                [{**each, "entry": row["id"]} for each in removals],
            )
    except BaseException:
        vault_db.execute("ROLLBACK TO record_again")
        vault_db.execute("RELEASE record_again")
        raise
    vault_db.execute("RELEASE record_again")


def _in_a_folder(parts: tuple[str, ...]) -> bool:
    """Say whether a vault path is of a file in a folder of an account's, as one ``vault.db``
    records in ``messages`` is (:func:`_message_row`)."""
    return parts[0] == MAILDIR and len(parts) >= 5


# --- Reading ----------------------------------------------------------------------------------


def check(vault: Vault, vault_db: sqlite3.Connection) -> BinCheck:
    """Check the bin's entries against its files, for ``doctor``: it only reads.

    A file under ``.bin/`` is an entry's when its path is the one the entry records, the two
    compared composed, as a disk that lists names decomposed (HFS+, exFAT, FAT32) spells them
    the other way.

    An entry a crash left unsettled is looked at as the recovery that every bin operation runs
    first would look at it (:func:`_settling`), and each directory that recovery would flush
    before recording it settled is opened and closed again, as a flush opens it. So what the
    next bin operation does with each is told (:class:`Step`, #218): it settles one by itself,
    or leaves it as it is, with its file in both places, a restore's file back with other
    bytes, or a restore's message that ``vault.db`` records again, as read the way
    :func:`_end_restore` would insert it. One whose place can't be looked at, which that
    recovery leaves as it is too, is told apart (#149). A held entry whose file can't be looked
    at, or read, can't be told missing or changed, and is counted as one that can't be looked
    at too. Each entry whose row says its purge was cut short is listed apart too, whatever
    else is said of it (#180). Every directory under ``.bin/`` is listed for strays: one that
    can't be is counted once, unless it is in the own directory of an entry that can't be
    looked at, whose line names it or a path below it (#218). Nothing is settled, flushed,
    moved or deleted (D9, invariant 5).

    Args:
        vault: The vault.
        vault_db: ``vault.db``.

    Returns:
        What it found.
    """
    report = BinCheck(entries=entries(vault_db))
    named = set()
    # Each entry that can't be looked at: its own directory, and the path its line names.
    looked: list[tuple[str, str]] = []
    for each in report.entries:
        named.add(_composed(each.location))
        if each.purge_cut_short:
            report.cut_short.append(each)
        try:
            if each.state != HELD:
                step = _look_as_recovery_would(vault, vault_db, each)
                (report.left if step in _LEAVES else report.unsettled).append((each, step))
            elif not _waits(vault, each):
                report.missing.append(each)
            elif sha256_file(_in_bin(vault, each)) != each.sha256:
                report.changed.append(each)
        except (OSError, BinError) as error:
            # A held one can't be told missing or changed; an unsettled one is one recover()
            # leaves as it is, as the same look raises there.
            report.unreachable.append((each, _cant_look(vault, each, error)))
            if isinstance(error, OSError):
                looked.append((f"{BIN}/{each.id}", _named_in(vault, error) or each.location))
    top = vault.root / BIN
    if top.is_dir() and not top.is_symlink():
        unlisted: list[OSError] = []
        for walked, directories, files in os.walk(top, onerror=unlisted.append):
            directories[:] = sorted(name for name in directories if not name.startswith("."))
            for name in sorted(files):
                relative = (Path(walked) / name).relative_to(vault.root).as_posix()
                if not name.startswith(".") and _composed(relative) not in named:
                    report.strays.append(relative)
        for error in unlisted:  # os.walk() names the directory it couldn't list.
            where = _named_in(vault, error) or BIN
            if not any(_beneath(where, own) and _beneath(what, where) for own, what in looked):
                report.unreadable.append(f"{where}: {error.strerror or error}")
    return report


def _beneath(path: str, directory: str) -> bool:
    """Say whether a path is a directory, or below it, relative to the vault, the two compared
    composed (:func:`_composed`)."""
    path, directory = _composed(path), _composed(directory)
    return path == directory or path.startswith(f"{directory}/")


def _look_as_recovery_would(vault: Vault, vault_db: sqlite3.Connection, entry: Entry) -> Step:
    """Look at an unsettled entry as :func:`recover` would before settling it, changing nothing.

    Its file's places are looked at, and its files read, as :func:`_settling` decides; then each
    directory recovery would flush is opened as :func:`fsync_directory` opens it, and closed
    again unflushed: a rename's, a copy's, and the one a purge or a clearing deleted its file
    from (#201). One that isn't there is passed over, as :func:`_flush` passes it over. For a
    copy recovery would clear, the directories :func:`_delete` reaches it through are opened as
    it opens them, and closed again; for a move it would finish, or a copy it would keep, the
    entry's own directory, as :func:`_write_record` opens it to write the record there (#130).
    Of a restore it would finish, ``vault.db`` is read for the message, as :func:`_end_restore`
    would insert it once those directories were flushed: one recorded again is left as it is
    (#218).

    Returns:
        What recovery does with it.

    Raises:
        OSError: If one of those can't be looked at, read or opened, so recovery would leave the
            entry as it is.
        BinError: If its path isn't a vault file's, which recovery leaves as it is too.
    """
    step, changed = _settling(vault, entry)
    for directory in changed:
        try:
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        except FileNotFoundError, NotADirectoryError:
            continue
        os.close(descriptor)
    if step is Step.CLEAR_COPY:  # A level that isn't there, _delete() takes as deleted.
        names = (str(entry.id), *_parts(entry.path)[:-1])
        with contextlib.suppress(FileNotFoundError), _directories(vault, names):
            pass
    if step in (Step.FINISH_MOVE, Step.KEEP_COPY):  # Where its record is written.
        with _directories(vault, (str(entry.id),)):
            pass
    if (
        step is Step.FINISH_RESTORE
        and entry.message is not None
        and _recorded_again(vault_db, entry.message)
    ):
        return Step.LEAVE_RECORDED
    return step


def _waits(vault: Vault, entry: Entry) -> bool:
    """Say whether a held entry's file is where it waits, each level of its path a directory of
    its own, as :func:`restore` reaches it.

    Raises:
        OSError: If a level, or the file, can't be looked at, as in a directory this user may
            not search (``EACCES``); only a name found missing counts as not there.
    """
    try:
        _check_levels(vault.root, (BIN, str(entry.id), *_parts(entry.path)[:-1]))
        return _regular_file(_in_bin(vault, entry)) is not None
    except FileNotFoundError, BinError:
        return False


def _cant_look(vault: Vault, entry: Entry, error: OSError | BinError) -> str:
    """Say what of an entry's can't be looked at, and why, for :attr:`BinCheck.unreachable`.

    Returns:
        The path that couldn't be, relative to the vault, and the system's reason, such as
        ``.bin/3/Maildir: Permission denied``; the entry's place in the bin for an error that
        names no path in the vault, as a read that failed, or a level opened by its name alone
        (:func:`_directories`); or, for a path no vault file has, the refusal. Untrusted text
        (D20).
    """
    if isinstance(error, BinError):
        return str(error)
    return f"{_named_in(vault, error) or entry.location}: {error.strerror or error}"


def _named_in(vault: Vault, error: OSError) -> str | None:
    """Find the path an error names, relative to the vault, if it names one in the vault."""
    if isinstance(error.filename, str | bytes):
        path = Path(os.fsdecode(error.filename))
        if path.is_absolute() and path.is_relative_to(vault.root):
            return path.relative_to(vault.root).as_posix()
    return None


def describe(vault: Vault, entry: Entry) -> tuple[str | None, str | None]:
    """Read who an entry's message is from and its subject, from its headers in the bin.

    The file is read as a regular file only, never waiting on a FIFO, and its descriptor is
    always closed (:func:`~mail_archive.core.vault.read_file`, #215).

    Args:
        vault: The vault.
        entry: The entry.

    Returns:
        Its ``From`` and ``Subject``, decoded, each None when it has none or can't be read.
        Untrusted text (D20).
    """
    try:
        head = read_file(_in_bin(vault, entry), limit=_HEAD_BYTES)
    except OSError, BinError:
        return None, None
    end = _HEADER_END.search(head)
    if end is not None:
        head = head[: end.end()]
    try:
        headers = email.parser.BytesHeaderParser(policy=policy.default).parsebytes(head)
        sender, subject = headers.get("from"), headers.get("subject")
        return (
            str(sender) if sender is not None else None,
            str(subject) if subject is not None else None,
        )
    except Exception:  # A header the parser can't take says nothing it can show.
        return None, None
