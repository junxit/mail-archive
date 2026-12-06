"""Sync: keep the header cache in step with every folder of an account, without changing anything.

:func:`sync_account` reads a server through an :class:`~mail_archive.core.imap.ImapSession`,
which can't change mail, and writes what it finds to ``cache.db`` (docs/PLAN.md §5.5). For each
folder it sweeps:

1. ``STATUS``. If UIDVALIDITY, UIDNEXT, MESSAGES and HIGHESTMODSEQ all match what the cache
   holds, the folder is unchanged and the sync of it stops there, so a quiet mailbox costs one
   ``STATUS`` per folder.
2. ``EXAMINE``, read-only. Rows under any other UIDVALIDITY are marked superseded: their UIDs
   are void, and the folder's messages are fetched again, each row marked ``renumbered``, since
   a server may report another size for what it renumbers (#78). Its UIDNEXT, MESSAGES and
   HIGHESTMODSEQ are forgotten with them, so a fetch that fails is redone in full, flags
   included. And if UIDVALIDITY changed between ``STATUS`` and ``EXAMINE``, the folder keeps
   neither of ``STATUS``'s UIDNEXT and HIGHESTMODSEQ, which count in the old numbering. Vault
   files are never touched.
3. When mail arrived or left, ``UID SEARCH ALL``. UIDs the cache lacks are fetched as header
   rows, by explicit UID, in batches (:data:`DEFAULT_BATCH_SIZE`); each batch is written in one
   transaction. A message whose header row can't be read gets a minimal row instead, written
   with its batch (below). UIDs the cache has but the server doesn't were expunged, and are
   marked so.
4. Flag changes: with CONDSTORE, ``CHANGEDSINCE`` the HIGHESTMODSEQ the cache holds. Without it,
   ``STATUS`` can't see flag changes, so every message's flags are fetched once an hour
   (:data:`FULL_FLAGS_INTERVAL`), even when ``STATUS`` shows nothing changed.
5. Once a day at most (:data:`HEADER_RETRY_INTERVAL`), the header rows of the folder's minimal
   rows are fetched again (below).
6. Only when every step succeeded does the folder get its new state and its time of last
   complete sweep. A folder that fails stays ``stale``, and the next sync does it again. So does
   one holding a message that not even the minimal fetch can read, or whose minimal row can't
   be stored either: that message is unknown, and unknown never counts as absent.

**Headers that can't be read.** The server's reply for a message can be one the session can't
parse, or hold something that can't be stored, such as a number too large, or text that isn't
valid Unicode. Left out, the message would keep its folder, and so its account's sweep, from
completing for as long as it stays on the server. So sync asks again for only what the
message's identity and presence need
(:meth:`~mail_archive.core.imap.ImapSession.fetch_identities`), and stores a minimal row marked
``unreadable_headers``: where the message is, its identity, Message-ID and size, and nothing
else (``migrations/cache/0002_unreadable_headers.sql`` says what it holds) beyond what threads
it into its conversation: what its header says (#136, ``0010_minimal_row_threads.sql``), and on
Gmail its X-GM-THRID (#242, ``0011_minimal_row_gmail_threads.sql``), with which version of the
minimal fetch read them (:data:`MINIMAL_FETCH`). Its identity comes from
:func:`~mail_archive.core.identity.message_identity` with the same RFC822.SIZE and Message-ID as
any other row for the message, so it matches that message's other rows and its vault copy.
Flag changes leave it alone. :attr:`FolderResult.unreadable` counts a folder's minimal rows on
every sync, so the CLI can say how many there are.

**Identity.** Every row, header row or minimal row, takes the message's first Message-ID
field, read as the vault reads it from the message's bytes: a header row from the header
section its fetch returns, a minimal row from the message's whole header. ``ENVELOPE`` reports
a Message-ID too, but when a message has two, the server chooses which one (Dovecot's the
last), so a row that took it could disagree with the vault copy. A header row whose header
section doesn't end in the blank line that ends a header may have lost its Message-ID, so it
counts as unreadable, and the message gets a minimal row instead. So does a message with none
of the fields asked for, on a server that sends an empty section for it.

**The daily retry.** Once a day at most, a sync that examines the folder anyway, because
something changed there or its hourly flags fetch is due, fetches the header rows of its minimal
rows again. One that reads now, and can be stored, replaces its minimal row in place, as long as
it gives the message the same identity; it isn't new mail, so it isn't counted as new. One that
still can't be read or stored, or gives another identity, leaves the minimal row as it was, and
so does a fetch the server refuses: the message stays present, and the folder's result is as if
no retry had been due. A minimal row still left that an earlier version of the minimal fetch
read, as one cached before it kept what threads a message, is fetched again with the minimal
fetch, which fills what it lacks, in place, as long as the message keeps its identity; so it is
threaded by its header, without a new ``cache.db`` (#242). The folder's ``last_header_retry``
says when it last retried, written as the retry starts, so a retry that drops the connection
waits a day too. A quiet sync never examines the folder, so it never retries, and still costs
one ``STATUS`` per folder.

**Complete sweeps.** "Only copy" may come only from a complete sweep of the account (decisions
D9, invariant 3), so :attr:`AccountResult.swept` is set only when all of this holds in one run:
LIST succeeded, listed INBOX, and listed no folder it sweeps under a name it gave another one;
every folder it swept succeeded, Trash and Junk included; and a final round of ``STATUS`` found
no mail had arrived in or left any folder. That last round is there because a message moved
during the sweep, into a folder already checked, would otherwise be found nowhere. A sweep keeps
going round, up to :data:`MAX_SWEEP_ROUNDS` times, until a round finds nothing moved. A LIST
that leaves out a folder makes its mail gone, which counts as movement too, so another round's
LIST has to agree. Syncing one folder never completes an account sweep.

A run that doesn't complete a sweep can still mark messages no longer present: one that left a
folder may be in another the run never reached. So every such write also sets the account's
``dirty`` flag, in the same transaction, and only a complete sweep clears it. The cache reads as
completely swept only while ``accounts.last_complete_sweep`` is set and ``dirty`` is 0.

**A write's mark (#265).** A move, a plain delete or an undo that takes a message's row out of
its folder's list sets ``dirty`` too (:mod:`mail_archive.core.writes`), on a connection of its
own, maybe in another process, and counts the mark in ``accounts.write_marks`` (cache migration
0013). A sweep may not have seen such a write: its last round may have read the ``STATUS`` of the
folders the message left and went to just before the move, and found nothing moved. So a sweep
reads ``write_marks`` as its run begins, before it reads anything from the server, and clears
``dirty`` only if ``write_marks`` still holds that as it completes: a mark a write set since stays
until a sweep that began after it completes. Such a sweep is complete all the same:
:attr:`AccountResult.swept` is set and ``last_complete_sweep`` written, so its caller links
archived mail by its bytes after it, as after any; but
:func:`~mail_archive.core.state.record_server_gone`, which reads the mark, records nothing. Sync's
own marks are findings the sweep goes on to confirm, so it clears them, as it clears a write's
mark from before it began, whose change on the server came before anything it read.

**Gmail.** INBOX and labels are views of All Mail, so only the ``\\All``, ``\\Trash`` and
``\\Junk`` folders are swept, and labels come from ``X-GM-LABELS`` (D2). If Gmail is set not to
show Trash or Spam over IMAP, mail there can't be counted, and no sweep is complete. Nor is one
while All Mail, Trash or Spam holds exactly one of :data:`GMAIL_FOLDER_LIMITS`, the counts that
Gmail's "Folder size limits" setting can cut a folder to, hiding its older mail.

**Conversations (#10).** After each folder, and once more as the run ends, the rows it wrote
are threaded into conversations (:func:`mail_archive.core.conversations.update`), which
recomputes only the threads they touch, a batch of rows a transaction, so that it holds
``cache.db``'s write lock no longer at a time than a batch of new header rows does (#241). A row
whose headers are written again, as the daily retry or a message back in a folder writes them,
is threaded again. Threading never fails a sync: should it fail, the rows wait for the next one,
and the list shows each as a conversation of its own meanwhile.

**Interruptions.** Every write is a transaction, so Ctrl-C, or an exception raised by the
progress callback to cancel, leaves the cache consistent. What was fetched stays; the folder
in hand stays stale and is finished by the next sync.

**One sync per account.** :func:`account_lock` holds a per-account file lock, which the caller
takes before connecting, so the TUI's sync and the CLI's never run at once for one account.

**Progress.** Core never prints. Sync reports :data:`SyncEvent` values to a callback, which the
CLI and the TUI each display in their own way.

Typical usage example:

    with account_lock(data_dir() / LOCK_DIR, account.id):
        with open_session(account) as session:
            result = sync_account(session, cache, account.id, progress=show)
"""

import json
import logging
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mail_archive.core import conversations
from mail_archive.core.db import transaction
from mail_archive.core.identity import message_identity, normalize_address, normalize_message_id
from mail_archive.core.imap import (
    ImapCommandError,
    ImapConnectionError,
    ImapError,
    ImapSession,
    refuse_writable,
)
from mail_archive.core.locks import hold_lock
from mail_archive.core.models import (
    Address,
    FlagRow,
    FolderInfo,
    FolderStatus,
    HeaderRow,
    IdentityRow,
)
from mail_archive.core.text import safe_line

#: How many header rows one ``UID FETCH`` asks for.
DEFAULT_BATCH_SIZE = 500

#: How many messages' flags one ``UID FETCH (FLAGS)`` asks for, in the hourly flags fetch.
FLAGS_BATCH_SIZE = 5_000

#: Without CONDSTORE, how often every message's flags are fetched to find flag changes.
FULL_FLAGS_INTERVAL = timedelta(hours=1)

#: How often, at most, a folder fetches the header rows of its minimal rows again, on a sync that
#: examines the folder anyway.
HEADER_RETRY_INTERVAL = timedelta(days=1)

#: Which version of the minimal fetch reads what a minimal row holds, which each one keeps
#: (cache migration 0011): this one reads what threads the message, its header's In-Reply-To,
#: References and Date (#136) and on Gmail its X-GM-THRID (#242). The daily retry fetches a
#: minimal row that another version read again with the minimal fetch, and fills what it lacks.
#: So whatever adds to what the minimal fetch reads raises it, and the rows cached before get
#: the new columns the same way.
MINIMAL_FETCH = 1

#: The most rounds of ``STATUS`` an account sweep takes to find a round where nothing moved.
MAX_SWEEP_ROUNDS = 3

#: The lock files' directory, in the app data dir.
LOCK_DIR = "locks"

#: The folders sync sweeps on Gmail, by SPECIAL-USE. The rest are views of All Mail (D2).
GMAIL_SWEPT = ("\\All", "\\Trash", "\\Junk")

#: The counts Gmail's "Folder size limits" setting can cut each IMAP folder to, keeping the
#: newest messages. STATUS and SEARCH agree with the cut, so a swept folder (All Mail, Trash or
#: Spam) at exactly one of them may be hiding older mail, and no sweep is complete.
GMAIL_FOLDER_LIMITS = frozenset({1_000, 2_000, 5_000, 10_000})

_GMAIL_NAMES = {"\\All": "All Mail", "\\Trash": "Trash", "\\Junk": "Spam"}
_ACCOUNT_ID = re.compile(r"[a-z0-9][a-z0-9-]*")
_INT64 = 2**63 - 1

logger = logging.getLogger(__name__)


class SyncAlreadyRunning(Exception):
    """Another sync of the account, in this process or another, holds its lock."""


@contextmanager
def account_lock(lock_dir: Path, account: str) -> Iterator[None]:
    """Hold an account's sync lock for a block, or fail at once if another sync holds it.

    The lock is a file, ``<lock_dir>/<account>.lock``, held with
    :func:`mail_archive.core.locks.hold_lock`: locked with ``flock`` through filelock, so it
    holds across processes and threads, and the system releases it if the process dies. The
    file itself stays, empty, for the next sync. Where the filesystem has no ``flock``, taking
    the lock fails: filelock's fallback, a soft lock, would outlive a crash and stop every later
    sync.

    Args:
        lock_dir: The directory for lock files: the app data dir's :data:`LOCK_DIR`. It is
            created if it doesn't exist.
        account: The account id.

    Yields:
        Nothing; the lock is held until the block ends.

    Raises:
        SyncAlreadyRunning: If another sync holds the lock.
        ValueError: If ``account`` isn't an account id.
        OSError: If the lock can't be taken, as where the filesystem has no ``flock``.
    """
    if not _ACCOUNT_ID.fullmatch(account):
        raise ValueError(f"not an account id: {account!r}")
    busy = SyncAlreadyRunning(f"a sync of account {account!r} is already running")
    with hold_lock(lock_dir / f"{account}.lock", busy):
        yield


@dataclass(slots=True)
class FolderResult:
    """What syncing one folder found, over every round of a sweep.

    Attributes:
        folder: The folder's name, as the server spells it. Untrusted text (D20).
        new: Messages added to the cache.
        changed: Messages whose flags or labels changed.
        removed: Messages no longer on the server.
        reset: Whether the folder's UIDVALIDITY changed, so it was fetched again.
        unreadable: Messages on the server whose header row can't be read, as of this sync, so
            the cache holds a minimal row for each. It counts them all, not only the new ones,
            and a later round's count replaces an earlier one's.
        unchanged: Whether ``STATUS`` showed nothing had changed, every time.
        error: Why the folder couldn't be synced, or None if it was. Untrusted text, since it
            can quote the server.
    """

    folder: str
    new: int = 0
    changed: int = 0
    removed: int = 0
    reset: bool = False
    unreadable: int = 0
    unchanged: bool = True
    error: str | None = None

    def absorb(self, other: FolderResult) -> None:
        """Add a later round's result for the same folder to this one.

        Args:
            other: The later result.
        """
        self.new += other.new
        self.changed += other.changed
        self.removed += other.removed
        self.reset = self.reset or other.reset
        self.unreadable = other.unreadable
        self.unchanged = self.unchanged and other.unchanged
        self.error = other.error


@dataclass(slots=True)
class AccountResult:
    """What syncing an account did.

    Attributes:
        account: The account id.
        folders: Each folder synced, in order.
        swept: Whether this run completed a sweep of the account, which "only copy" needs. It
            clears the account's dirty mark, unless a write has set it since the run began,
            which the sweep may not have seen: that mark stays for a sweep begun after the
            write (#265).
        error: Why the sync stopped early, such as a dropped connection, or None. Untrusted
            text, since it can quote the server.
        incomplete: Why no account sweep was completed, or None when one was. Untrusted text,
            since it can name the server's folders or quote the server.
    """

    account: str
    folders: list[FolderResult] = field(default_factory=list)
    swept: bool = False
    error: str | None = None
    incomplete: str | None = None

    @property
    def failed(self) -> list[FolderResult]:
        """The folders that couldn't be synced."""
        return [folder for folder in self.folders if folder.error is not None]

    def record(self, result: FolderResult) -> None:
        """Add a folder's result, merging it with that folder's earlier rounds.

        Args:
            result: The result.
        """
        for earlier in self.folders:
            if earlier.folder == result.folder:
                earlier.absorb(result)
                return
        self.folders.append(result)


@dataclass(frozen=True, slots=True)
class FolderStarted:
    """A folder's sync has begun.

    Attributes:
        account: The account id.
        folder: The folder's name. Untrusted text (D20).
        number: Its place in this round, from 1.
        count: How many folders this round syncs.
    """

    account: str
    folder: str
    number: int
    count: int


@dataclass(frozen=True, slots=True)
class HeadersFetched:
    """Another batch of a folder's new header rows is in the cache.

    Attributes:
        account: The account id.
        folder: The folder's name. Untrusted text (D20).
        fetched: How many of the folder's new messages have been fetched so far.
        total: How many there are to fetch.
    """

    account: str
    folder: str
    fetched: int
    total: int


@dataclass(frozen=True, slots=True)
class HeadersFetchedAgain:
    """Another batch of a folder's minimal rows has had its header rows fetched again.

    The daily retry reports one per batch, as the fetch of new mail reports
    :class:`HeadersFetched`, whatever the batch's header rows held, and even when the server
    refused the batch: once the batch is done, the minimal fetch of its rows that an earlier
    version cached included (#242).

    Attributes:
        account: The account id.
        folder: The folder's name. Untrusted text (D20).
        fetched: How many of the folder's minimal rows the retry has asked for so far.
        total: How many it asks for in all.
    """

    account: str
    folder: str
    fetched: int
    total: int


@dataclass(frozen=True, slots=True)
class FolderFinished:
    """A folder's sync has ended, in this round.

    Attributes:
        account: The account id.
        result: What this round found in the folder: a copy of its own, which later rounds
            don't change.
    """

    account: str
    result: FolderResult


#: What sync reports to its progress callback.
type SyncEvent = FolderStarted | HeadersFetched | HeadersFetchedAgain | FolderFinished


def _now() -> datetime:
    """Tell the time.

    Returns:
        The current time, in UTC.
    """
    return datetime.now(UTC)


#: Called for each message whose flags a sync changed: the folder as the server lists it, its
#: UIDVALIDITY, the message's UID, and its flags now. #9's writes use it to rename the vault
#: files of the copies whose flags changed elsewhere, such as in webmail (D2).
type FlagsChanged = Callable[[str, int, int, frozenset[str]], object]


def sync_account(
    session: ImapSession,
    cache: sqlite3.Connection,
    account: str,
    *,
    folder: str | None = None,
    progress: Callable[[SyncEvent], object] | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    clock: Callable[[], datetime] = _now,
    flags_changed: FlagsChanged | None = None,
) -> AccountResult:
    """Sync an account's folders into the header cache, and sweep the account if asked.

    The caller holds the account's :func:`account_lock`, and owns the session and the cache:
    this function neither opens nor closes them. Server errors don't raise: they end up in the
    result, a folder's in its :class:`FolderResult` and a dropped connection's in
    :attr:`AccountResult.error`.

    Args:
        session: A logged-in, read-only session on the account's server.
        cache: The cache, from :func:`mail_archive.core.db.connect` with the ``CACHE`` schema.
        account: The account id.
        folder: Sync only this folder, which never completes an account sweep. None sweeps
            the whole account. ``INBOX`` matches in any case.
        progress: Called with each :data:`SyncEvent`, outside any transaction. To cancel the
            sync, raise from it; the exception comes out of this function, with the cache left
            consistent.
        batch_size: How many header rows each ``UID FETCH`` asks for.
        clock: Tells the time, for the cache's timestamps, the hourly flags fetch and the daily
            retry of minimal rows.
        flags_changed: Called, outside any transaction, for each message whose flags this sync
            changed, before the next batch (:data:`FlagsChanged`). It costs one extra read per
            batch of flags, and nothing when it is None. Gmail's labels don't count: a vault
            file name holds flags alone (D2).

    Returns:
        What the sync did, folder by folder, and whether it completed an account sweep.

    Raises:
        TypeError: If the session can write (:func:`~mail_archive.core.imap.refuse_writable`):
            then nothing is sent, and the cache isn't touched.
        ValueError: If ``batch_size`` is below 1.
        sqlite3.Error: If the cache can't be written.
    """
    refuse_writable(session, "sync")
    if batch_size < 1:
        raise ValueError(f"the batch size must be at least 1, not {batch_size}")
    return _AccountSync(session, cache, account, progress, batch_size, clock, flags_changed).run(
        folder
    )


class _OutOfRange(ValueError):
    """A number from the server doesn't fit in an SQLite integer."""


#: What building a row, or checking it with _storable(), raises when something in it can't be
#: stored: a number out of range (_OutOfRange, or OverflowError), or text that isn't valid
#: Unicode, such as an unpaired surrogate (UnicodeEncodeError, a ValueError).
_UNSTORABLE = (ValueError, OverflowError)


def _storable(values: dict[str, object]) -> dict[str, object]:
    """Check that SQLite can store a row's values, as sqlite3 binds them.

    sqlite3 stores text as UTF-8, which has no form for an unpaired surrogate, and integers in
    64 bits. A value that breaks either would fail its whole batch's write, so each row is
    checked on its own first.

    Args:
        values: The row's values, by column.

    Returns:
        The same values.

    Raises:
        UnicodeEncodeError: If a text value holds an unpaired surrogate.
        _OutOfRange: If an integer doesn't fit in 64 bits.
    """
    for value in values.values():
        if isinstance(value, str):
            value.encode("utf-8")
        elif isinstance(value, int) and not -_INT64 - 1 <= value <= _INT64:
            raise _OutOfRange(value)
    return values


def _why(error: Exception) -> str:
    """Say why a row can't be stored, without quoting what is in it (docs/decisions.md, D16).

    Args:
        error: What building or checking the row raised.

    Returns:
        The reason, to follow "since".
    """
    if isinstance(error, _OutOfRange | OverflowError):
        return "a number in it is too large"
    if isinstance(error, UnicodeError):
        return "it holds text that isn't valid Unicode"
    return f"building it raised {type(error).__name__}"


def _int64(value: int | None) -> int | None:
    """Check that a number from the server fits in an SQLite integer.

    Args:
        value: The number, or None.

    Returns:
        The number.

    Raises:
        _OutOfRange: If it is negative or doesn't fit.
    """
    if value is not None and not 0 <= value <= _INT64:
        raise _OutOfRange(value)
    return value


def _threading_values(row: IdentityRow) -> dict[str, object]:
    """Turn what threads an identity row's message into a minimal row's values.

    That is its header's In-Reply-To, References and Date (#136, cache migration 0010), and on
    Gmail its X-GM-THRID (#242, 0011). None of them may cost the message its minimal row, which
    lets its folder's sweep complete, so a value SQLite can't store, such as text that isn't
    valid Unicode, or an X-GM-THRID beyond its integers, is left out, as one that can't be read
    is.

    Args:
        row: The identity row.

    Returns:
        The values of the columns that hold what the minimal fetch read for threading
        (:data:`_THREADING`).
    """
    date = None if row.date is None else int(row.date.timestamp())
    try:
        thrid = _int64(row.gm_thrid)
    except _OutOfRange:
        thrid = None
    read = (row.in_reply_to, row.references, date, thrid)
    values: dict[str, object] = {}
    for column, value in zip(_THREADING, read, strict=True):
        try:
            values[column] = _storable({column: value})[column]
        except _UNSTORABLE:
            values[column] = None
    return values


def _json(values: Iterable[object]) -> str:
    """Write a list as compact JSON, keeping non-ASCII characters as they are.

    Args:
        values: The items.

    Returns:
        The JSON array.
    """
    return json.dumps(list(values), ensure_ascii=False, separators=(",", ":"))


def _batches[T](items: Sequence[T], size: int) -> Iterator[Sequence[T]]:
    """Split a sequence into runs of at most ``size`` items.

    Args:
        items: The items.
        size: The most in one run.

    Yields:
        Each run, in order.
    """
    for start in range(0, len(items), size):
        yield items[start : start + size]


@dataclass(slots=True)
class _Snapshot:
    """What the cache holds for a folder, as of its last complete sweep.

    Attributes:
        uidvalidity: The UIDVALIDITY of its rows.
        uidnext: UIDNEXT from the STATUS that began that sweep.
        messages: How many of its messages were present at the end of it.
        highest_modseq: HIGHESTMODSEQ from that STATUS, or None without CONDSTORE.
        last_flags_sweep: When every message's flags were last fetched, in Unix seconds.
        last_header_retry: When the header rows of its minimal rows were last fetched again, in
            Unix seconds, or None if they never have been. Unlike the rest, it is written as the
            retry starts, whether or not the folder's sync then completes.
    """

    uidvalidity: int | None
    uidnext: int | None
    messages: int | None
    highest_modseq: int | None
    last_flags_sweep: int | None
    last_header_retry: int | None

    def same_mail(self, status: FolderStatus) -> bool:
        """Whether the folder holds the mail the cache has: none arrived, left or was renumbered.

        Arrivals move UIDNEXT on, and anything leaving without one lowers MESSAGES.

        Args:
            status: The folder's STATUS now.

        Returns:
            True if UIDVALIDITY, UIDNEXT and MESSAGES all match.
        """
        return (status.uidvalidity, status.uidnext, status.messages) == (
            self.uidvalidity,
            self.uidnext,
            self.messages,
        )


# Writes a header row or a minimal row. A row the cache already has under the same UID, which
# is no longer present, is overwritten, and present again; it keeps the sha256 of its bytes, if
# known, since a message's bytes never change under its UID, and stays marked renumbered if it
# was (migrations/cache/0005_link_by_bytes.sql). It is threaded again, as a minimal row may have
# become a header row, with References (0007).
_INSERT = """
INSERT INTO server_messages (
    account, folder_id, uidvalidity, uid, identity, message_id, gm_msgid, gm_thrid, labels,
    flags, internal_date, size, subject, from_name, from_address, to_names, to_addresses,
    cc_names, cc_addresses, date, has_attachment, in_reply_to, refs, list_unsubscribe,
    precedence, auto_submitted, unreadable_headers, minimal_in_reply_to, minimal_refs,
    minimal_date, minimal_gm_thrid, minimal_fetch, renumbered
) VALUES (
    :account, :folder_id, :uidvalidity, :uid, :identity, :message_id, :gm_msgid, :gm_thrid,
    :labels, :flags, :internal_date, :size, :subject, :from_name, :from_address, :to_names,
    :to_addresses, :cc_names, :cc_addresses, :date, :has_attachment, :in_reply_to, :refs,
    :list_unsubscribe, :precedence, :auto_submitted, :unreadable_headers, :minimal_in_reply_to,
    :minimal_refs, :minimal_date, :minimal_gm_thrid, :minimal_fetch, :renumbered
)
ON CONFLICT (folder_id, uidvalidity, uid) DO UPDATE SET
    identity = excluded.identity,
    message_id = excluded.message_id,
    gm_msgid = excluded.gm_msgid,
    gm_thrid = excluded.gm_thrid,
    labels = excluded.labels,
    flags = excluded.flags,
    internal_date = excluded.internal_date,
    size = excluded.size,
    subject = excluded.subject,
    from_name = excluded.from_name,
    from_address = excluded.from_address,
    to_names = excluded.to_names,
    to_addresses = excluded.to_addresses,
    cc_names = excluded.cc_names,
    cc_addresses = excluded.cc_addresses,
    date = excluded.date,
    has_attachment = excluded.has_attachment,
    in_reply_to = excluded.in_reply_to,
    refs = excluded.refs,
    list_unsubscribe = excluded.list_unsubscribe,
    precedence = excluded.precedence,
    auto_submitted = excluded.auto_submitted,
    unreadable_headers = excluded.unreadable_headers,
    minimal_in_reply_to = excluded.minimal_in_reply_to,
    minimal_refs = excluded.minimal_refs,
    minimal_date = excluded.minimal_date,
    minimal_gm_thrid = excluded.minimal_gm_thrid,
    minimal_fetch = excluded.minimal_fetch,
    renumbered = max(renumbered, excluded.renumbered),
    present = 1,
    superseded = 0,
    thread = NULL
"""

# The columns that only a header row fills. A minimal row leaves them NULL: it holds where the
# message is, its identity, message_id and size, and gm_msgid on Gmail.
_HEADER_ONLY = (
    "gm_thrid",
    "labels",
    "flags",
    "internal_date",
    "subject",
    "from_name",
    "from_address",
    "to_names",
    "to_addresses",
    "cc_names",
    "cc_addresses",
    "date",
    "has_attachment",
    "in_reply_to",
    "refs",
    "list_unsubscribe",
    "precedence",
    "auto_submitted",
)

# What a minimal row keeps of what the minimal fetch reads for threading it: its whole header's
# first In-Reply-To and References fields and its Date (0010), and on Gmail its X-GM-THRID
# (0011). A header row's in_reply_to, refs, date and gm_thrid say the same.
_THREADING = ("minimal_in_reply_to", "minimal_refs", "minimal_date", "minimal_gm_thrid")

# The columns that only a minimal row fills, and a header row leaves NULL: what threads it, and
# which version of the minimal fetch read that (MINIMAL_FETCH, 0011).
_MINIMAL_ONLY = (*_THREADING, "minimal_fetch")

# Changes a present message's flags and, on Gmail, labels, counting only real changes. A minimal
# row has neither, and keeps it that way: it holds only what the minimal fetch returned.
_UPDATE_FLAGS = """
UPDATE server_messages SET flags = :flags, labels = coalesce(:labels, labels)
WHERE folder_id = :folder_id AND uidvalidity = :uidvalidity AND uid = :uid AND present = 1
    AND unreadable_headers = 0
    AND (flags IS NOT :flags OR labels IS NOT coalesce(:labels, labels))
"""

# Replaces a minimal row with the header row that the daily retry read, in place, so the row is
# what a header row fetched afresh would be. Only a present minimal row changes, and only when the
# header row gives the message the same identity, so a retry can't add a message, bring back one
# no longer present, or give one another identity than its other rows and its vault copy have.
# The row is threaded again, by what the header row says (0007), which takes over from what the
# minimal fetch read for threading it (0010, 0011).
_READ_AGAIN = """
UPDATE server_messages SET
    message_id = :message_id,
    gm_msgid = :gm_msgid,
    gm_thrid = :gm_thrid,
    labels = :labels,
    flags = :flags,
    internal_date = :internal_date,
    size = :size,
    subject = :subject,
    from_name = :from_name,
    from_address = :from_address,
    to_names = :to_names,
    to_addresses = :to_addresses,
    cc_names = :cc_names,
    cc_addresses = :cc_addresses,
    date = :date,
    has_attachment = :has_attachment,
    in_reply_to = :in_reply_to,
    refs = :refs,
    list_unsubscribe = :list_unsubscribe,
    precedence = :precedence,
    auto_submitted = :auto_submitted,
    unreadable_headers = 0,
    minimal_in_reply_to = NULL,
    minimal_refs = NULL,
    minimal_date = NULL,
    minimal_gm_thrid = NULL,
    minimal_fetch = NULL,
    thread = NULL
WHERE folder_id = :folder_id AND uidvalidity = :uidvalidity AND uid = :uid AND present = 1
    AND unreadable_headers = 1 AND identity IS :identity
"""

# Fills a minimal row that another version of the minimal fetch read (MINIMAL_FETCH, 0011) with
# what this one reads, in place, as the daily retry fetches it again: a row cached before the
# minimal fetch kept what threads a message. Only a present minimal row of another version
# changes, and only when the minimal fetch gives the message the same identity, so what state
# reads of it never changes (D9, invariant 3): only what threads it, which it is threaded again by.
_FILL_MINIMAL = """
UPDATE server_messages SET
    minimal_in_reply_to = :minimal_in_reply_to,
    minimal_refs = :minimal_refs,
    minimal_date = :minimal_date,
    minimal_gm_thrid = :minimal_gm_thrid,
    minimal_fetch = :minimal_fetch,
    thread = NULL
WHERE folder_id = :folder_id AND uidvalidity = :uidvalidity AND uid = :uid AND present = 1
    AND unreadable_headers = 1 AND identity IS :identity AND minimal_fetch IS NOT :minimal_fetch
"""

# Finds the row that _READ_AGAIN left as it was, if it is still a present minimal row whose
# identity isn't the header row's. A row it doesn't find was changed during the folder's sync by
# something else that writes the cache.
_ANOTHER_IDENTITY = """
SELECT 1 FROM server_messages
WHERE folder_id = :folder_id AND uidvalidity = :uidvalidity AND uid = :uid AND present = 1
    AND unreadable_headers = 1 AND identity IS NOT :identity
"""


class _AccountSync:
    """One run of sync over one account: its folder list, then its folders, round by round."""

    def __init__(
        self,
        session: ImapSession,
        cache: sqlite3.Connection,
        account: str,
        progress: Callable[[SyncEvent], object] | None,
        batch_size: int,
        clock: Callable[[], datetime],
        flags_changed: FlagsChanged | None = None,
    ) -> None:
        """Set up the run.

        Args:
            session: The session.
            cache: The cache.
            account: The account id.
            progress: The progress callback, if any.
            batch_size: Header rows per fetch.
            clock: The clock.
            flags_changed: Called for each message whose flags this sync changed, if any.
        """
        self.session = session
        self.cache = cache
        self.account = account
        self.progress = progress
        self.batch_size = batch_size
        self.clock = clock
        self.flags_changed = flags_changed
        self.gmail = False
        self.condstore = False
        # Whether the last LIST left out a folder and so made mail gone, which another must
        # confirm: a folder missing from one LIST may be back in the next.
        self.dropped = False
        # How many dirty marks writes had set on the account as the run began, before it read
        # anything from the server: a sweep clears the mark only if no write has set one since
        # (#265).
        self.write_marks = 0

    # --- The account ------------------------------------------------------------------------

    def run(self, only: str | None) -> AccountResult:
        """Sync one folder, or sweep the account.

        Args:
            only: The one folder to sync, or None for a sweep.

        Returns:
            What the run did.
        """
        result = AccountResult(self.account)
        with transaction(self.cache):
            self.cache.execute(
                "INSERT INTO accounts (id) VALUES (?) ON CONFLICT DO NOTHING", (self.account,)
            )
            # Before anything is read from the server: a write marked after this may have come
            # after the sweep read the folders it changed (#265, _sweep()).
            (self.write_marks,) = self.cache.execute(
                "SELECT write_marks FROM accounts WHERE id = ?", (self.account,)
            ).fetchone()
        try:
            capabilities = self.session.capabilities()
            self.gmail = "X-GM-EXT-1" in capabilities
            self.condstore = "CONDSTORE" in capabilities
            listed = self._list()
            if only is None:
                self._sweep(listed, result)
            else:
                self._one_folder(listed, only, result)
        except ImapError as error:
            # The connection is gone, or the server refused LIST: nothing more can be read.
            result.error = str(error)
            result.incomplete = result.incomplete or "the sync stopped early"
            logger.warning("sync of %s stopped: %s", self.account, safe_line(result.error))
        self._thread()
        return result

    def _sweep(self, listed: list[FolderInfo], result: AccountResult) -> None:
        """Sync every folder the account sweeps, round after round until nothing moves.

        Args:
            listed: The folders from LIST.
            result: Where to record what happens.
        """
        problem: str | None = None
        for round_number in range(1, MAX_SWEEP_ROUNDS + 1):
            if self.gmail and not any(
                folder.selectable and folder.special_use == "\\All" for folder in listed
            ):
                result.error = result.incomplete = (
                    "Gmail's All Mail isn't shown over IMAP, so there is nothing to sync; turn "
                    "on 'Show in IMAP' for it in Gmail's settings, under Labels"
                )
                return
            problem = self._missing(listed)
            swept = self._swept(listed)
            # Mail made gone by the LIST before this round counts as movement, so another
            # round, with another LIST, has to agree before the sweep can complete.
            moved, self.dropped = self.dropped, False
            for number, (folder_id, name) in enumerate(swept, start=1):
                moved = self._sync_folder(folder_id, name, number, len(swept), result) or moved
            if result.failed:
                count = len(result.failed)
                result.incomplete = f"{count} folder{'s' if count > 1 else ''} couldn't be synced"
                return
            if not moved:
                break
            if round_number == MAX_SWEEP_ROUNDS:
                result.incomplete = (
                    "mail kept arriving or moving during the sync, so the sweep isn't complete; "
                    "the next sync will finish it"
                )
                return
            listed = self._list()
        if problem is None and self.gmail:
            problem = self._size_limited()
        if problem is not None:
            result.incomplete = problem
            logger.warning("no complete sweep of %s: %s", self.account, safe_line(problem))
            return
        with transaction(self.cache):
            self.cache.execute(
                "UPDATE accounts SET last_complete_sweep = ? WHERE id = ?",
                (self._stamp(), self.account),
            )
            # Sync's own marks are findings this sweep has now confirmed, and a write's from
            # before the run began came before anything it read. A write's mark since may have
            # come after this sweep's last round read the folders it changed, so it stays for a
            # sweep that began after it (#265).
            cleared = self.cache.execute(
                "UPDATE accounts SET dirty = 0 WHERE id = ? AND write_marks = ?",
                (self.account, self.write_marks),
            ).rowcount
        result.swept = True
        if cleared:
            logger.info("completed a sweep of %s", self.account)
        else:
            logger.info(
                "completed a sweep of %s; a move or a delete made during it keeps the account "
                "dirty until a sweep that began after it",
                self.account,
            )

    def _one_folder(self, listed: list[FolderInfo], name: str, result: AccountResult) -> None:
        """Sync one folder, which never counts as a sweep of the account.

        Args:
            listed: The folders from LIST.
            name: The folder asked for.
            result: Where to record what happens.
        """
        wanted = "INBOX" if name.upper() == "INBOX" else name
        swept = {folder_name: folder_id for folder_id, folder_name in self._swept(listed)}
        if wanted not in swept:
            if not any(folder.name == wanted for folder in listed):
                why = "the server lists no such folder"
            elif self.gmail:
                why = "on Gmail, INBOX and labels are views of All Mail, which sync covers"
            else:
                why = "it can't hold messages"
            choices = ", ".join(sorted(swept)) or "none"
            result.error = f"can't sync folder {wanted!r}: {why}; the folders to sync: {choices}"
            result.incomplete = result.error
            return
        self._sync_folder(swept[wanted], wanted, 1, 1, result)
        result.incomplete = "only one folder was synced, which isn't a sweep of the account"

    def _list(self) -> list[FolderInfo]:
        """List the folders, and record them in the cache.

        Folders the list no longer shows, or that sync no longer sweeps, lose their messages
        and their state, so if they come back they are fetched afresh.

        Returns:
            The folders.
        """
        listed = self.session.list_folders()
        rows = [
            {
                "account": self.account,
                "name": folder.name,
                "delimiter": folder.delimiter,
                "special_use": folder.special_use,
                "selectable": int(folder.selectable),
                "swept": int(self._sweeps(folder)),
            }
            for folder in listed
        ]
        with transaction(self.cache):
            self.cache.execute("UPDATE folders SET listed = 0 WHERE account = ?", (self.account,))
            self.cache.executemany(
                """
                INSERT INTO folders (account, name, delimiter, special_use, selectable, swept)
                VALUES (:account, :name, :delimiter, :special_use, :selectable, :swept)
                ON CONFLICT (account, name) DO UPDATE SET
                    delimiter = excluded.delimiter,
                    special_use = excluded.special_use,
                    selectable = excluded.selectable,
                    swept = excluded.swept,
                    listed = 1
                """,
                rows,
            )
            gone = self.cache.execute(
                "UPDATE server_messages SET present = 0 WHERE present = 1 AND folder_id IN ("
                "SELECT id FROM folders WHERE account = ? AND (listed = 0 OR swept = 0))",
                (self.account,),
            ).rowcount
            if gone:
                self._mark_dirty()
                self.dropped = True
            self.cache.execute(
                "UPDATE folders SET uidvalidity = NULL, uidnext = NULL, messages = NULL, "
                "highest_modseq = NULL, last_complete_sweep = NULL, last_flags_sweep = NULL, "
                "last_header_retry = NULL WHERE account = ? AND (listed = 0 OR swept = 0)",
                (self.account,),
            )
        return listed

    def _sweeps(self, folder: FolderInfo) -> bool:
        """Whether sync sweeps a folder.

        Args:
            folder: The folder.

        Returns:
            True for every folder that can hold messages, except that on Gmail only the
            ``\\All``, ``\\Trash`` and ``\\Junk`` folders are swept.
        """
        if not folder.selectable:
            return False
        return folder.special_use in GMAIL_SWEPT if self.gmail else True

    def _swept(self, listed: list[FolderInfo]) -> list[tuple[int, str]]:
        """Find the cache ids of the folders to sweep, in LIST order.

        Args:
            listed: The folders from LIST.

        Returns:
            ``(folder id, name)`` for each folder sync sweeps.
        """
        ids = dict(
            self.cache.execute(
                "SELECT name, id FROM folders WHERE account = ? AND listed = 1 AND swept = 1",
                (self.account,),
            ).fetchall()
        )
        swept: list[tuple[int, str]] = []
        for folder in listed:
            if folder.name in ids and all(name != folder.name for _, name in swept):
                swept.append((ids[folder.name], folder.name))
        return swept

    def _missing(self, listed: list[FolderInfo]) -> str | None:
        """Say what a complete sweep needs that the folder list lacks.

        Args:
            listed: The folders from LIST.

        Returns:
            The problem, or None. The folders that are listed can still be synced. Untrusted
            text, since it can name a folder.
        """
        counts = Counter(folder.name for folder in listed)
        swept = {folder.name for folder in listed if self._sweeps(folder)}
        if repeated := sorted(name for name in swept if counts[name] > 1):
            # Such as "&2AA-" and "&-2AA-", which decode alike: only one of them can be synced.
            # A name that no swept folder has, such as a Gmail label's, holds no mail of its own.
            if "INBOX" in repeated:
                # Such as INBOX and "Inbox": any spelling opens as INBOX, so a folder a server
                # keeps apart under another one can't be opened at all.
                return (
                    "the server also lists a folder whose name is INBOX spelled another way, "
                    "such as 'Inbox'; INBOX itself syncs, but that folder can't be told apart "
                    "from it, so no sweep can complete; rename that folder in another mail client"
                )
            return (
                f"the server lists more than one folder named '{repeated[0]}', which can't be "
                "told apart, so not all of their mail can be synced; rename one of them in "
                "another mail client"
            )
        if self.gmail:
            uses = {folder.special_use for folder in listed if folder.selectable}
            hidden = [_GMAIL_NAMES[use] for use in GMAIL_SWEPT[1:] if use not in uses]
            if not hidden:
                return None
            one = len(hidden) == 1
            return (
                f"Gmail's {' and '.join(hidden)} {'is' if one else 'are'} not shown over IMAP, "
                f"so the mail there can't be counted; turn on 'Show in IMAP' for "
                f"{'it' if one else 'them'} in Gmail's settings, under Labels"
            )
        if not any(folder.name == "INBOX" and folder.selectable for folder in listed):
            return "the server's folder list has no INBOX, so it can't be trusted to be complete"
        return None

    def _size_limited(self) -> str | None:
        """Say whether Gmail's folder size limit may be hiding mail from a swept folder.

        The limit applies to every IMAP folder, and Trash and Spam count as much as All Mail:
        mail in them is still on the server. Called once a sweep's rounds are done, when the
        cache's count for each folder is the one that the last ``STATUS`` reported.

        Returns:
            The problem, naming each folder at a limit, or None.
        """
        counts = dict(
            self.cache.execute(
                "SELECT special_use, messages FROM folders "
                "WHERE account = ? AND listed = 1 AND swept = 1",
                (self.account,),
            ).fetchall()
        )
        capped = [
            f"{_GMAIL_NAMES[use]} ({counts[use]:,} messages)"
            for use in GMAIL_SWEPT
            if counts.get(use) in GMAIL_FOLDER_LIMITS
        ]
        if not capped:
            return None
        return (
            f"Gmail's {' and '.join(capped)} {'shows' if len(capped) == 1 else 'each show'} "
            "exactly a count that Gmail's 'Folder size limits' setting can cut an IMAP folder "
            "to, so older mail may be hidden; choose 'Do not limit the number of messages in an "
            "IMAP folder' in Gmail's settings, under Forwarding and POP/IMAP"
        )

    # --- One folder -------------------------------------------------------------------------

    def _sync_folder(
        self, folder_id: int, name: str, number: int, count: int, account: AccountResult
    ) -> bool:
        """Sync one folder, recording what happened, a failure included.

        Args:
            folder_id: Its id in the cache.
            name: Its name.
            number: Its place in this round.
            count: How many folders this round syncs.
            account: Where to record the folder's result.

        Returns:
            Whether mail arrived, left or was renumbered, which another round must check.

        Raises:
            ImapConnectionError: If the connection is gone. The folder is recorded as failed,
                and marked stale, first.
        """
        self._emit(FolderStarted(self.account, name, number, count))
        try:
            result, moved = self._sync(folder_id, name)
        except (ImapCommandError, _OutOfRange) as error:
            self._mark_stale(folder_id)
            why = str(error) if isinstance(error, ImapCommandError) else "a number is too large"
            result, moved = FolderResult(name, unchanged=False, error=why), True
        except ImapConnectionError as error:
            self._mark_stale(folder_id)
            failure = FolderResult(name, unchanged=False, error=str(error))
            account.record(failure)
            self._emit(FolderFinished(self.account, replace(failure)))
            raise
        account.record(result)
        if result.error is not None:
            logger.warning("couldn't sync %s: %s", safe_line(name), safe_line(result.error))
        elif not result.unchanged:
            logger.info(
                "synced %s: %d new, %d changed, %d removed%s",
                safe_line(name),
                result.new,
                result.changed,
                result.removed,
                ", after a UIDVALIDITY change" if result.reset else "",
            )
        self._thread()
        # A copy: the account's result for the folder absorbs later rounds, and a listener in
        # another thread must not see this event change.
        self._emit(FolderFinished(self.account, replace(result)))
        return moved

    def _sync(self, folder_id: int, name: str) -> tuple[FolderResult, bool]:
        """Do the steps of a folder's sync, from STATUS to marking it complete.

        Args:
            folder_id: Its id in the cache.
            name: Its name.

        Returns:
            What happened, and whether mail arrived, left or was renumbered.

        Raises:
            ImapCommandError: If the server refuses a command.
            ImapConnectionError: If the connection is gone.
            _OutOfRange: If STATUS or EXAMINE reports a number too large to store.
        """
        snapshot = self._snapshot(folder_id)
        status = self.session.status(name)
        for value in (status.uidvalidity, status.uidnext, status.messages, status.highest_modseq):
            _int64(value)
        now = self._stamp()
        # A CONDSTORE server reports HIGHESTMODSEQ 0 for a folder that keeps no mod-sequences.
        folder_condstore = self.condstore and bool(status.highest_modseq)
        flags_due = (
            not folder_condstore
            and bool(snapshot.messages)
            and (
                snapshot.last_flags_sweep is None
                or now - snapshot.last_flags_sweep >= FULL_FLAGS_INTERVAL.total_seconds()
            )
        )
        moved = not snapshot.same_mail(status)
        if not moved and status.highest_modseq == snapshot.highest_modseq and not flags_due:
            with transaction(self.cache):
                self.cache.execute(
                    "UPDATE folders SET stale = 0, last_complete_sweep = ? WHERE id = ?",
                    (now, folder_id),
                )
            return FolderResult(name, unreadable=self._unreadable(folder_id)), False

        self._mark_stale(folder_id)
        result = FolderResult(name, unchanged=False)
        select = self.session.examine(name)
        uidvalidity = _int64(select.uidvalidity)
        numbered_alike = status.uidvalidity == uidvalidity
        with transaction(self.cache):
            superseded = self.cache.execute(
                "UPDATE server_messages SET present = 0, superseded = 1 "
                "WHERE folder_id = ? AND uidvalidity <> ? AND superseded = 0",
                (folder_id, uidvalidity),
            ).rowcount
            if superseded:
                self._mark_dirty()
                # The folder's state described the rows just superseded. Forgotten, a STATUS
                # that matches it again, as one can after a glitch, can't pass the folder as
                # unchanged, and its flags are fetched in full rather than CHANGEDSINCE an old
                # mod-sequence, which a new UIDVALIDITY may have restarted. UIDVALIDITY stays,
                # so the next sync still sees the reset and drops the superseded copies.
                self.cache.execute(
                    "UPDATE folders SET uidnext = NULL, messages = NULL, highest_modseq = NULL "
                    "WHERE id = ?",
                    (folder_id,),
                )
        result.reset = superseded > 0 or snapshot.uidvalidity not in (None, uidvalidity)
        known: set[int] = set()
        minimal: set[int] = set()  # The minimal rows among them, which never hold flags.
        for uid, unreadable in self.cache.execute(
            "SELECT uid, unreadable_headers FROM server_messages "
            "WHERE folder_id = ? AND uidvalidity = ? AND present = 1",
            (folder_id, uidvalidity),
        ):
            known.add(uid)
            if unreadable:
                minimal.add(uid)
        fresh = not known
        moved = (
            moved
            or result.reset
            or select.exists != snapshot.messages
            or (select.uidnext is not None and select.uidnext != snapshot.uidnext)
        )

        gone: set[int] = set()
        new: list[int] = []
        if moved:
            on_server = set(self.session.search_all_uids())
            new = sorted(on_server - known)
            gone = known - on_server
        missing = self._fetch_new(folder_id, name, uidvalidity, new, result)

        flags_swept = fresh
        if fresh:
            pass  # Every row was just fetched, flags and all.
        elif folder_condstore and snapshot.highest_modseq is not None:
            if snapshot.highest_modseq != status.highest_modseq or (
                select.highest_modseq is not None
                and select.highest_modseq != snapshot.highest_modseq
            ):
                changes = self.session.fetch_changed_since(snapshot.highest_modseq)
                result.changed += self._apply_flags(folder_id, uidvalidity, name, changes)
        elif flags_due or folder_condstore:
            # Hourly without CONDSTORE; with it, once, when there's no mod-sequence to start from.
            # A minimal row's flags would never be stored, so they aren't asked for.
            for batch in _batches(sorted(known - gone - minimal), FLAGS_BATCH_SIZE):
                rows = self.session.fetch_flags(batch)
                result.changed += self._apply_flags(folder_id, uidvalidity, name, rows)
            flags_swept = True

        if gone:
            with transaction(self.cache):
                self.cache.executemany(
                    "UPDATE server_messages SET present = 0 "
                    "WHERE folder_id = ? AND uidvalidity = ? AND uid = ?",
                    [(folder_id, uidvalidity, uid) for uid in sorted(gone)],
                )
                self._mark_dirty()
            result.removed = len(gone)

        # The daily retry rides on this EXAMINE: a quiet folder stopped after STATUS, above.
        retry = sorted(minimal - gone)
        if retry and (
            snapshot.last_header_retry is None
            or now - snapshot.last_header_retry >= HEADER_RETRY_INTERVAL.total_seconds()
        ):
            self._read_again(folder_id, name, uidvalidity, retry, now)

        result.unreadable = self._unreadable(folder_id)
        if missing:
            # Gone because another client expunged them meanwhile, or there, but not even the
            # minimal fetch could read them.
            unknown = sorted(missing & set(self.session.search_all_uids()))
            if unknown:
                for uid in unknown:
                    logger.warning(
                        "couldn't read UID %d of %s, not even enough to identify it",
                        uid,
                        safe_line(name),
                    )
                one = len(unknown) == 1
                result.error = (
                    f"{len(unknown)} message{'' if one else 's'} couldn't be read, not even "
                    f"enough to identify {'it' if one else 'them'}; the log says which"
                )
                return result, True

        with transaction(self.cache):
            self.cache.execute(
                """
                UPDATE folders SET
                    uidvalidity = :uidvalidity,
                    uidnext = :uidnext,
                    messages = (
                        SELECT count(*) FROM server_messages
                        WHERE folder_id = :id AND present = 1
                    ),
                    highest_modseq = :highest_modseq,
                    last_complete_sweep = :now,
                    last_flags_sweep = CASE WHEN :flags_swept THEN :now ELSE last_flags_sweep END,
                    stale = 0
                WHERE id = :id
                """,
                {
                    "id": folder_id,
                    "uidvalidity": uidvalidity,
                    # STATUS came before EXAMINE. If UIDVALIDITY changed in between, STATUS's
                    # counters are in the old numbering, so the next sync starts afresh.
                    "uidnext": status.uidnext if numbered_alike else None,
                    "highest_modseq": status.highest_modseq if numbered_alike else None,
                    "now": now,
                    "flags_swept": int(flags_swept),
                },
            )
            if result.reset:
                # The old copies of messages fetched again are duplicates. Those that left the
                # server at the reset stay, no longer present, like expunged mail.
                self.cache.execute(
                    """
                    DELETE FROM server_messages
                    WHERE folder_id = :id AND superseded = 1 AND identity IN (
                        SELECT identity FROM server_messages
                        WHERE folder_id = :id AND present = 1 AND identity IS NOT NULL
                    )
                    """,
                    {"id": folder_id},
                )
        return result, moved

    def _fetch_new(
        self,
        folder_id: int,
        name: str,
        uidvalidity: int,
        new: list[int],
        result: FolderResult,
    ) -> set[int]:
        """Fetch the header rows of new messages, in batches, writing each batch in one go.

        A message whose header row can't be read, or can't be stored, gets a minimal row
        instead, from the minimal fetch, written with its batch. Each row is checked before the
        batch is written, so one that can't be stored costs only its own message. When the
        folder's UIDVALIDITY changed, each row is marked ``renumbered``: a server may report
        another size for what it renumbers, so state can't match such a row without a
        Message-ID to a vault copy until its bytes do (#78).

        Args:
            folder_id: The folder's id in the cache.
            name: Its name.
            uidvalidity: The UIDVALIDITY the UIDs belong to.
            new: The UIDs to fetch, ascending.
            result: Where to count them; its ``reset`` says whether the folder was renumbered.

        Returns:
            The UIDs asked for that got no row that could be stored, not even a minimal one.
        """
        missing: set[int] = set()
        done = 0
        for batch in _batches(new, self.batch_size):
            rows = self.session.fetch_headers(batch)
            values = []
            for row in rows:
                try:
                    values.append(_storable(self._row_values(folder_id, uidvalidity, row)))
                except _UNSTORABLE as error:
                    logger.warning(
                        "left out UID %d of %s: its header row can't be stored, since %s",
                        row.uid,
                        safe_line(name),
                        _why(error),
                    )
            unread = sorted(set(batch) - {value["uid"] for value in values})
            if unread:
                values += self._minimal_rows(folder_id, name, uidvalidity, unread)
            for value in values:
                value["renumbered"] = int(result.reset)
            with transaction(self.cache):
                self.cache.executemany(_INSERT, values)
            stored = {value["uid"] for value in values}
            missing |= set(batch) - stored
            result.new += len(stored)
            done += len(batch)
            self._emit(HeadersFetched(self.account, name, done, len(new)))
        return missing

    def _minimal_rows(
        self, folder_id: int, name: str, uidvalidity: int, uids: list[int]
    ) -> list[dict[str, object]]:
        """Make minimal rows for messages whose header rows can't be read, with the minimal fetch.

        A UID that gets no row here either, because the server left it out or refused the
        fetch, or its minimal row can't be stored either, stays unknown: the caller tells
        whether it is still on the server.

        Args:
            folder_id: The folder's id in the cache.
            name: Its name.
            uidvalidity: The UIDVALIDITY the UIDs belong to.
            uids: The UIDs, ascending.

        Returns:
            The values of each minimal row, by column.

        Raises:
            ImapConnectionError: If the connection is gone.
        """
        try:
            rows = self.session.fetch_identities(uids)
        except ImapCommandError as error:
            logger.warning(
                "the server refused the minimal fetch in %s: %s",
                safe_line(name),
                safe_line(str(error)),
            )
            return []
        values = []
        for row in rows:
            try:
                values.append(_storable(self._identity_values(folder_id, uidvalidity, row)))
            except _UNSTORABLE as error:
                logger.warning(
                    "left out UID %d of %s: its minimal row can't be stored either, since %s",
                    row.uid,
                    safe_line(name),
                    _why(error),
                )
                continue
            logger.warning(
                "cached UID %d of %s by its identity alone: its header row can't be read or stored",
                row.uid,
                safe_line(name),
            )
        return values

    def _read_again(
        self, folder_id: int, name: str, uidvalidity: int, uids: list[int], now: int
    ) -> None:
        """Fetch the header rows of messages that hold minimal rows again: the daily retry.

        The folder's stamp is written first, in a transaction of its own, so a folder retries at
        most once in :data:`HEADER_RETRY_INTERVAL`, even when the retry ends the sync, as a
        dropped connection does. A header row that reads now, and can be stored, replaces its
        minimal row in place (:data:`_READ_AGAIN`), as long as it gives the message the same
        identity. It isn't new mail, so nothing counts it as new. A header row that still can't
        be read or stored, or that gives another identity, leaves its minimal row as it was, and
        so does a fetch the server refuses. Either way the message stays present. A row that
        something else changed during the sync, such as the TUI, is left as it is. A minimal
        row left that another version of the minimal fetch read is fetched again with this one
        (:meth:`_fill_minimal_rows`).

        Each batch reports :class:`HeadersFetchedAgain` once it is done, outside any
        transaction, so the progress callback can cancel the retry between batches.

        The log names each UID read, and each refusal or other identity, and says how many were
        read in one line for the folder, and in one more how many the minimal fetch filled, when
        it fetched any. A row that still can't be read or stored is named only at DEBUG, since
        it would otherwise add a line of its own to every day's log.

        Args:
            folder_id: The folder's id in the cache.
            name: Its name.
            uidvalidity: The UIDVALIDITY the UIDs belong to.
            uids: The UIDs of its present minimal rows, ascending.
            now: The time of this sync of the folder, in Unix seconds.

        Raises:
            ImapConnectionError: If the connection is gone.
        """
        with transaction(self.cache):
            self.cache.execute(
                "UPDATE folders SET last_header_retry = ? WHERE id = ?", (now, folder_id)
            )
        done = read = asked = filled = 0
        for batch in _batches(uids, self.batch_size):
            try:
                rows = self.session.fetch_headers(batch)
            except ImapCommandError as error:
                logger.warning(
                    "the server refused to fetch header rows again in %s: %s",
                    safe_line(name),
                    safe_line(str(error)),
                )
            else:
                read += self._replace_minimal_rows(folder_id, name, uidvalidity, batch, rows)
            fetched, got = self._fill_minimal_rows(folder_id, name, uidvalidity, batch)
            asked += fetched
            filled += got
            done += len(batch)
            self._emit(HeadersFetchedAgain(self.account, name, done, len(uids)))
        logger.info(
            "retried the minimal rows in %s: read %d of %d", safe_line(name), read, len(uids)
        )
        if asked:
            logger.info(
                "fetched the minimal rows an earlier version cached in %s again: filled %d of %d",
                safe_line(name),
                filled,
                asked,
            )

    def _fill_minimal_rows(
        self, folder_id: int, name: str, uidvalidity: int, batch: Sequence[int]
    ) -> tuple[int, int]:
        """Fetch a batch's minimal rows again with the minimal fetch, where another version read
        them, and fill what they lack (#242).

        Each minimal row keeps which version of the minimal fetch read it (:data:`MINIMAL_FETCH`,
        cache migration 0011), which tells one cached before it, as before the minimal fetch
        kept what threads a message, from one whose header names nothing: the columns of both
        are empty. A row of another version that the retry left a minimal row is fetched again,
        and what the minimal fetch reads now fills it in place (:data:`_FILL_MINIMAL`), as long as
        the message keeps its identity; it is then threaded again. A value that can't be stored
        is left out, as for any minimal row (:func:`_threading_values`). A row the server leaves
        out, whose identity row can't be stored, or that would get another identity, stays as
        it was for the next retry, and so does a batch the server refuses: none of that fails
        the folder.

        Args:
            folder_id: The folder's id in the cache.
            name: Its name.
            uidvalidity: The UIDVALIDITY the UIDs belong to.
            batch: The UIDs of the minimal rows the retry asked for, ascending.

        Returns:
            How many it fetched again, and how many of those it filled.

        Raises:
            ImapConnectionError: If the connection is gone.
        """
        wanted = set(batch)
        due = [
            uid
            for (uid,) in self.cache.execute(
                "SELECT uid FROM server_messages WHERE folder_id = ? AND uidvalidity = ? "
                "AND uid BETWEEN ? AND ? AND unreadable_headers = 1 AND present = 1 "
                "AND minimal_fetch IS NOT ? ORDER BY uid",
                (folder_id, uidvalidity, batch[0], batch[-1], MINIMAL_FETCH),
            )
            if uid in wanted
        ]
        if not due:
            return 0, 0
        try:
            rows = self.session.fetch_identities(due)
        except ImapCommandError as error:
            logger.warning(
                "the server refused the minimal fetch again in %s: %s",
                safe_line(name),
                safe_line(str(error)),
            )
            return len(due), 0
        values = []
        for row in rows:
            try:
                values.append(_storable(self._identity_values(folder_id, uidvalidity, row)))
            except _UNSTORABLE as error:
                logger.debug(
                    "UID %d of %s keeps its minimal row as it was: what the minimal fetch reads "
                    "now can't be stored, since %s",
                    row.uid,
                    safe_line(name),
                    _why(error),
                )
        filled = 0
        if values:
            with transaction(self.cache):
                for value in values:
                    if self.cache.execute(_FILL_MINIMAL, value).rowcount:
                        filled += 1
                    elif self.cache.execute(_ANOTHER_IDENTITY, value).fetchone():
                        logger.warning(
                            "UID %d of %s keeps its minimal row as it was: the minimal fetch "
                            "gives it another identity",
                            value["uid"],
                            safe_line(name),
                        )
        return len(due), filled

    def _replace_minimal_rows(
        self,
        folder_id: int,
        name: str,
        uidvalidity: int,
        batch: Sequence[int],
        rows: Sequence[HeaderRow],
    ) -> int:
        """Replace a batch's minimal rows with the header rows the retry fetched, where it can.

        Args:
            folder_id: The folder's id in the cache.
            name: Its name.
            uidvalidity: The UIDVALIDITY the UIDs belong to.
            batch: The UIDs of the minimal rows the batch asked for.
            rows: The header rows the server returned for them.

        Returns:
            How many minimal rows were replaced.
        """
        values = []
        for row in rows:
            try:
                values.append(_storable(self._row_values(folder_id, uidvalidity, row)))
            except _UNSTORABLE as error:
                logger.debug(
                    "UID %d of %s keeps its minimal row: its header row still can't be stored, "
                    "since %s",
                    row.uid,
                    safe_line(name),
                    _why(error),
                )
        # Each row was a present minimal row when the folder's sync began. One the statement
        # leaves as it was is read back in the same transaction, since the account's lock keeps
        # out other syncs, not other writers, such as the TUI once it changes mail.
        read: set[int] = set()
        other: set[int] = set()  # Still minimal, with a header row of another identity.
        if values:
            with transaction(self.cache):
                for value in values:
                    if self.cache.execute(_READ_AGAIN, value).rowcount:
                        read.add(value["uid"])
                    elif self.cache.execute(_ANOTHER_IDENTITY, value).fetchone():
                        other.add(value["uid"])
        returned = {row.uid for row in rows}
        storable = {value["uid"] for value in values}
        for uid in batch:
            if uid in read:
                logger.info(
                    "read the header row of UID %d of %s, which had only a minimal row",
                    uid,
                    safe_line(name),
                )
            elif uid in other:
                logger.warning(
                    "UID %d of %s keeps its minimal row: its header row gives it another identity",
                    uid,
                    safe_line(name),
                )
            elif uid in storable:
                logger.info(
                    "UID %d of %s wasn't read again: its row changed during the sync, so it stays "
                    "as it is",
                    uid,
                    safe_line(name),
                )
            elif uid not in returned:
                logger.debug(
                    "UID %d of %s keeps its minimal row: its header row still can't be read",
                    uid,
                    safe_line(name),
                )
        return len(read)

    def _row_values(self, folder_id: int, uidvalidity: int, row: HeaderRow) -> dict[str, object]:
        """Turn a header row into the values of its cache row.

        The identity and the Message-ID come from the message's first Message-ID field
        (:attr:`HeaderRow.message_id`), as for a minimal row and the vault copy, never from
        ``ENVELOPE``, which reports the field the server chooses when there are two.

        Args:
            folder_id: The folder's id in the cache.
            uidvalidity: The UIDVALIDITY its UID belongs to.
            row: The header row.

        Returns:
            The values, by column.

        Raises:
            _OutOfRange: If a number in it doesn't fit in an SQLite integer.
        """
        envelope = row.envelope
        sender = envelope.from_[0] if envelope.from_ else None
        return {
            **dict.fromkeys(_MINIMAL_ONLY),
            "account": self.account,
            "folder_id": folder_id,
            "uidvalidity": uidvalidity,
            "uid": _int64(row.uid),
            "identity": message_identity(
                gm_msgid=_int64(row.gm_msgid), message_id=row.message_id, size=row.size
            ),
            "message_id": normalize_message_id(row.message_id),
            "gm_msgid": row.gm_msgid,
            "gm_thrid": _int64(row.gm_thrid),
            "labels": None if row.gm_labels is None else _json(sorted(row.gm_labels)),
            "flags": _json(sorted(row.flags)),
            "internal_date": int(row.internal_date.timestamp()),
            "size": _int64(row.size),
            "subject": envelope.subject,
            "from_name": None if sender is None else sender.name,
            "from_address": None if sender is None else normalize_address(sender.email),
            **_addresses("to", envelope.to),
            **_addresses("cc", envelope.cc),
            "date": None if envelope.date is None else int(envelope.date.timestamp()),
            "has_attachment": int(row.body.has_attachment),
            "in_reply_to": envelope.in_reply_to,
            "refs": row.references,
            "list_unsubscribe": row.list_unsubscribe,
            "precedence": row.precedence,
            "auto_submitted": row.auto_submitted,
            "unreadable_headers": 0,
        }

    def _identity_values(
        self, folder_id: int, uidvalidity: int, row: IdentityRow
    ) -> dict[str, object]:
        """Turn an identity row into the values of a minimal row.

        The identity is computed as for a header row, from RFC822.SIZE and the Message-ID, so
        a minimal row matches the message's other rows and its vault copy. What threads it, its
        header's fields and on Gmail its X-GM-THRID, goes in columns of its own
        (:func:`_threading_values`), with the version of the minimal fetch that read them
        (:data:`MINIMAL_FETCH`).

        Args:
            folder_id: The folder's id in the cache.
            uidvalidity: The UIDVALIDITY its UID belongs to.
            row: The identity row.

        Returns:
            The values, by column: every column a header row fills that the minimal fetch
            doesn't is None.

        Raises:
            _OutOfRange: If a number it needs doesn't fit in an SQLite integer.
        """
        return {
            **dict.fromkeys(_HEADER_ONLY),
            "account": self.account,
            "folder_id": folder_id,
            "uidvalidity": uidvalidity,
            "uid": _int64(row.uid),
            "identity": message_identity(
                gm_msgid=_int64(row.gm_msgid), message_id=row.message_id, size=row.size
            ),
            "message_id": normalize_message_id(row.message_id),
            "gm_msgid": row.gm_msgid,
            "size": _int64(row.size),
            "unreadable_headers": 1,
            **_threading_values(row),
            "minimal_fetch": MINIMAL_FETCH,
        }

    def _apply_flags(
        self, folder_id: int, uidvalidity: int, name: str, rows: Sequence[FlagRow]
    ) -> int:
        """Write flag rows to the cache, in one transaction.

        Rows for messages the cache doesn't have, such as mail that arrived after the search,
        change nothing; the next sync fetches those whole.

        Args:
            folder_id: The folder's id in the cache.
            uidvalidity: The UIDVALIDITY the UIDs belong to.
            name: The folder's name, for ``flags_changed``.
            rows: The flag rows.

        Returns:
            How many messages' flags or labels changed.
        """
        values = [
            {
                "folder_id": folder_id,
                "uidvalidity": uidvalidity,
                "uid": row.uid,
                "flags": _json(sorted(row.flags)),
                "labels": None if row.gm_labels is None else _json(sorted(row.gm_labels)),
            }
            for row in rows
            if row.uid <= _INT64
        ]
        if not values:
            return 0
        # Only for a caller that asked: which messages' flags are about to change, so that the
        # vault's file names can follow them (#9). It costs one SELECT per batch, and nothing
        # for a caller that didn't ask.
        changing = self._changing(folder_id, uidvalidity, values) if self.flags_changed else []
        with transaction(self.cache):
            count = self.cache.executemany(_UPDATE_FLAGS, values).rowcount
        if self.flags_changed is not None:
            for uid, flags in changing:
                self.flags_changed(name, uidvalidity, uid, flags)
        return count

    def _changing(
        self, folder_id: int, uidvalidity: int, values: Sequence[Mapping[str, object]]
    ) -> list[tuple[int, frozenset[str]]]:
        """Find which of some messages' flags the write about to be made changes.

        Only the flags count, not Gmail's labels: a file name holds flags alone (D2).

        Args:
            folder_id: The folder's id in the cache.
            uidvalidity: The UIDVALIDITY the UIDs belong to.
            values: The rows about to be written.

        Returns:
            ``(uid, flags)`` for each message whose flags differ, ascending by UID.
        """
        wanted = {int(value["uid"]): str(value["flags"]) for value in values}  # type: ignore[arg-type]
        uids = sorted(wanted)
        # The rows are read by the UID range the batch covers, which walks the index on
        # (folder_id, uidvalidity, uid), rather than by a list of thousands of UIDs.
        held = {
            uid: flags
            for uid, flags in self.cache.execute(
                "SELECT uid, flags FROM server_messages WHERE folder_id = ? AND uidvalidity = ? "
                "AND uid BETWEEN ? AND ? AND present = 1 AND unreadable_headers = 0",
                (folder_id, uidvalidity, uids[0], uids[-1]),
            )
            if uid in wanted
        }
        return [
            (uid, frozenset(json.loads(wanted[uid])))
            for uid in sorted(held)
            if held[uid] != wanted[uid]
        ]

    def _snapshot(self, folder_id: int) -> _Snapshot:
        """Read what the cache holds for a folder.

        Args:
            folder_id: The folder's id.

        Returns:
            Its state as of its last complete sweep.
        """
        row = self.cache.execute(
            "SELECT uidvalidity, uidnext, messages, highest_modseq, last_flags_sweep, "
            "last_header_retry FROM folders WHERE id = ?",
            (folder_id,),
        ).fetchone()
        return _Snapshot(*row)

    def _unreadable(self, folder_id: int) -> int:
        """Count a folder's messages on the server whose header rows can't be read.

        Args:
            folder_id: The folder's id.

        Returns:
            How many minimal rows it has that are present.
        """
        return self.cache.execute(
            "SELECT count(*) FROM server_messages "
            "WHERE folder_id = ? AND unreadable_headers = 1 AND present = 1",
            (folder_id,),
        ).fetchone()[0]

    def _mark_dirty(self) -> None:
        """Note, in the caller's transaction, that a message stopped being present.

        A message that left one folder may be in another this run hasn't reached, so until a
        sweep completes the account doesn't read as completely swept, and can't make any message
        "only copy". It is this run's finding, which a sweep goes on to confirm, so the sweep
        that set it clears it: unlike a write's mark, it isn't counted in ``write_marks``
        (:func:`~mail_archive.core.writes._mark_written`, #265).
        """
        self.cache.execute("UPDATE accounts SET dirty = 1 WHERE id = ?", (self.account,))

    def _thread(self) -> None:
        """Thread the rows written so far into conversations, recomputing only the threads they
        touch (:func:`~mail_archive.core.conversations.update`).

        A failure here never fails the sync: the rows keep no thread, and the next sync threads
        them. It is logged by its kind alone, since what it says could quote a message.
        """
        try:
            conversations.update(self.cache, self.account)
        except Exception as error:
            logger.warning(
                "couldn't thread %s's new mail into conversations (%s); the next sync tries again",
                self.account,
                type(error).__name__,
            )

    def _mark_stale(self, folder_id: int) -> None:
        """Mark a folder stale: its rows may not match the server until a sync completes.

        Args:
            folder_id: The folder's id.
        """
        with transaction(self.cache):
            self.cache.execute("UPDATE folders SET stale = 1 WHERE id = ?", (folder_id,))

    def _emit(self, event: SyncEvent) -> None:
        """Report progress, if anyone is listening.

        Args:
            event: What happened.
        """
        if self.progress is not None:
            self.progress(event)

    def _stamp(self) -> int:
        """Tell the time as the cache stores it.

        Returns:
            Unix seconds.
        """
        return int(self.clock().timestamp())


def _addresses(field_name: str, addresses: Sequence[Address]) -> dict[str, str]:
    """Turn an address list into its two cache columns: names, and normalized addresses.

    Args:
        field_name: ``"to"`` or ``"cc"``.
        addresses: The addresses.

    Returns:
        The two columns' values, as JSON arrays in step with each other.
    """
    return {
        f"{field_name}_names": _json(address.name for address in addresses),
        f"{field_name}_addresses": _json(normalize_address(address.email) for address in addresses),
    }
