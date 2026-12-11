"""Exchange (#17): mail out of the vault as MBOX or ``.eml`` files, and into it from either.

**Export** writes the vault's copies of what is chosen, a folder, a saved view (#12) or a
selection, to a file or a directory outside the vault. Only vault copies go: a message the
vault doesn't hold, server only, is counted and left out (:attr:`Chosen.missing`), since export
moves mail out of the vault and never reads a server.

- **MBOX** (:func:`export_mbox`): one file, oldest message first, each after a ``From `` line
  that gives its INTERNALDATE in UTC (D18), with its CRLF line endings turned into LF, as MBOX
  readers such as Thunderbird and Apple Mail expect. Quoting is mboxrd: a line that starts with
  ``From ``, after any number of ``>``, gets one more ``>``, so reading undoes it exactly
  (:func:`quote_mboxrd`). The standard library's :mod:`mailbox` writes only mboxo, and never
  unquotes as it reads, so this module does both itself.
- **.eml copies** (:func:`export_eml`): one file per message, holding the vault file's bytes
  exactly, named ``YYYY-MM-DD subject.eml`` by its INTERNALDATE in the local time zone
  (:func:`eml_name`), in a name that is safe on any file system: no ``\\ / : * ? " < > |``, no
  control or format character, no leading or trailing dot or space, and short enough for any
  disk.

Neither replaces a file: the MBOX is written under a temporary name beside its own, then linked
to it, which fails if the name is taken; each ``.eml`` file takes the first of ``name.eml``,
``name (2).eml``, ... that is free.

**Import** brings mail in from an MBOX file, such as Google Takeout's, or a directory of ``.eml``
files, gmail-archiver's included (D4), as mail that exists only on this machine. Each source's
mail goes into a Maildir of its own, ``<vault>/Local/Imported/<source>/``, with ``L<hash>`` names
(D2), through :class:`~mail_archive.core.vault.LocalWriter`: written to ``tmp/``, flushed, linked
into ``cur/`` without replacing anything, then read back and checked. A source's directory is
its name encoded as a folder name's level is (D2), chosen once and recorded in ``vault.db``
(vault migration 0015); a name whose directory a case-insensitive disk would take for an
existing source's is that source.

An import is a job, journaled before work on any of its messages starts (D9, invariant 6), as an
archive is (:mod:`mail_archive.core.jobs`): :func:`start_import` records the job and one item for
each message, where it is in the source; :func:`run_import` works through the pending items in
batches, each batch's files written, flushed and checked before one transaction records them and
ends their items. Items move only forward. A run that is killed leaves its job active: running
the same import again resumes it, journaling what the first run hadn't reached, and never redoes
an item that ended. The same bytes are one file in a source (D2), so a message found twice, in
one run or in two, is recorded once: importing the same source again adds nothing.

- **MBOX.** A message starts at a ``From `` line that begins the file or follows an empty line,
  and ends at the next or at the end; the empty line before the next ``From `` line is the
  separator, not the message's. Both MBOX quotings are read (:class:`Quoting`): mboxrd, the
  default, takes one ``>`` off each line that starts with ``>From ``, after any number of ``>``;
  mboxo, only off a line that starts with ``>From ``. Nothing tells one from the other in a file,
  and they differ only for a line that had ``>From `` before it was quoted. The bytes are kept
  as the file has them, so a message exported here imports back the same after its line endings
  are normalized. An MBOX that changes size or modification time between runs is a new import:
  its active job is cancelled, as its positions may no longer hold.
- **Dates** (D18). Imported mail has no INTERNALDATE: it takes the date on its MBOX ``From``
  line (asctime, as RFC 4155 writes it, or with a numeric zone before or after the year, as
  Google Takeout writes it), else its Date header, else its source file's modification time.
- **Flags.** Imported files carry no Maildir flag letters.

Every string from mail or a source's file names is untrusted text (D20): the CLI and TUI print
it through ``safe_line()``. Logs hold counts and error kinds, never message contents (D16).

Nothing here imports Textual (D6); the CLI and the TUI run it, the TUI on a thread worker.

Typical usage example:

    with attach_vault(cache, vault):
        chosen = vault_copies(cache, listed_keys(cache, folder.source))
    export_mbox(vault, chosen, Path("~/Downloads/INBOX.mbox").expanduser())

    with vault_lock(lock_dir, vault), closing(vault.open_db()) as vault_db:
        plan = start_import(vault, vault_db, Path("Takeout/Mail/All mail.mbox"), Kind.MBOX)
        result = run_import(vault, vault_db, plan)
"""

import errno
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import stat
import threading
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from enum import StrEnum
from pathlib import Path
from typing import BinaryIO

from mail_archive.core.db import transaction
from mail_archive.core.imap import decode_text, iter_header_fields, parse_date, unfold
from mail_archive.core.listing import SERVER, VAULT, Listed, Scope, page
from mail_archive.core.opening import locate
from mail_archive.core.state import VAULT_SCHEMA
from mail_archive.core.vault import (
    IMPORTED,
    LOCAL,
    LocalWriter,
    Vault,
    VerificationError,
    WriteConflict,
    Written,
    _inserted,
    _place,
    _too_long,
    check_vault_present,
    encode_segment,
    fold_key,
    fsync_directory,
    full_fsync,
    local_file_name,
    message_id_of,
    read_file,
)

logger = logging.getLogger(__name__)

#: How many rows of a folder or a view one read of its list takes, as an export gathers them.
LIST_PAGE = 1_000

#: The most messages one batch of an import writes before the transaction that records them.
BATCH_SIZE = 200

#: The most bytes one batch reads, so a batch of large messages stays small in memory. A message
#: larger than this is a batch of its own.
BATCH_BYTES = 32 * 2**20

#: The most items one of an import's journal transactions records, as an archive's does (#241).
JOURNAL_BATCH = 5_000

#: How much of an MBOX each read takes while its messages are found.
SCAN_CHUNK = 8 * 2**20

#: The longest a ``.eml`` file's name may be, in UTF-8 bytes and in UTF-16 units of its
#: decomposed form: under the 255 every disk allows, with room for `` (99999)``.
MAX_EML_NAME = 200

#: What ends an ``.eml`` file's name.
EML = ".eml"

#: A From line's sender when the message gives none: the conventional stand-in.
NO_SENDER = "MAILER-DAEMON"

# The errors that mean the vault can't be written at all, rather than one file: a full disk or
# quota, a read-only one, or one failing. They stop an import, with its job left active.
_VAULT_WIDE = frozenset(
    {errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EIO, errno.ENXIO, errno.ENODEV}
)

# The empty line before a From line, which separates two messages of an MBOX: a match ends where
# the From line starts. A match can span 8 bytes, so a scan keeps the last 7 of each read.
_BOUNDARY = re.compile(rb"\n\r?\n(?=From )")
_KEEP = 7

# mboxrd quotes a line that starts with "From ", after any number of ">", with one more ">".
_TO_QUOTE = re.compile(rb"^(>*From )", re.MULTILINE)
_QUOTED_MBOXRD = re.compile(rb"^>(>*From )", re.MULTILINE)
_QUOTED_MBOXO = re.compile(rb"^>(From )", re.MULTILINE)

# The date on a From line: asctime, "Sat Jan  3 01:05:34 1996", which RFC 4155 says is UTC; or
# with a numeric zone before or after the year, as Google Takeout writes "+0000 2024".
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_FROM_DATE = re.compile(
    rb"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[ \t]+(?P<month>[A-Za-z]{3})[ \t]+(?P<day>[0-9]{1,2})"
    rb"[ \t]+(?P<hour>[0-9]{1,2}):(?P<minute>[0-9]{2})(?::(?P<second>[0-9]{2}))?"
    rb"(?:[ \t]+(?P<zone>[+-][0-9]{4}))?(?:[ \t]+[A-Za-z]{1,5})?[ \t]+(?P<year>[0-9]{4})"
    rb"(?:[ \t]+(?P<late_zone>[+-][0-9]{4}))?"
)

# A From line's sender: one word of printable ASCII.
_SENDER = re.compile(r"[!-~]+")

# What no file system's names may hold: Windows', FAT's and exFAT's reserved characters, and "/".
_RESERVED = re.compile(r'[\\/:*?"<>|]')


class ExchangeError(Exception):
    """An export or import can't be done as asked. The message says why, for the user; it can
    name a path, which may hold a source's untrusted file names (D20)."""


class Format(StrEnum):
    """What an export writes."""

    MBOX = "mbox"
    EML = "eml"


class Kind(StrEnum):
    """What an import reads: an MBOX file, or a directory of ``.eml`` files."""

    MBOX = "mbox"
    EML = "eml"


class Quoting(StrEnum):
    """How an MBOX quotes the lines of its messages that start with ``From ``.

    Attributes:
        MBOXRD: Any number of ``>`` before ``From `` gets one more, so reading takes one off
            each such line, and gives back what was written.
        MBOXO: Only ``From `` gets a ``>``, so reading takes the ``>`` off ``>From `` alone; a
            line that had ``>From `` before it was quoted loses its ``>``.
    """

    MBOXRD = "mboxrd"
    MBOXO = "mboxo"


class ItemState(StrEnum):
    """Where an import item is: it moves only forward, from pending to one of the others."""

    PENDING = "pending"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


# --- Export -----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Copy:
    """A vault file that an export writes out.

    Attributes:
        file: Its path under the vault's ``Maildir/``, ``<account>/<folder's path>/cur/<name>``,
            as :func:`~mail_archive.core.opening.locate` names it. Untrusted text (D20).
        internal_date: Its message's INTERNALDATE, in Unix seconds, or None when unknown.
    """

    file: str
    internal_date: int | None


@dataclass(frozen=True, slots=True)
class Chosen:
    """What an export takes: the vault copies of the messages chosen.

    Attributes:
        copies: Each vault file once, oldest first, those without a date last.
        missing: How many of the messages chosen the vault holds no copy of, so that they are
            left out: server only, or whose file ``rebuild-index`` found missing.
    """

    copies: tuple[Copy, ...]
    missing: int = 0


@dataclass(frozen=True, slots=True)
class ExportProgress:
    """Progress through an export, reported after each message.

    Attributes:
        done: How many of its messages have been written or have failed.
        total: How many it has.
    """

    done: int
    total: int


@dataclass(slots=True)
class ExportResult:
    """What an export did.

    Attributes:
        destination: The MBOX file, or the directory of ``.eml`` files.
        exported: How many messages it wrote.
        bytes: How many bytes they took in the vault.
        missing: How many messages chosen it left out, as the vault holds no copy of them.
        failed: Each vault file that couldn't be read, by its path under ``Maildir/``, and why.
            Untrusted text (D20).
        cancelled: Whether it was stopped before the end: an MBOX export then writes nothing,
            and an ``.eml`` export keeps the files it wrote.
    """

    destination: Path
    exported: int = 0
    bytes: int = 0
    missing: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    cancelled: bool = False


def listed_keys(cache: sqlite3.Connection, listed: Listed) -> list[tuple[int, int]]:
    """List every message a folder, folders listed as one, or a view's mail holds, as the list's
    All scope shows them: each message once.

    Args:
        cache: The header cache, with ``vault.db`` attached
            (:func:`~mail_archive.core.state.attach_vault`).
        listed: The folder's :class:`~mail_archive.core.listing.Source`, All Inboxes', or a
            saved view's :class:`~mail_archive.core.listing.Matching`.

    Returns:
        Each message, as ``(kind, id)``, newest first.
    """
    keys: list[tuple[int, int]] = []
    after = None
    while True:
        rows = page(cache, listed, Scope.ALL, after=after, limit=LIST_PAGE)
        keys += ((row.kind, row.id) for row in rows)
        if len(rows) < LIST_PAGE:
            return keys
        after = rows[-1].edge


def vault_copies(cache: sqlite3.Connection, keys: Iterable[tuple[int, int]]) -> Chosen:
    """Find the vault copies of the messages chosen: of a selection, a folder or a view.

    A server row's copy is the one the reader would open
    (:func:`~mail_archive.core.opening.locate`): matched by identity, provenance, the archive
    journal, or Message-ID and size.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        keys: The messages, each as ``(kind, id)``.

    Returns:
        Their copies, each file once, oldest first, and how many have none.
    """
    copies: dict[str, Copy] = {}
    missing = 0
    for kind, row_id in dict.fromkeys(keys):
        where = locate(cache, kind, row_id)
        if where is None or where.vault_file is None:
            missing += 1
        elif where.vault_file not in copies:
            copies[where.vault_file] = Copy(where.vault_file, _row_date(cache, kind, row_id))
    ordered = sorted(
        copies.values(),
        key=lambda copy: (copy.internal_date is None, copy.internal_date or 0, copy.file),
    )
    return Chosen(tuple(ordered), missing)


def _row_date(cache: sqlite3.Connection, kind: int, row_id: int) -> int | None:
    """Read a row's INTERNALDATE: a server row's, or a vault copy's as ``vault.db`` records it."""
    if kind == SERVER:
        statement = "SELECT internal_date FROM server_messages WHERE id = ?"
    elif kind == VAULT:
        statement = f"SELECT internal_date FROM {VAULT_SCHEMA}.messages WHERE id = ?"  # noqa: S608
    else:
        raise ValueError(f"a row is SERVER or VAULT, not {kind!r}")
    found = cache.execute(statement, (row_id,)).fetchone()
    return None if found is None else found[0]


def export_mbox(
    vault: Vault,
    chosen: Chosen,
    destination: Path,
    *,
    progress: Callable[[ExportProgress], object] | None = None,
    cancel: threading.Event | None = None,
) -> ExportResult:
    """Write the vault copies chosen to a new MBOX file, mboxrd-quoted, oldest first.

    It is written under a temporary name beside the destination, flushed, then linked to its
    name, so the destination is never replaced, and never left half written. A vault file that
    can't be read is left out and named; the rest are written.

    Args:
        vault: The vault.
        chosen: What to write, from :func:`vault_copies`.
        destination: The new file; its directory must exist.
        progress: Called after each message.
        cancel: Set to stop: nothing is written then.

    Returns:
        What it wrote.

    Raises:
        ExchangeError: If the destination exists already, or its directory doesn't.
        OSError: If the file can't be written.
    """
    _check_new(destination)
    if not destination.parent.is_dir():
        raise ExchangeError(f"{destination.parent} isn't a directory, so {destination} can't be")
    result = ExportResult(destination, missing=chosen.missing)
    temporary = destination.parent / f".{destination.name}.{secrets.token_hex(6)}.part"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as file:
            for done, copy in enumerate(chosen.copies, start=1):
                if cancel is not None and cancel.is_set():
                    result.cancelled = True
                    return result
                try:
                    data = read_file(vault.maildir / copy.file)
                except OSError as error:
                    result.failed.append((copy.file, _why(error)))
                else:
                    file.write(mbox_entry(data, copy.internal_date))
                    result.exported += 1
                    result.bytes += len(data)
                if progress is not None:
                    progress(ExportProgress(done, len(chosen.copies)))
            file.flush()
            full_fsync(file.fileno())
        if not _place(temporary, destination):
            raise ExchangeError(f"{destination} was made while the export ran; it is left as it is")
        fsync_directory(destination.parent)
    finally:
        temporary.unlink(missing_ok=True)
    return result


def mbox_entry(data: bytes, internal_date: int | None) -> bytes:
    """Write one message as an MBOX holds it: a From line, then the message, mboxrd-quoted, with
    LF line endings, then the empty line that ends it.

    Args:
        data: The message's bytes, as the vault holds them.
        internal_date: Its INTERNALDATE in Unix seconds, which the From line gives; None to
            give its Date header's, else the start of 1970.

    Returns:
        The entry.
    """
    fields = _fields(data, "date", "return-path")
    moment = _moment(internal_date) or parse_date(fields.get("date")) or _EPOCH
    message = quote_mboxrd(data.replace(b"\r\n", b"\n"))
    if not message.endswith(b"\n"):
        message += b"\n"
    from_line = f"From {_sender(fields.get('return-path'))} {_asctime(moment)}\n"
    return from_line.encode("ascii") + message + b"\n"


def quote_mboxrd(message: bytes) -> bytes:
    """Quote a message's lines for mboxrd: one more ``>`` before each that starts with ``From ``
    after any number of ``>``.

    Args:
        message: The message.

    Returns:
        It, quoted.
    """
    return _TO_QUOTE.sub(rb">\1", message)


def unquote(message: bytes, quoting: Quoting) -> bytes:
    """Undo an MBOX's quoting of a message's lines.

    Args:
        message: The message, as the MBOX holds it.
        quoting: How the MBOX quoted it.

    Returns:
        The message.
    """
    pattern = _QUOTED_MBOXRD if quoting is Quoting.MBOXRD else _QUOTED_MBOXO
    return pattern.sub(rb"\1", message)


def export_eml(
    vault: Vault,
    chosen: Chosen,
    directory: Path,
    *,
    tz: tzinfo | None = None,
    progress: Callable[[ExportProgress], object] | None = None,
    cancel: threading.Event | None = None,
) -> ExportResult:
    """Copy each vault file chosen, byte for byte, into a directory, as ``YYYY-MM-DD subject.eml``.

    The directory is made if it isn't there, below one that is. A name that is taken gets a
    number, `` (2)`` and so on, so no file is replaced. A vault file that can't be read is left
    out and named; the rest are written.

    Args:
        vault: The vault.
        chosen: What to write, from :func:`vault_copies`.
        directory: Where.
        tz: The time zone of the names' dates; None for the local one (D18).
        progress: Called after each message.
        cancel: Set to stop: the files written so far stay.

    Returns:
        What it wrote.

    Raises:
        ExchangeError: If the directory is something else, or neither it nor the one above
            it is there.
        OSError: If a file can't be written.
    """
    if directory.exists() and not directory.is_dir():
        raise ExchangeError(f"{directory} is there already, and isn't a directory")
    if not directory.exists():
        if not directory.parent.is_dir():
            raise ExchangeError(f"{directory.parent} isn't a directory, so {directory} can't be")
        directory.mkdir(mode=0o700, exist_ok=True)
    result = ExportResult(directory, missing=chosen.missing)
    for done, copy in enumerate(chosen.copies, start=1):
        if cancel is not None and cancel.is_set():
            result.cancelled = True
            break
        try:
            data = read_file(vault.maildir / copy.file)
        except OSError as error:
            result.failed.append((copy.file, _why(error)))
        else:
            fields = _fields(data, "date", "subject")
            moment = _moment(copy.internal_date) or parse_date(fields.get("date"))
            _write_new(directory, eml_name(moment, decode_text(fields.get("subject")), tz), data)
            result.exported += 1
            result.bytes += len(data)
        if progress is not None:
            progress(ExportProgress(done, len(chosen.copies)))
    fsync_directory(directory)
    return result


def eml_name(moment: datetime | None, subject: str | None, tz: tzinfo | None = None) -> str:
    """Name an exported message's file: ``YYYY-MM-DD subject.eml``, safe on any file system.

    The subject keeps what prints as it is (D20), less the characters some file system can't
    hold in a name (``\\ / : * ? " < > |``), each made a ``_``, and less the control and format
    characters; runs of white space become one space, and dots and spaces at either end go.
    It is cut, at a character, to fit :data:`MAX_EML_NAME`.

    Args:
        moment: The message's date: its INTERNALDATE, else its Date header; None for neither,
            which names it ``undated``.
        subject: Its subject, decoded; None or empty for ``(no subject)``.
        tz: The date's time zone; None for the local one.

    Returns:
        The name, with ``.eml``.
    """
    day = "undated" if moment is None else moment.astimezone(tz).strftime("%Y-%m-%d")
    return file_stem(f"{day} {file_stem(subject or '') or '(no subject)'}") + EML


def file_stem(text: str) -> str:
    """Make text safe to name a file by on any file system, as :func:`eml_name` does a subject.

    Args:
        text: The text, such as a subject, or a folder's or a view's name. Untrusted (D20).

    Returns:
        It, cleaned and cut to fit :data:`MAX_EML_NAME` with a number and a suffix added; empty
        when nothing of it is left.
    """
    kept = "".join(" " if c.isspace() else c for c in _RESERVED.sub("_", text))
    kept = "".join(c for c in kept if unicodedata.category(c) not in ("Cc", "Cf", "Cs"))
    stem = unicodedata.normalize("NFC", " ".join(kept.split())).strip(" .")
    while stem and not _fits(f"{stem} (99999){EML}"):
        stem = stem[:-1].rstrip(" .")
    return stem


def _fits(name: str) -> bool:
    """Say whether a file name fits :data:`MAX_EML_NAME` on every disk, HFS+'s count included."""
    decomposed = unicodedata.normalize("NFD", name)
    return (
        max(
            len(name.encode("utf-8")),
            len(decomposed.encode("utf-8")),
            len(decomposed.encode("utf-16-le")) // 2,
        )
        <= MAX_EML_NAME
    )


def _write_new(directory: Path, name: str, data: bytes) -> str:
    """Write a file into a directory under the first free one of ``name``, ``name (2)``, ...

    Returns:
        The name it took.
    """
    temporary = directory / f".{secrets.token_hex(8)}.part"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        stem = name.removesuffix(EML)
        number = 1
        while True:
            taken = name if number == 1 else f"{stem} ({number}){EML}"
            if _place(temporary, directory / taken):
                return taken
            number += 1
    finally:
        temporary.unlink(missing_ok=True)


def _check_new(destination: Path) -> None:
    """Refuse a destination that is there already, a link to nothing included."""
    if os.path.lexists(destination):
        raise ExchangeError(
            f"{destination} is there already; the export never replaces a file, so choose "
            "another name"
        )


def _fields(data: bytes, *names: str) -> dict[str, bytes]:
    """Read a message's first field of each name, raw, from its header alone."""
    found: dict[str, bytes] = {}
    for name, value in iter_header_fields(data):
        if name in names:
            found.setdefault(name, value)
    return found


def _moment(seconds: int | None) -> datetime | None:
    """Turn Unix seconds into a time in UTC, or None."""
    if seconds is None:
        return None
    try:
        return datetime.fromtimestamp(seconds, UTC)
    except OverflowError, OSError, ValueError:
        return None


def _asctime(moment: datetime) -> str:
    """Write a time as a From line gives it: asctime in UTC, with English names in any locale."""
    at = moment.astimezone(UTC)
    return f"{_DAYS[at.weekday()]} {_MONTHS[at.month - 1]} {at.day:2d} {at:%H:%M:%S} {at.year}"


def _sender(return_path: bytes | None) -> str:
    """Pick a From line's sender: the Return-Path's address, the envelope sender, if it is one
    word of printable ASCII; else :data:`NO_SENDER`."""
    text = (unfold(return_path) or "").strip().removeprefix("<").removesuffix(">").strip()
    if "@" in text and _SENDER.fullmatch(text):
        return text
    return NO_SENDER


def _why(error: OSError) -> str:
    """Say why a file couldn't be read or written, without its path."""
    return error.strerror or type(error).__name__


# --- Import -----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Source:
    """Where an import's mail goes: a Maildir of its own under ``Local/Imported/``.

    Attributes:
        id: Its row in ``vault.db``'s ``import_sources``.
        name: Its name. Untrusted text (D20).
        directory: Its directory's name under ``Local/Imported/``.
    """

    id: int
    name: str
    directory: str

    @property
    def path(self) -> str:
        """Its directory, relative to the vault, ``/`` between levels."""
        return f"{LOCAL}/{IMPORTED}/{self.directory}"


@dataclass(frozen=True, slots=True)
class ImportPlan:
    """What :func:`start_import` journaled.

    Attributes:
        id: The import job's row in ``vault.db``'s ``imports``.
        source: Where its mail goes.
        kind: What it reads.
        path: The MBOX file or the directory, absolute. Untrusted text, in part (D20).
        quoting: How the MBOX quotes its lines; None for a directory.
        resumed: Whether it is an active import carried on, rather than a new one.
        pending: How many of its messages are still to import.
        total: How many it has.
        cancelled: The imports of the same MBOX it cancelled, as the file changed since.
    """

    id: int
    source: Source
    kind: Kind
    path: Path
    quoting: Quoting | None
    resumed: bool
    pending: int
    total: int
    cancelled: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class ImportProgress:
    """Progress, reported as an import finds its messages and after each batch it imports.

    Attributes:
        id: The import's row.
        stage: ``"finding"`` while it journals the source's messages, counted in bytes of an
            MBOX or in files; ``"importing"`` while it imports them, counted in messages.
        done: How far it is.
        total: How far it goes; for a directory being listed, 0 until the end.
    """

    id: int
    stage: str
    done: int
    total: int


@dataclass(slots=True)
class ImportResult:
    """What an import run did.

    Attributes:
        id: The import's row.
        source: Where its mail went.
        total: How many items were pending when the run began.
        imported: Messages written to the vault, or recorded from a file a killed run had
            written.
        already: Messages whose bytes the source's Maildir held already, from this import or
            an earlier one.
        skipped: Messages left out as empty.
        failed: Messages that couldn't be imported.
        bytes: The size of the files written.
        problems: Each item that failed or was skipped: where it is in the source (a file's
            path below the directory, or an MBOX message's byte position), and why. Untrusted
            text (D20).
        temporary_removed: Files that killed runs had left in the Maildir's ``tmp/``, removed.
        temporary_kept: Such files left in place, since ``cur/`` holds a file of the same
            name, by their paths under the vault's directory.
        state: Where the import is now: ``active`` if the run stopped before the end, else
            ``done``.
        error: Why the run stopped early, or None.
    """

    id: int
    source: Source
    total: int = 0
    imported: int = 0
    already: int = 0
    skipped: int = 0
    failed: int = 0
    bytes: int = 0
    problems: list[tuple[str, str]] = field(default_factory=list)
    temporary_removed: int = 0
    temporary_kept: list[str] = field(default_factory=list)
    state: str = "active"
    error: str | None = None


def default_name(path: Path) -> str:
    """Name a source as its import does unless told otherwise: an MBOX file by its name less
    ``.mbox``, a directory by its own name.

    Args:
        path: The MBOX file or the directory.

    Returns:
        The name, or ``imported`` for a path with no name of its own, such as ``/``.
    """
    name = path.name
    if name.lower().endswith(".mbox") and len(name) > len(".mbox"):
        name = name[: -len(".mbox")]
    return name or "imported"


def start_import(
    vault: Vault,
    vault_db: sqlite3.Connection,
    path: Path,
    kind: Kind,
    *,
    name: str | None = None,
    quoting: Quoting = Quoting.MBOXRD,
    progress: Callable[[ImportProgress], object] | None = None,
    now: Callable[[], datetime] | None = None,
) -> ImportPlan:
    """Journal an import: its source, its job and an item for each message, before any is read.

    The same import, asked for again while its job is active, carries it on, journaling what
    the first run hadn't reached: an MBOX's messages from the end of the last one journaled, a
    directory's files that aren't journaled yet, new ones included. An active import of the same
    MBOX that has changed size or modification time since is cancelled, and a new one started.
    The caller holds :func:`~mail_archive.core.vault.vault_lock`.

    Args:
        vault: The vault.
        vault_db: Its ``vault.db``.
        path: The MBOX file or the directory.
        kind: Which it is.
        name: The source's name; None for :func:`default_name`'s.
        quoting: How the MBOX quotes its lines; ignored for a directory.
        progress: Called as the messages are found.
        now: The clock; None for the system's.

    Returns:
        The plan, for :func:`run_import`.

    Raises:
        ExchangeError: If the path isn't an MBOX file or a directory, as ``kind`` says, is
            inside the vault or holds it, if an MBOX doesn't start with a From line, or if the
            source's name can't name a directory.
        OSError: If the source can't be read.
    """
    clock = now or (lambda: datetime.now(UTC))
    absolute = _check_source(vault, path, kind)
    source = _source(vault_db, name if name is not None else default_name(path), clock())
    info = absolute.stat()
    params: dict[str, object] = {"kind": str(kind), "path": str(absolute)}
    if kind is Kind.MBOX:
        params |= {"quoting": str(quoting), "size": info.st_size, "modified": info.st_mtime_ns}
    import_id, resumed, cancelled = _job(vault_db, source, kind, absolute, params, clock())
    if kind is Kind.MBOX:
        _journal_mbox(vault_db, import_id, absolute, progress)
    else:
        _journal_files(vault_db, import_id, absolute, progress)
    pending, total = vault_db.execute(
        "SELECT count(*) FILTER (WHERE state = ?), count(*) FROM import_items WHERE import_id = ?",
        (ItemState.PENDING, import_id),
    ).fetchone()
    return ImportPlan(
        import_id,
        source,
        kind,
        absolute,
        quoting if kind is Kind.MBOX else None,
        resumed,
        pending,
        total,
        cancelled,
    )


def _check_source(vault: Vault, path: Path, kind: Kind) -> Path:
    """Check that an import's source is what it should be, and outside the vault.

    Returns:
        Its absolute path, with symbolic links followed.

    Raises:
        ExchangeError: If it isn't, or is inside the vault, or holds the vault.
        OSError: If it can't be looked at.
    """
    try:
        absolute = path.resolve(strict=True)
    except FileNotFoundError:
        raise ExchangeError(f"{path} isn't there") from None
    mode = absolute.stat().st_mode
    if kind is Kind.MBOX and not stat.S_ISREG(mode):
        raise ExchangeError(f"{path} isn't a file, so it can't be an MBOX")
    if kind is Kind.EML and not stat.S_ISDIR(mode):
        raise ExchangeError(f"{path} isn't a directory of .eml files")
    root = vault.root.resolve()
    if absolute.is_relative_to(root):
        raise ExchangeError(f"{path} is inside the vault, which holds its mail already")
    if root.is_relative_to(absolute):
        raise ExchangeError(f"{path} holds the vault, whose own files it would import")
    if kind is Kind.MBOX:
        with absolute.open("rb") as file:
            start = file.read(len(b"From "))
        if start and start != b"From ":
            raise ExchangeError(f"{path} doesn't start with a From line, so it isn't an MBOX file")
    return absolute


def _source(vault_db: sqlite3.Connection, name: str, now: datetime) -> Source:
    """Find a source by its directory, or record it.

    Raises:
        ExchangeError: If the name is empty, or too long to name a directory.
    """
    name = name.strip()
    if not name:
        raise ExchangeError("a source's name can't be empty")
    directory = encode_segment(name)
    if _too_long(directory):
        raise ExchangeError("the source's name is too long to name a directory; give a shorter one")
    key = fold_key(directory)
    with transaction(vault_db):
        found = vault_db.execute(
            "SELECT id, name, directory FROM import_sources WHERE directory_key = ?", (key,)
        ).fetchone()
        if found is not None:
            return Source(*found)
        row_id = _inserted(
            vault_db.execute(
                "INSERT INTO import_sources (name, directory, directory_key, created_at) "
                "VALUES (?, ?, ?, ?)",
                (name, directory, key, int(now.timestamp())),
            )
        )
    return Source(row_id, name, directory)


def _job(
    vault_db: sqlite3.Connection,
    source: Source,
    kind: Kind,
    path: Path,
    params: dict[str, object],
    now: datetime,
) -> tuple[int, bool, tuple[int, ...]]:
    """Find the active import that has the same parameters, or record a new one.

    Returns:
        The import's row, whether it was found, and the active imports of the same source and
        path it cancelled, as their parameters differ: the MBOX changed since.
    """
    text = json.dumps(params, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    seconds = int(now.timestamp())
    with transaction(vault_db):
        active = vault_db.execute(
            "SELECT id, params FROM imports WHERE path = ? AND kind = ? AND source_id = ? "
            "AND state = 'active' ORDER BY id",
            (str(path), str(kind), source.id),
        ).fetchall()
        for import_id, recorded in active:
            if recorded == text:
                return import_id, True, ()
        stale = tuple(import_id for import_id, _ in active)
        vault_db.executemany(
            "UPDATE imports SET state = 'cancelled', updated_at = ?, finished_at = ? WHERE id = ?",
            [(seconds, seconds, import_id) for import_id in stale],
        )
        row_id = _inserted(
            vault_db.execute(
                "INSERT INTO imports (source_id, kind, path, params, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (source.id, str(kind), str(path), text, seconds, seconds),
            )
        )
    return row_id, False, stale


def _journal_mbox(
    vault_db: sqlite3.Connection,
    import_id: int,
    path: Path,
    progress: Callable[[ImportProgress], object] | None,
) -> None:
    """Journal an MBOX's messages from the end of the last one journaled, a batch at a time."""
    start = vault_db.execute(
        "SELECT coalesce(max(position + length), 0) FROM import_items WHERE import_id = ?",
        (import_id,),
    ).fetchone()[0]
    with path.open("rb") as file:
        size = os.fstat(file.fileno()).st_size
        if start >= size:
            return
        batch: list[tuple[int, int]] = []
        for span in mbox_spans(file, start):
            batch.append(span)
            if len(batch) >= JOURNAL_BATCH:
                _journal(vault_db, import_id, batch, "position, length")
                if progress is not None:
                    progress(ImportProgress(import_id, "finding", sum(span), size))
                batch = []
        _journal(vault_db, import_id, batch, "position, length")
        if progress is not None:
            progress(ImportProgress(import_id, "finding", size, size))


def _journal_files(
    vault_db: sqlite3.Connection,
    import_id: int,
    directory: Path,
    progress: Callable[[ImportProgress], object] | None,
) -> None:
    """Journal a directory's ``.eml`` files that aren't journaled yet, a batch at a time."""
    known = {
        file
        for (file,) in vault_db.execute(
            "SELECT file FROM import_items WHERE import_id = ?", (import_id,)
        )
    }
    batch: list[tuple[str]] = []
    found = 0
    for file in eml_files(directory):
        found += 1
        if file in known:
            continue
        batch.append((file,))
        if len(batch) >= JOURNAL_BATCH:
            _journal(vault_db, import_id, batch, "file")
            if progress is not None:
                progress(ImportProgress(import_id, "finding", found, 0))
            batch = []
    _journal(vault_db, import_id, batch, "file")
    if progress is not None:
        progress(ImportProgress(import_id, "finding", found, found))


def _journal(
    vault_db: sqlite3.Connection, import_id: int, rows: Sequence[tuple[object, ...]], columns: str
) -> None:
    """Record a batch of items, pending, in one transaction."""
    if not rows:
        return
    marks = ", ".join("?" for _ in rows[0])
    with transaction(vault_db):
        vault_db.executemany(
            f"INSERT INTO import_items (import_id, {columns}) VALUES (?, {marks})",  # noqa: S608
            [(import_id, *row) for row in rows],
        )
        vault_db.execute(
            "UPDATE imports SET updated_at = ? WHERE id = ?",
            (int(datetime.now(UTC).timestamp()), import_id),
        )


def mbox_spans(file: BinaryIO, start: int = 0) -> Iterator[tuple[int, int]]:
    """Find an MBOX's messages: where each starts, at its From line, and how long it is.

    A message starts at a line that begins with ``From `` at the start or after an empty line,
    and runs to the next such line or the end of the file. It is read in
    :data:`SCAN_CHUNK`\\ s, so memory stays flat whatever the file's size.

    Args:
        file: The MBOX, open for reading bytes.
        start: Where its first message to find starts: 0, or the end of one found before.

    Yields:
        Each message's position and length, in bytes.

    Raises:
        ExchangeError: If there is no From line at ``start``: the file isn't an MBOX, or has
            changed since its messages were found.
    """
    file.seek(start)
    first = file.read(len(b"From "))
    file.seek(start)
    buffer = file.read(SCAN_CHUNK)
    if first != b"From ":
        raise ExchangeError(
            "the file doesn't start with a From line where a message should, so it isn't an "
            "MBOX, or has changed"
        )
    base = start  # Where in the file the buffer starts.
    begun = start  # Where the message being read starts.
    while True:
        last = -1
        for match in _BOUNDARY.finditer(buffer):
            position = base + match.end()
            if position > begun:
                yield begun, position - begun
                begun = position
            last = match.end()
        more = file.read(SCAN_CHUNK)
        if not more:
            yield begun, base + len(buffer) - begun
            return
        # Keep what a match reaching into the next read could start in, but not enough of the
        # last match for it to be found again: it needs both of its line ends.
        cut = max(len(buffer) - _KEEP, last - 1, 0)
        base += cut
        buffer = buffer[cut:] + more


def eml_files(directory: Path, prefix: str = "") -> Iterator[str]:
    """List the ``.eml`` files below a directory, at any depth, each level in name order.

    Hidden files and directories, whose names start with ``.``, are left out, as are symbolic
    links, which aren't followed: a link could lead out of the directory, or round in a loop. A
    directory that can't be listed is passed over.

    Args:
        directory: The directory.
        prefix: What to put before each path, for a directory below the one listed.

    Yields:
        Each file's path below it, ``/`` between levels.
    """
    try:
        with os.scandir(directory) as listing:
            entries = sorted(listing, key=lambda entry: entry.name)
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith("."):
            continue
        if entry.is_dir(follow_symlinks=False):
            yield from eml_files(Path(entry.path), f"{prefix}{entry.name}/")
        elif entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(EML):
            yield prefix + entry.name


def mbox_message(chunk: bytes, quoting: Quoting) -> tuple[bytes, bytes]:
    """Split one MBOX entry into its From line and its message, the quoting undone.

    Args:
        chunk: The entry, from its From line to the next one, or the end.
        quoting: How the MBOX quotes its lines.

    Returns:
        The From line, without its line end, and the message, less the empty line that
        separates it from the next.
    """
    line, _, message = chunk.partition(b"\n")
    if message.endswith(b"\n\r\n"):
        message = message[:-2]
    elif message.endswith(b"\n\n"):
        message = message[:-1]
    return line.removesuffix(b"\r"), unquote(message, quoting)


def from_line_date(line: bytes) -> datetime | None:
    """Read the date on an MBOX From line.

    Args:
        line: The line.

    Returns:
        The date, in UTC unless the line gives a numeric zone; None when it gives none that can
        be read.
    """
    match = _FROM_DATE.search(line, len(b"From "))
    if match is None:
        return None
    month = match["month"].decode("ascii").title()
    if month not in _MONTHS:
        return None
    zone = match["zone"] or match["late_zone"]
    offset = timedelta(0)
    if zone is not None:
        sign = -1 if zone[:1] == b"-" else 1
        offset = sign * timedelta(hours=int(zone[1:3]), minutes=int(zone[3:5]))
    try:
        return datetime(
            int(match["year"]),
            _MONTHS.index(month) + 1,
            int(match["day"]),
            int(match["hour"]),
            int(match["minute"]),
            int(match["second"] or 0),
            tzinfo=timezone(offset),
        )
    except ValueError:
        return None


def run_import(
    vault: Vault,
    vault_db: sqlite3.Connection,
    plan: ImportPlan,
    *,
    progress: Callable[[ImportProgress], object] | None = None,
    cancel: threading.Event | None = None,
    batch_size: int = BATCH_SIZE,
    batch_bytes: int = BATCH_BYTES,
    now: Callable[[], datetime] | None = None,
) -> ImportResult:
    """Import an import's pending messages, a batch at a time.

    Each batch's new files are written and flushed, then read back and checked, before one
    transaction records them and ends their items. A message whose bytes the source's Maildir
    holds already is recorded once, its item ended with that file. A message that can't be read
    or written costs only itself; a full, read-only or failing disk, a vault whose directory or
    marker is gone, or an MBOX that can no longer be read, stops the run, with the import left
    active, to carry on when run again. The caller holds
    :func:`~mail_archive.core.vault.vault_lock`.

    Args:
        vault: The vault.
        vault_db: Its ``vault.db``.
        plan: From :func:`start_import`.
        progress: Called after each batch.
        cancel: Set to stop between batches, leaving the import active.
        batch_size: The most messages a batch holds.
        batch_bytes: The most bytes a batch reads, but for a message larger alone.
        now: The clock; None for the system's.

    Returns:
        What it did.

    Raises:
        VaultGone: If the vault's directory or its marker is gone.
    """
    clock = now or (lambda: datetime.now(UTC))
    run = _ImportRun(vault, vault_db, plan, clock)
    result = run.result
    pending = vault_db.execute(
        "SELECT id, position, length, file FROM import_items WHERE import_id = ? AND state = ? "
        "ORDER BY id",
        (plan.id, ItemState.PENDING),
    ).fetchall()
    result.total = len(pending)
    try:
        with run.opened() as opened:
            done = 0
            for batch in _batches(pending, batch_size, batch_bytes):
                if cancel is not None and cancel.is_set():
                    result.error = "stopped"
                    break
                run.batch(opened, batch)
                done += len(batch)
                if progress is not None:
                    progress(ImportProgress(plan.id, "importing", done, len(pending)))
    except _Stop as stop:
        result.error = str(stop)
    if result.error is None:
        result.state = _finish(vault_db, plan.id, clock())
    logger.info(
        "import %d: %d imported, %d already there, %d skipped, %d failed",
        plan.id,
        result.imported,
        result.already,
        result.skipped,
        result.failed,
    )
    return result


class _Stop(Exception):
    """A run can't go on: the message says why, for the user."""


@dataclass(slots=True)
class _Read:
    """A message read from its source.

    Attributes:
        item: Its item's row.
        where: Where it is in the source, for the user. Untrusted text (D20).
        data: Its bytes; empty when they couldn't be had.
        sha256: Theirs.
        date: Its date (D18), in Unix seconds, or None.
        error: Why its bytes couldn't be had, or empty.
        state: How its item ends when they couldn't: failed or skipped.
    """

    item: int
    where: str
    data: bytes = b""
    sha256: str = ""
    date: int | None = None
    error: str = ""
    state: ItemState = ItemState.FAILED


@dataclass(slots=True)
class _Open:
    """What a run has open: the source's Maildir, and an MBOX with its modification time."""

    writer: LocalWriter
    mbox: BinaryIO | None = None
    mbox_date: int | None = None


#: How an item ends: its state, its message's row, why, and the item's row.
type _End = tuple[str, int | None, str | None, int]

#: An item, as a run reads it: its row, an MBOX message's position and length, or a file.
type _Item = tuple[int, int | None, int | None, str | None]


class _ImportRun:
    """One run of an import: what it did, and what the source's Maildir holds."""

    def __init__(
        self,
        vault: Vault,
        vault_db: sqlite3.Connection,
        plan: ImportPlan,
        clock: Callable[[], datetime],
    ) -> None:
        self.vault = vault
        self.db = vault_db
        self.plan = plan
        self.clock = clock
        self.result = ImportResult(plan.id, plan.source)
        # Each file the source's records name, by its bytes' sha256: its row and its name.
        self.recorded: dict[str, tuple[int, str]] = {
            sha256: (row_id, file_name)
            for row_id, sha256, file_name in vault_db.execute(
                "SELECT id, sha256, file_name FROM imported_messages WHERE source_id = ?",
                (plan.source.id,),
            )
        }

    @contextmanager
    def opened(self) -> Iterator[_Open]:
        """Open the source's Maildir for writing, and an MBOX for reading, for the run.

        Yields:
            What is open.

        Raises:
            VaultGone: If the vault's directory or its marker is gone.
            VaultError: If a level of the Maildir's directory is a symbolic link, or a file.
            _Stop: If the Maildir can't be made, or the MBOX opened.
        """
        try:
            writer = LocalWriter(self.vault, IMPORTED, self.plan.source.directory)
        except OSError as error:
            raise _Stop(f"its directory in the vault can't be made: {_why(error)}") from error
        self.result.temporary_removed = writer.removed
        self.result.temporary_kept = [
            path.relative_to(self.vault.root).as_posix() for path in writer.kept
        ]
        if self.plan.kind is not Kind.MBOX:
            yield _Open(writer)
            return
        try:
            mbox = self.plan.path.open("rb")
        except OSError as error:
            raise _Stop(f"the MBOX can't be read: {_why(error)}") from error
        with mbox:
            yield _Open(writer, mbox, int(os.fstat(mbox.fileno()).st_mtime))

    def batch(self, opened: _Open, items: Sequence[_Item]) -> None:
        """Import one batch: read, write, flush and check its messages, then record them."""
        writer = opened.writer
        ends: list[_End] = []
        new: dict[str, tuple[_Read, Written]] = {}
        links: list[tuple[int, str]] = []  # An item, and the sha256 whose row it ends with.
        for read in (self._read(opened, *item) for item in items):
            if read.error:
                ends.append((read.state, None, read.error, read.item))
                self._count(read.state, read.where, read.error)
                continue
            if read.sha256 in new:
                links.append((read.item, read.sha256))
                self.result.already += 1
                continue
            recorded = self.recorded.get(read.sha256)
            if recorded is not None and writer.existing(f"L{read.sha256[:16]}") is not None:
                ends.append((ItemState.DONE, recorded[0], None, read.item))
                self.result.already += 1
                continue
            try:
                written = writer.write(local_file_name(read.sha256, ()), read.data, read.sha256)
            except WriteConflict as error:
                self._fail(ends, read, str(error))
                continue
            except OSError as error:
                self._stop_if_vault_wide(error)
                self._fail(ends, read, _why(error))
                continue
            new[read.sha256] = (read, written)
        writer.sync()
        self._record(self._check(writer, new, ends), links, ends)

    def _read(
        self, opened: _Open, item: int, position: int | None, length: int | None, file: str | None
    ) -> _Read:
        """Read one item's message from its source, and work out its date (D18).

        Raises:
            _Stop: If the MBOX can't be read, or has changed since its messages were found.
        """
        line: bytes | None = None
        if file is not None:
            read = _Read(item, file)
            path = self.plan.path / file
            try:
                data = read_file(path)
                modified: int | None = int(path.stat(follow_symlinks=False).st_mtime)
            except OSError as error:
                read.error = _why(error)
                return read
        else:
            if opened.mbox is None or position is None or length is None:
                raise _Stop("an MBOX's message is journaled without its place")
            read = _Read(item, f"the message at byte {position:,}")
            try:
                opened.mbox.seek(position)
                chunk = opened.mbox.read(length)
            except OSError as error:
                raise _Stop(f"the MBOX can't be read: {_why(error)}") from None
            if len(chunk) != length or not chunk.startswith(b"From "):
                raise _Stop("the MBOX has changed since its messages were found")
            line, data = mbox_message(chunk, self.plan.quoting or Quoting.MBOXRD)
            modified = opened.mbox_date
        if not data.strip():
            read.error, read.state = "it's empty", ItemState.SKIPPED
            return read
        read.data = data
        read.sha256 = hashlib.sha256(data).hexdigest()
        moment = from_line_date(line) if line is not None else None
        moment = moment or parse_date(_fields(data, "date").get("date"))
        read.date = int(moment.timestamp()) if moment is not None else modified
        return read

    def _check(
        self, writer: LocalWriter, new: dict[str, tuple[_Read, Written]], ends: list[_End]
    ) -> dict[str, tuple[_Read, Written]]:
        """Read back each file this batch wrote, and keep those that hold the bytes they should."""
        checked: dict[str, tuple[_Read, Written]] = {}
        for sha256, (read, written) in new.items():
            if written.new:
                try:
                    writer.verify(written)
                except VerificationError as error:
                    self._fail(ends, read, str(error))
                    continue
                except OSError as error:
                    self._stop_if_vault_wide(error)
                    self._fail(ends, read, _why(error))
                    continue
            checked[sha256] = (read, written)
        return checked

    def _record(
        self,
        checked: dict[str, tuple[_Read, Written]],
        links: list[tuple[int, str]],
        ends: list[_End],
    ) -> None:
        """Record a batch's files and end its items, in one transaction."""
        seconds = int(self.clock().timestamp())
        rows: dict[str, int] = {}
        with transaction(self.db):
            for sha256, (read, written) in checked.items():
                recorded = self.recorded.get(sha256)
                if recorded is not None:  # Its file was gone, and is back: the row stands.
                    self.db.execute(
                        "UPDATE imported_messages SET file_name = ? WHERE id = ?",
                        (written.name, recorded[0]),
                    )
                    rows[sha256] = recorded[0]
                else:
                    rows[sha256] = _inserted(
                        self.db.execute(
                            "INSERT INTO imported_messages (source_id, file_name, sha256, size, "
                            "message_id, internal_date, imported_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (
                                self.plan.source.id,
                                written.name,
                                sha256,
                                written.size,
                                message_id_of(read.data),
                                read.date,
                                seconds,
                            ),
                        )
                    )
                ends.append((ItemState.DONE, rows[sha256], None, read.item))
            for item, sha256 in links:
                if sha256 in rows:
                    ends.append((ItemState.DONE, rows[sha256], None, item))
                else:  # Its first copy in the batch failed: so does this one.
                    ends.append((ItemState.FAILED, None, "its copy couldn't be written", item))
            self.db.executemany(
                "UPDATE import_items SET state = ?, message = ?, error = ? WHERE id = ?", ends
            )
            self.db.execute(
                "UPDATE imports SET updated_at = ? WHERE id = ?", (seconds, self.plan.id)
            )
        for sha256, (_, written) in checked.items():
            self.recorded[sha256] = (rows[sha256], written.name)
            self.result.imported += 1
            if written.new:
                self.result.bytes += written.size

    def _fail(self, ends: list[_End], read: _Read, why: str) -> None:
        """End an item as failed, and note it."""
        ends.append((ItemState.FAILED, None, why, read.item))
        self._count(ItemState.FAILED, read.where, why)

    def _count(self, state: str, where: str, why: str) -> None:
        """Count an item that failed or was skipped, and note it."""
        if state == ItemState.SKIPPED:
            self.result.skipped += 1
        else:
            self.result.failed += 1
        self.result.problems.append((where, why))

    def _stop_if_vault_wide(self, error: OSError) -> None:
        """Stop the run for an error that no other message would escape.

        Raises:
            VaultGone: If the vault's directory or its marker is gone.
            _Stop: If the disk is full, read-only or failing.
        """
        check_vault_present(self.vault.root, error)
        if error.errno in _VAULT_WIDE:
            raise _Stop(f"the vault can't be written: {_why(error)}") from error


def _batches(items: Sequence[_Item], size: int, limit: int) -> Iterator[list[_Item]]:
    """Group items into batches of at most ``size`` messages and about ``limit`` bytes: an
    MBOX's by their lengths; a directory's files, whose sizes aren't journaled, by count."""
    batch: list[_Item] = []
    held = 0
    for item in items:
        length = item[2] or 0
        if batch and (len(batch) >= size or held + length > limit):
            yield batch
            batch, held = [], 0
        batch.append(item)
        held += length
    if batch:
        yield batch


def _finish(vault_db: sqlite3.Connection, import_id: int, now: datetime) -> str:
    """End an import once no item is pending.

    Returns:
        Its state: ``done``, or ``active`` while an item is still pending.
    """
    seconds = int(now.timestamp())
    with transaction(vault_db):
        vault_db.execute(
            "UPDATE imports SET state = 'done', updated_at = ?, finished_at = ? "
            "WHERE id = ? AND state = 'active' AND NOT EXISTS "
            "(SELECT 1 FROM import_items WHERE import_id = ? AND state = 'pending')",
            (seconds, seconds, import_id, import_id),
        )
        (state,) = vault_db.execute(
            "SELECT state FROM imports WHERE id = ?", (import_id,)
        ).fetchone()
    return state
