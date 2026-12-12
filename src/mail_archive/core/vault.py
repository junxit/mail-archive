"""The vault: every archived message as a plain ``.eml`` file, and the records that vouch for it.

The user's copy is the product (docs/PLAN.md §1), so this module keeps three promises
(decisions D2 and D9):

- **A file holds exactly the bytes the server returned**, CRLF line endings and all. Nothing
  here rewrites a message.
- **A file is never overwritten.** Archiving a message that is already in the vault finds the
  file there, checks that it holds the same bytes, and leaves it alone.
- **A file is never renamed or deleted because a folder's UIDVALIDITY changed.** Nothing here
  deletes a vault file at all: removal is on request, through ``.bin/``
  (:mod:`mail_archive.core.bin`, #33).

**Layout** (docs/PLAN.md §5.3, D2 and D7)::

    <vault>/
    ├── .mail-archive-vault        the marker: the vault's format version and its id
    ├── vault.db                   custody records: core/migrations/vault/
    ├── Maildir/<account>/<folder>/cur/<uidvalidity>-<uid>:2,<FLAGS>.eml
    ├── Local/                     mail that exists only here: Imported/<source>/cur/L<hash>:2,.eml
    │                              for imports (#17, :class:`LocalWriter`); the outbox later (#18)
    └── .bin/                      the vault bin: what leaves the vault, until purged (#33)

``new/`` exists in every folder but stays empty, and ``tmp/`` holds a file only while it is
being written.

**Names.** :func:`message_file_name` and :func:`local_file_name` build D2's file names, and
:func:`parse_file_name` reads them back, with ``:`` or ``;`` before ``2,``. A folder's directory
comes from its name, split at the server's hierarchy delimiter, with each level encoded by
:func:`encode_segment`. :func:`vault_folder` picks the directory once, and records it in
``vault.db``. When two sibling folders would share a directory on a disk that ignores case or
Unicode normalization, as macOS's usually do, the second gets a fuller encoding instead, which
still decodes to its name.

**Writing.** :class:`FolderWriter` writes each message to ``tmp/``, flushes it to the disk itself
(``F_FULLFSYNC`` on macOS), then links it into ``cur/``, which fails rather than replace a file
(where there are no hard links, it renames it in once the name is checked to be free).
:meth:`FolderWriter.sync` flushes ``cur/`` itself, and :meth:`FolderWriter.verify` re-reads the
file and compares its sha256 with the fetched bytes'. So ``cur/`` never holds a partial file:
a crash leaves at most a file in ``tmp/``. The next writer of the folder removes it, since the
message it could hold is still on the server, unless ``cur/`` holds a file of the same name,
which it keeps, and names, as it may be that file's second link
(:func:`clean_temporary_files`).

**Checking.** :func:`doctor` re-hashes every file against ``vault.db``, and :func:`rebuild_index`
rebuilds ``vault.db``'s rows from the files.

**Accounts.** An account id names the account's directories, so it can't change (D7). The config
must list every account whose mail is here (:func:`archived_accounts`) unless it is retired
(:func:`retired_accounts`): taken out of the config, its mail kept, its id reserved for the same
user on the same server (:func:`retire_account`, :func:`resume_account`).

**One writer at a time.** The commands that change the vault hold :func:`vault_lock`, so that
two of them never work on it at once.

Folder names, and so the vault's paths, come from a server: they are untrusted text (D20).
"""

import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import stat
import string
import time
import tomllib
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, closing, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from mail_archive.core.db import BUSY_TIMEOUT, VAULT, connect, is_corrupt, transaction
from mail_archive.core.identity import message_identity, normalize_message_id
from mail_archive.core.imap import first_message_id
from mail_archive.core.locks import hold_lock

# --- Layout -----------------------------------------------------------------------------------

#: The marker file at the vault's root, which says the directory is a vault.
MARKER = ".mail-archive-vault"

#: The custody records, at the vault's root.
DB_FILE = "vault.db"

#: What to do with a ``vault.db`` that SQLite can't read at all, as the commands advise.
MOVE_ASIDE = (
    f"move it aside, such as by renaming it {DB_FILE}.broken, and keep it, since it may still "
    "hold records the files can't give back; then run mail-archive rebuild-index, which "
    f"rebuilds {DB_FILE} from the files"
)

#: The directory of mail archived from servers, one directory per account inside it.
MAILDIR = "Maildir"

#: Reserved at the vault's root, for mail that exists only on this machine (D2).
LOCAL = "Local"

#: The directory under ``Local/`` that holds imported mail, a Maildir for each source (D2, #17).
IMPORTED = "Imported"

#: Reserved at the vault's root, for the vault bin (D2).
BIN = ".bin"

#: The vault format this module writes: how files and directories are named.
FORMAT = 1

#: The separator before ``2,`` in the names this module writes (D2). Readers also accept ``;``.
SEPARATOR = ":"

#: The Maildir flag letters, in the order names list them (D2), with the IMAP flag each stands
#: for. ``P`` (passed) is the ``$Forwarded`` keyword, as other Maildir tools map it.
MAILDIR_FLAGS = (
    ("D", "\\Draft"),
    ("F", "\\Flagged"),
    ("P", "$Forwarded"),
    ("R", "\\Answered"),
    ("S", "\\Seen"),
    ("T", "\\Deleted"),
)

_MARKER_TEXT = """\
# This directory is a mail-archive vault. Every message in Maildir/ is a plain .eml file, and
# vault.db records where each one came from. Don't edit or delete this file.
format = {format}
id = "{id}"
"""
_VAULT_ID = re.compile(r"[0-9a-f]{32}")
_ACCOUNT_ID = re.compile(r"[a-z0-9][a-z0-9-]*")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_FILE_NAME = re.compile(
    r"(?:(?P<uidvalidity>[1-9][0-9]*)-(?P<uid>[1-9][0-9]*)|L(?P<hash>[0-9a-f]{16}))"
    r"[:;]2,(?P<letters>[A-Za-z]*)\.eml"
)
_INT64 = 2**63 - 1

# What a new vault's directory may hold besides nothing at all: what macOS and Linux put in a
# directory, or at the top of a drive, by themselves. Names starting "._" are the AppleDouble
# files that macOS writes beside a file on a drive without extended attributes, such as exFAT.
_HARMLESS = frozenset(
    {
        ".DS_Store",
        ".DocumentRevisions-V100",
        ".Spotlight-V100",
        ".TemporaryItems",
        ".Trashes",
        ".fseventsd",
        "lost+found",
    }
)

# The errors with which a file system says it has no hard links, such as exFAT and FAT32.
_NO_HARD_LINKS = frozenset(
    {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK, errno.ENOSYS}
)

# The errors with which a file system says it can't do F_FULLFSYNC. Any other error, such as
# EIO, is a flush that failed, never a reason to settle for a weaker one.
_NO_FULL_FSYNC = frozenset(
    {errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL, errno.ENOTTY, errno.ENOSYS}
)

# The longest name a directory can have: 255 bytes of UTF-8 on Linux, and 255 UTF-16 units of
# its decomposed form on HFS+, which stores names decomposed.
_NAME_MAX = 255

# How long a new vault's marker can be empty: between the moment the process making the vault
# takes its name and the moment it renames the whole marker over it. Readers wait that long
# before calling it empty.
_MARKER_TRIES = 20
_MARKER_WAIT = 0.05

# How old an empty marker, or a marker's temporary file, must be before it is taken for what a
# crash left, rather than a marker another process is still writing: far longer than a write.
_MARKER_STALE = 60.0

# What to do about a marker that can't be read, in a directory that holds a vault.
_MARKER_ADVICE = (
    "if this is your vault, its marker was damaged: restore it from a backup of the vault, or "
    'write it again, as a file of two lines, format = 1 and id = "...", with any 32 '
    "lowercase hexadecimal digits for the id, which names nothing but the vault's lock"
)

# What HFS+ ignores when it compares two names (Apple's Technical Note TN1150): the zero-width
# and directional format characters and the byte order mark. APFS, exFAT and FAT32 keep them.
_IGNORED_BY_HFS = dict.fromkeys(
    (*range(0x200C, 0x2010), *range(0x202A, 0x202F), *range(0x206A, 0x2070), 0xFEFF)
)

# Where a message's header ends: the first empty line, with CRLF or bare LF line endings.
_HEADER_END = re.compile(rb"\r?\n\r?\n")

# The random prefix FolderWriter gives each file it writes in tmp/, before the file's name.
_TEMPORARY_NAME = re.compile(r"[0-9a-f]{16}-(?P<name>.+)")

# How a vault or bin file is opened to be read: never through a symbolic link at its last level,
# and never waiting on a FIFO, whose plain open waits until something opens it for writing
# (#215). O_NONBLOCK changes nothing for a regular file.
_READ_REGULAR = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK

# How much of a file is read at a time to hash it against a length (sha256_file).
_READ_CHUNK = 2**18

logger = logging.getLogger(__name__)

# Waits, between looks at a marker that is still being written. Tests replace it.
_sleep = time.sleep


class VaultError(Exception):
    """The vault can't be used: it's missing, isn't a vault, is too new, or is out of order.

    The message can name a folder's directory, which comes from a server: untrusted text (D20).
    """


class VaultGone(VaultError):
    """The vault's directory is gone, as when its drive was disconnected: nothing more can be done.

    Unlike other vault errors, which cost one folder or one message, this one stops a run.
    """


class VaultBusy(Exception):
    """Another command, in this process or another, holds the vault's lock."""


class WriteConflict(VaultError):
    """A file already in the vault has the name a message needs, but holds different bytes.

    The file is left as it is: the vault never overwrites a file.
    """


class VerificationError(VaultError):
    """A file just written reads back with a different sha256 from the bytes that were fetched.

    The file stays where it is, since the vault never deletes a file; ``doctor`` reports it.
    """


class NotRegularFile(OSError):
    """Something other than a regular file is where a vault or bin file was to be read: a
    symbolic link, a FIFO, a directory, a socket or a device (:func:`open_regular`, #215).

    Its ``strerror`` says so, and its ``filename`` is the path. Its ``errno`` is ``EINVAL``,
    which nothing takes for a disk that can't be written at all, as an archive takes ``EIO``.
    """


@dataclass(frozen=True, slots=True)
class Vault:
    """An open vault: its directory, and its id from the marker.

    Attributes:
        root: The vault's directory.
        id: Its id, 32 lowercase hex digits, which names its lock file.
    """

    root: Path
    id: str

    @property
    def maildir(self) -> Path:
        """The directory of archived server mail, one directory per account inside it."""
        return self.root / MAILDIR

    @property
    def db_path(self) -> Path:
        """``vault.db``."""
        return self.root / DB_FILE

    def open_db(self) -> sqlite3.Connection:
        """Open ``vault.db``, creating and migrating it as needed.

        Returns:
            The connection, in rollback-journal mode, for the thread that opened it.

        Raises:
            VaultError: If an earlier build of mail-archive made it, with another schema.
        """
        connection = connect(self.db_path, VAULT)
        try:
            check_records(connection, self.db_path)
        except BaseException:
            connection.close()
            raise
        return connection

    def folder_directory(self, folder: VaultFolder) -> Path:
        """Find a folder's directory.

        Args:
            folder: The folder, from :func:`vault_folder`.

        Returns:
            ``Maildir/<account>/<folder's path>``.
        """
        return self.maildir / folder.account / folder.path


def open_vault(
    root: Path, *, create: bool = False, rebuilding: bool = False, check_mounts: bool = True
) -> Vault:
    """Open the vault at a directory, or make one there.

    A vault is made only in a directory that doesn't exist yet, or is empty, and only when the
    directory above it exists. So a vault on an external drive that isn't connected is never
    quietly made again on the internal disk. Nor is a vault under a mount point that
    ``/etc/fstab`` lists, while nothing is mounted there: on Linux, such a mount point usually
    stays behind as an empty directory while its drive isn't mounted (:func:`_unmounted`).
    Opening a vault that is already there depends on neither check.

    Args:
        root: The vault's directory, from the config file.
        create: Make the vault if there isn't one.
        rebuilding: Open it even though ``vault.db`` is missing while the vault holds mail, for
            :func:`rebuild_index`.
        check_mounts: Read ``/etc/fstab``, for the check above and to say why no vault can be
            found. Only the demo's own vault, a throwaway one in its temporary directory, goes
            without, as the demo's backends say (#89).

    Returns:
        The vault.

    Raises:
        VaultError: If there's no vault and ``create`` is false, naming the mount point when
            that is because the drive ``/etc/fstab`` mounts it on isn't mounted
            (:func:`_no_vault`), as when the directory, an automount point, can't be listed
            while its drive is unplugged; the directory isn't empty and isn't a vault; its
            marker isn't a regular file, as a FIFO isn't (:func:`_read_marker`), can't be read,
            or is from a newer version; the directory above it doesn't exist; the drive
            ``/etc/fstab`` mounts it on isn't mounted, or ``/etc/fstab`` is there but can't be
            read, when the vault would be made; or ``vault.db`` is missing while the vault
            holds mail.
        OSError: If the directory can't be listed for another reason.
    """
    marker = root / MARKER
    if create and check_mounts and not marker.exists():
        _refuse_unmounted(root)  # Before anything is made, and before the checks it explains.
    if not root.exists():
        if not create:
            raise VaultError(_no_vault(root, check_mounts=check_mounts))
        if not root.parent.is_dir():
            raise VaultError(
                f"can't make the vault at {root}, because {root.parent} doesn't exist; if the "
                "vault is on an external drive, connect it"
            )
        try:
            root.mkdir(mode=0o700)
        except FileExistsError:
            pass  # Another process made it just now.
        else:
            fsync_directory(root.parent)
    if not root.is_dir():
        raise VaultError(f"the vault's location, {root}, isn't a directory")
    # A look that opens nothing, and doesn't follow a symbolic link, so that one to nothing is
    # refused as the marker, as any symbolic link there is (#309).
    if marker.exists(follow_symlinks=False):
        try:
            vault_id = _read_marker(root)
        except _EmptyMarker:
            if not create or not _interrupted_start(root):
                raise
            if check_mounts:
                _refuse_unmounted(root)  # Making it again is making it.
            vault_id = _start_again(root)
    else:
        try:
            names = os.listdir(root)
        except OSError:
            # As at an automount point's top while its drive is unplugged: the directory can be
            # looked at, but listing it goes in, which tries to mount the drive, and fails. When
            # making a vault, _refuse_unmounted() has already found the drive mounted.
            why = None if create or not check_mounts else _not_mounted(root)
            if why is None:
                raise
            raise VaultError(why) from None
        if not all(_harmless(name) for name in names):
            raise VaultError(
                f"{root} isn't empty, and it isn't a mail-archive vault: it has no {MARKER} "
                "file. Choose an empty or new directory for the vault (the vault key in the "
                "config file)"
            )
        if not create:
            raise VaultError(_no_vault(root, check_mounts=check_mounts))
        vault_id = _write_marker(root)
    if create:
        _remove_stale_marker_files(root)
    vault = Vault(root, vault_id)
    if not rebuilding and not vault.db_path.exists() and _holds_mail(vault.maildir):
        raise VaultError(
            f"the vault at {root} holds mail, but its {DB_FILE} is missing; run "
            "mail-archive rebuild-index to rebuild it from the files"
        )
    return vault


def _refuse_unmounted(root: Path) -> None:
    """Refuse to make a vault on the disk under a drive's mount point while nothing is mounted.

    Args:
        root: The vault's directory, from the config file.

    Raises:
        VaultError: If ``/etc/fstab`` mounts the vault's drive at a mount point where nothing
            is mounted, naming it, or binds a directory there that isn't mounted there, or
            whose source can't be looked up, naming both, or if a bind the vault's path goes
            through doesn't show the drive mounted below its source, naming the bind too
            (:class:`_Unmounted`); or if ``/etc/fstab`` is there but can't be read.
    """
    try:
        unmounted = _unmounted(root)
    except VaultError as error:
        raise VaultError(f"can't make the vault at {root}: {error}, then try again") from None
    if unmounted is not None:
        raise VaultError(
            f"can't make the vault at {root}: {unmounted.reason}{unmounted.outcome}; "
            f"{unmounted.remedy}, then try again"
        )


def _no_vault(root: Path, *, check_mounts: bool = True) -> str:
    """Say there's no vault at a directory, for a command that doesn't make one.

    While nothing is mounted where ``/etc/fstab`` mounts the directory's drive, that is why,
    and archive would refuse to make the vault there too, so the mount point is named instead
    (:func:`_not_mounted`); so is an ``/etc/fstab`` that can't be read.

    Args:
        root: The vault's directory, from the config file, which holds no vault.
        check_mounts: Read ``/etc/fstab`` for that, as :func:`open_vault` takes it.

    Returns:
        The message, for a :class:`VaultError`.
    """
    why = _not_mounted(root) if check_mounts else None
    return why or f"there's no vault at {root} yet; mail-archive archive makes one"


def _not_mounted(root: Path) -> str | None:
    """Say that no vault can be found at a directory because its drive isn't mounted, if so.

    Args:
        root: The vault's directory, from the config file, where no vault can be found.

    Returns:
        The message, for a :class:`VaultError`: what ``/etc/fstab`` mounts where the directory
        is, while it isn't mounted there (:func:`_unmounted`), or that ``/etc/fstab`` can't be
        read. None when neither is so.
    """
    try:
        unmounted = _unmounted(root)
    except VaultError as error:
        return f"can't find the vault at {root}: {error}, then try again"
    if unmounted is None:
        return None
    return f"can't find the vault at {root}: {unmounted.reason}; {unmounted.remedy}, then try again"


def _harmless(name: str) -> bool:
    """Say whether a new vault's directory may hold a file or directory.

    Args:
        name: Its name.

    Returns:
        True for what macOS or Linux made there by themselves, and for a marker being written,
        or left half-written by an interrupted :func:`_write_marker`.
    """
    return (
        name in _HARMLESS
        or name.startswith("._")
        or (name.startswith(f"{MARKER}.") and name.endswith(".tmp"))
    )


def _read_marker(root: Path) -> str:
    """Read the vault's marker, only while it is a regular file.

    It is read as every vault and bin file is (:func:`open_regular`): through one descriptor,
    opened without following a symbolic link or waiting on a FIFO, which finds it a regular file
    before anything is read. So a FIFO, a socket, a directory or a symbolic link at its name is
    refused at once, rather than waited on, as a plain open would wait on a FIFO until something
    opened it for writing (#309).

    A marker that is empty may be one that another process has just made, to hold the name
    while it writes the marker's text, so it is read again, for up to a second, before it is
    called empty (:class:`_EmptyMarker`). Each read opens a descriptor of its own, since the
    whole marker is renamed over the empty one (:func:`_write_marker`).

    Args:
        root: The vault's directory.

    Returns:
        The vault's id.

    Raises:
        VaultError: If the marker isn't a regular file, can't be read, isn't a marker, or is
            from a newer version; for a broken one, saying what to do.
    """
    path = root / MARKER
    try:
        for attempt in range(1, _MARKER_TRIES + 1):
            with (
                open_regular(path) as (descriptor, _),
                open(descriptor, encoding="utf-8", closefd=False) as file,
            ):
                text = file.read()  # As Path.read_text() reads it, line endings and all.
            if text or attempt == _MARKER_TRIES:
                break
            _sleep(_MARKER_WAIT)
        if not text:
            raise _EmptyMarker(
                f"the vault's marker, {path}, is empty: another mail-archive command may be "
                f"making the vault, so try again; if it stays empty, {_marker_advice(root)}"
            )
        data = tomllib.loads(text)
    except NotRegularFile:
        raise VaultError(
            f"the vault's marker, {path}, isn't a regular file, so it can't be read; "
            f"{_marker_advice(root)}"
        ) from None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise VaultError(
            f"the vault's marker, {path}, can't be read: {error}; {_marker_advice(root)}"
        ) from None
    form, vault_id = data.get("format"), data.get("id")
    if (
        not isinstance(form, int)
        or isinstance(form, bool)
        or form < 1
        or not isinstance(vault_id, str)
        or not _VAULT_ID.fullmatch(vault_id)
    ):
        raise VaultError(f"{path} isn't a mail-archive vault marker; {_marker_advice(root)}")
    if form > FORMAT:
        raise VaultError(
            f"the vault at {root} is in format {form}, newer than this mail-archive knows "
            f"({FORMAT}), so a newer version made it"
        )
    return vault_id


def _marker_advice(root: Path) -> str:
    """Say what to do about a vault marker that can't be read.

    Args:
        root: The vault's directory.

    Returns:
        The advice: when the directory holds nothing else, the marker is what an interrupted
        start of a vault left, as an earlier build wrote markers in place, so it can go.
    """
    try:
        names = os.listdir(root)
    except OSError:
        return _MARKER_ADVICE
    if all(name == MARKER or _harmless(name) for name in names):
        return (
            f"{root} holds nothing else, as a vault interrupted while it was being made leaves "
            "it: delete the marker, and the next archive makes the vault again"
        )
    return _MARKER_ADVICE


class _EmptyMarker(VaultError):
    """The vault's marker is empty, and stayed so while a reader waited."""


def _write_marker(root: Path) -> str:
    """Write a new vault's marker, unless another process just has.

    The marker's name is made first, exclusively (``O_EXCL``), which elects one process as the
    vault's maker on every file system, exFAT and FAT32 included: a second process finds the
    name taken, and reads the first's marker once it is written, waiting while it is empty. The
    elected one writes the marker's text whole to a file of its own, flushes it to disk, and
    renames it over the empty marker. So the marker is never half-written; a crash between the
    two steps leaves it empty, which :func:`open_vault` writes again once it has stayed so.

    Args:
        root: The vault's directory.

    Returns:
        The vault's id.

    Raises:
        OSError: If the marker can't be written.
    """
    marker = root / MARKER
    try:
        descriptor = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _read_marker(root)  # Another process makes the vault: its marker is the one.
    os.close(descriptor)
    vault_id = secrets.token_hex(16)
    temp = root / f"{MARKER}.{secrets.token_hex(8)}.tmp"
    try:
        descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(_MARKER_TEXT.format(format=FORMAT, id=vault_id))
            file.flush()
            full_fsync(file.fileno())
        os.replace(temp, marker)
    except BaseException:
        temp.unlink(missing_ok=True)
        marker.unlink(missing_ok=True)  # The empty name it held, so the next one is elected.
        raise
    fsync_directory(root)
    return vault_id


def _interrupted_start(root: Path) -> bool:
    """Say whether an empty marker is what a crash left while a vault was being made.

    Args:
        root: The vault's directory, whose marker is empty.

    Returns:
        True when the marker has been empty for longer than any writer takes
        (:data:`_MARKER_STALE`), and the directory holds nothing else, so no vault was made.
    """
    try:
        if time.time() - (root / MARKER).stat().st_mtime < _MARKER_STALE:
            return False
        names = os.listdir(root)
    except OSError:
        return False
    return all(name == MARKER or _harmless(name) for name in names)


def _start_again(root: Path) -> str:
    """Make a vault again whose start a crash interrupted, leaving only its empty marker.

    The empty marker is renamed aside, which only one process can do, then the maker is elected
    again as :func:`_write_marker` elects it.

    Args:
        root: The vault's directory.

    Returns:
        The vault's id.

    Raises:
        OSError: If the marker can't be written.
    """
    aside = root / f"{MARKER}.{secrets.token_hex(8)}.tmp"
    try:
        os.rename(root / MARKER, aside)
    except FileNotFoundError:
        pass  # Another process moved it first.
    else:
        aside.unlink(missing_ok=True)
    return _write_marker(root)


def _remove_stale_marker_files(root: Path) -> None:
    """Remove what interrupted marker writes left in a vault's directory, once they are stale.

    Only files named as :func:`_write_marker` and :func:`_start_again` name theirs, and only
    those older than any writer takes, so that no other process's file in the making is
    removed.

    Args:
        root: The vault's directory.
    """
    prefix = f"{MARKER}."
    try:
        entries = list(os.scandir(root))
    except OSError:
        return
    now = time.time()
    for entry in entries:
        if not (entry.name.startswith(prefix) and entry.name.endswith(".tmp")):
            continue
        try:
            if entry.is_file(follow_symlinks=False) and (
                now - entry.stat(follow_symlinks=False).st_mtime >= _MARKER_STALE
            ):
                os.unlink(entry.path)
        except OSError:
            continue  # Another process removed it, or it can't be: it is harmless either way.


def _holds_mail(maildir: Path) -> bool:
    """Say whether ``Maildir/`` holds anything, so that a missing ``vault.db`` was lost.

    Args:
        maildir: The vault's ``Maildir/``.

    Returns:
        True if it exists and holds anything but hidden files.
    """
    try:
        return any(not name.startswith(".") for name in os.listdir(maildir))
    except FileNotFoundError:
        return False


def vault_lock(lock_dir: Path, vault: Vault) -> AbstractContextManager[None]:
    """Hold the vault's lock, or fail at once if another command holds it.

    Archiving, ``doctor`` and ``rebuild-index`` each hold it for as long as they run, so none
    of them sees the vault half-changed by another. It is a lock file in the app data dir,
    ``locks/vault-<id>.lock``, which is always on a local disk, even when the vault isn't.

    Args:
        lock_dir: The app data dir's lock directory.
        vault: The vault.

    Returns:
        A context manager that holds the lock for its block.

    Raises:
        VaultBusy: If another command holds the lock.
    """
    busy = VaultBusy(
        f"another mail-archive command is using the vault at {vault.root}; try again once it "
        "finishes"
    )
    return hold_lock(lock_dir / f"vault-{vault.id}.lock", busy)


def _now() -> datetime:
    """Tell the time.

    Returns:
        The current time, in UTC.
    """
    return datetime.now(UTC)


def _query(root: Path, sql: str, *args: object) -> list[tuple]:
    """Read from ``vault.db`` without making it or changing what it records.

    Args:
        root: The vault's directory.
        sql: The query.
        *args: Its parameters.

    Returns:
        The rows, or none when there's no ``vault.db``, or it was made but never migrated.

    Raises:
        sqlite3.Error: If ``vault.db`` can't be read.
    """
    path = root / DB_FILE
    if not path.is_file():
        return []
    # Read-write but never created (mode=rw), so that a transaction a crash left unfinished can
    # be rolled back before the read; a read-only connection would fail on it instead. That
    # rollback writes vault.db, so it is flushed to the disk itself, as every writer's is.
    uri = f"{path.resolve().as_uri()}?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT)) as connection:
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute("PRAGMA fullfsync = ON")  # Does nothing off macOS.
        if connection.execute("PRAGMA user_version").fetchone()[0] == 0:
            return []
        return connection.execute(sql, args).fetchall()


def archived_accounts(
    root: Path, *, strict: bool = False, check_mounts: bool = True
) -> frozenset[str]:
    """List the accounts whose mail the vault holds, reading ``vault.db`` without changing it.

    An account's mail is there when ``vault.db`` records a file, a job or an outbox message of
    it (a job is journaled before its first file is written, D9 invariant 6; the outbox, #18,
    keeps the mail its identities sent or were to send), or when its directory under
    ``Maildir/`` or ``Local/`` holds anything, as files a crash left before their rows do. The
    config file must keep listing such an account, unless it is retired, since an account id
    names the account's directories in the vault and so can't change (D7).

    Args:
        root: The vault's directory, from the config file.
        strict: Refuse to answer when the vault's records can't be read: when the vault is on
            a drive that isn't connected or mounted, which :func:`_unreachable` tells, or when
            a vault (with its marker) holds mail but ``vault.db`` is missing or has no records.
        check_mounts: With ``strict``, read ``/etc/fstab`` to tell a drive that isn't mounted,
            as :func:`_unreachable` takes it.

    Returns:
        The account ids, or none when there's no vault, as when it doesn't exist yet or,
        unless ``strict``, is on a drive that isn't connected.

    Raises:
        VaultError: If ``strict``, and the vault's records can't be read, or, with
            ``check_mounts``, ``/etc/fstab`` is there but can't be read.
        sqlite3.Error: If ``vault.db`` can't be read.
    """
    if strict:
        _check_records_readable(root, check_mounts=check_mounts)
    rows = _query(root, "SELECT account FROM messages UNION SELECT account FROM jobs")
    held = {account for (account,) in rows}
    # Nothing migrates vault.db here, so it may be one made before vault migration 0016.
    if _query(root, "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'outbox'"):
        held |= {account for (account,) in _query(root, "SELECT DISTINCT account FROM outbox")}
    if (root / MARKER).is_file():  # Only a vault's directories are an account's.
        held |= _account_directories(root / MAILDIR)
        held |= _account_directories(root / LOCAL)  # Local/Imported/ is no account's id.
    return frozenset(held)


def vault_accounts(root: Path) -> tuple[frozenset[str], dict[str, RetiredAccount]]:
    """List the accounts whose mail the vault holds, and the retired ones, for the config's check.

    The vault's directory is gone into first, once (:func:`_enter`), and nothing else is looked
    up when that fails, since nothing below it could be found either. So while the vault is on
    an automount point's drive that isn't plugged in, loading the config waits once for
    systemd's device timeout, rather than once for each file it looks for (#75). Otherwise the
    answer is the same.

    Args:
        root: The vault's directory, from the config file.

    Returns:
        What :func:`archived_accounts` and :func:`retired_accounts` return; none of either when
        the directory can't be gone into, as when it isn't there.

    Raises:
        sqlite3.Error: If ``vault.db`` can't be read.
    """
    try:
        _enter(root)
    except OSError:
        return frozenset(), {}
    return archived_accounts(root), retired_accounts(root)


def _account_directories(maildir: Path) -> set[str]:
    """List the account directories under ``Maildir/``, or ``Local/``, that hold anything.

    Args:
        maildir: The vault's ``Maildir/`` or ``Local/``.

    Returns:
        Their names, each an account id; none when the directory isn't there. A name that
        can't be an account id, as ``Local/Imported/``, isn't one.
    """
    try:
        entries = list(os.scandir(maildir))
    except FileNotFoundError, NotADirectoryError:
        return set()
    held = set()
    for entry in entries:
        if entry.name.startswith(".") or not _ACCOUNT_ID.fullmatch(entry.name):
            continue
        try:
            if entry.is_dir() and any(not name.startswith(".") for name in os.listdir(entry.path)):
                held.add(entry.name)
        except OSError:
            held.add(entry.name)  # It is there, though it can't be read: count it, to be safe.
    return held


#: The directories that drives are mounted in: a vault directly in one is at a drive's top, so
#: when it is missing, its drive isn't connected (macOS's /Volumes, and Linux's /mnt and /media).
_DRIVE_ROOTS: tuple[Path, ...] = (Path("/Volumes"), Path("/mnt"), Path("/media"))

#: The directories that hold one directory of mounted drives per user, as Linux's udisks does.
_USER_DRIVE_ROOTS: tuple[Path, ...] = (Path("/media"), Path("/run/media"))

#: fstab(5), which lists the file systems to mount and where. A drive's mount point there
#: usually stays behind as an empty directory while the drive isn't mounted. Tests replace it.
_FSTAB = Path("/etc/fstab")

#: Says whether a directory has a file system mounted on it, without reading a mount table.
#: Tests replace it.
_ismount: Callable[[Path], bool] = os.path.ismount

#: Says whether two paths are one directory, by device and inode, as a bind mount's source and
#: its mount point are while it is mounted. Tests replace it, since no test can mount.
_samefile: Callable[[str, Path], bool] = os.path.samefile

#: How many bind mounts deep a bind's source is followed, through other binds, before what is
#: left counts as nothing mounted: farther than any real chain of binds goes.
_BIND_DEPTH = 8


def _enter(directory: Path) -> None:
    """Look a directory up as a path that goes into it does, so that an automount point mounts.

    ``x-systemd.automount`` in fstab has systemd put autofs on the mount point, which counts as
    mounted (:data:`_ismount`) whether the drive is plugged in or not, and mounts the drive once
    something goes in. A plain ``stat()`` of the mount point doesn't go in, as stat(2) says,
    but one with a trailing slash does, and needs no permission on the directory itself. While
    the drive isn't plugged in, it waits for systemd's device timeout, 90 seconds by default,
    then fails. Tests replace it.

    Args:
        directory: The directory.

    Raises:
        OSError: If it can't be looked up, as when an automount point's drive won't mount.
    """
    os.stat(f"{directory}/")


# The octal escapes of fstab: a backslash and three octal digits stand for one byte, as \040
# does for a space and \011 for a tab in a mount point.
_ESCAPE = re.compile(rb"\\([0-7]{3})")

# What separates an fstab line's fields for libmount, which mount(8) uses: spaces and tabs.
_FIELDS = re.compile(rb"[ \t]+")

# The mount options that make an fstab entry a bind mount, as mount(8) names them.
_BIND = frozenset({b"bind", b"rbind"})


@dataclass(frozen=True, slots=True)
class _MountPoint:
    """A mount point that fstab lists.

    Attributes:
        path: Where it is, as fstab spells it once decoded.
        source: For a bind mount, whose entry's options say ``bind`` or ``rbind``, the
            directory mounted there: the entry's first field, decoded. None for any other entry.
        recursive: Whether its options say ``rbind``, which mounts what is mounted below the
            source along with it, where a plain ``bind`` mounts the source's directory alone.
    """

    path: str
    source: str | None
    recursive: bool = False


@dataclass(frozen=True, slots=True)
class _Unmounted:
    """What fstab mounts where the vault's directory is, while it isn't mounted there.

    Attributes:
        mount_point: Where, as fstab spells it once decoded.
        source: For a bind mount's entry, the directory it mounts there, as fstab spells it;
            None for a drive's.
        error: The number of the error that looking the bind's source up gave, such as EACCES
            or EIO, when that is why it can't be told whether the bind is mounted; None
            otherwise.
        unshown_by: The entry of a mounted bind that the vault's path goes through, below
            whose source this is mounted, when the bind doesn't show it, as a plain bind mounted
            after it doesn't (:func:`_unshown`); None otherwise.
    """

    mount_point: str
    source: str | None = None
    error: int | None = None
    unshown_by: _MountPoint | None = None

    @property
    def reason(self) -> str:
        """Say what isn't mounted, for a message."""
        what = (
            f"{_FSTAB} mounts its drive at {self.mount_point}"
            if self.source is None
            else f"{_FSTAB} binds {self.source} at {self.mount_point}"
        )
        if self.unshown_by is not None:
            shown = "drive" if self.source is None else "bind"
            return f"{what}, but the bind at {self.unshown_by.path} doesn't show that {shown}"
        if self.source is None:
            return f"{what}, and nothing is mounted there"
        if self.error is not None:
            return (
                f"{what}, but {self.source} can't be looked up ({os.strerror(self.error)}), so it "
                "can't be told whether that bind is mounted"
            )
        return f"{what}, and that bind isn't mounted there"

    @property
    def outcome(self) -> str:
        """Say what making a vault would do instead, after a comma, if that can be told."""
        if self.unshown_by is not None:
            return ", so the vault would be made on the disk below it instead"
        if self.source is None:
            return ", so the vault would be made on the disk that holds that directory instead"
        if self.error is not None:
            return ""
        return f", so the vault wouldn't be made in {self.source}"

    @property
    def remedy(self) -> str:
        """Say what to do about it."""
        if self.unshown_by is not None:
            # A plain bind mounted again still leaves out what is mounted below its source; an
            # rbind mounted again takes it along.
            if self.unshown_by.recursive:
                return f"mount the bind at {self.unshown_by.path} again"
            return f"make the bind at {self.unshown_by.path} rbind in {_FSTAB} and mount it again"
        if self.source is None:
            return "mount the drive"
        if self.error is None:
            return "mount it"
        if self.error in {errno.EACCES, errno.EPERM}:
            return "give this user access to it"
        return "fix that"


def _unescape(field: bytes) -> bytes:
    """Decode the octal escapes in a field of fstab, as libmount does.

    Each stands for its value modulo 256, the byte libmount stores, and the field ends at a NUL
    byte, as libmount's C string does: one written ``\\000``, or ``\\400``, which is 256.

    Args:
        field: The field, such as a path, as the file spells it.

    Returns:
        Its bytes.
    """
    decoded = _ESCAPE.sub(lambda match: bytes([int(match[1], 8) & 0xFF]), field)
    return decoded.partition(b"\0")[0]


def _fstab_mount_points(path: Path) -> list[_MountPoint]:
    """List the mount points an fstab file gives, as libmount, which mount(8) uses, reads them.

    A line ends at a line feed, less a carriage return just before it, and its fields are split
    at spaces and tabs alone. Comments and blank lines are skipped, and so are entries with no
    real mount point: swap's, and any whose mount point isn't an absolute path, such as
    ``none``. Octal escapes, such as ``\\040`` for a space, are decoded (:func:`_unescape`), in
    the source and the mount options too, which are then split at commas.

    Args:
        path: The file: ``/etc/fstab``, or a test's.

    Returns:
        The mount points, in the file's order, each spelled as the file spells it once decoded,
        with its source if its entry is a bind mount, and whether that is an ``rbind``; none
        when there's no such file.

    Raises:
        VaultError: If the file is there but can't be read, saying so and what to do. It may
            list the vault's drive, so the caller can't go on as if it said nothing.
    """
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return []
    except OSError as error:
        raise VaultError(
            f"{path}, which says where drives are mounted, can't be read "
            f"({error.strerror or error}), so it can't be told whether the vault's drive is "
            "mounted; make it readable"
        ) from None
    mount_points = []
    for line in data.split(b"\n"):
        fields = _FIELDS.split(line.removesuffix(b"\r").strip(b" \t"))
        if len(fields) < 2 or fields[0].startswith(b"#"):
            continue  # A blank line, a comment, or no mount point at all.
        if len(fields) > 2 and fields[2] == b"swap":
            continue
        mount_point = os.fsdecode(_unescape(fields[1]))
        if mount_point.startswith("/"):
            options = _unescape(fields[3]).split(b",") if len(fields) > 3 else []
            bind = not _BIND.isdisjoint(options)
            source = os.fsdecode(_unescape(fields[0])) if bind else None
            mount_points.append(_MountPoint(mount_point, source, b"rbind" in options))
    return mount_points


def _unmounted(directory: Path) -> _Unmounted | None:
    """Find what /etc/fstab mounts where a directory is, when it isn't mounted there.

    The deepest mount point ``/etc/fstab`` lists that holds the directory, or is the directory,
    decides, as the directory is on whatever is mounted there; ``/`` is always mounted. Both are
    compared with their symbolic links followed, so a vault reached through a link, or a mount
    point listed through one, is found. Whether something is mounted there is asked of the
    mount point itself, as its entry says what that is: a drive (:func:`_mounted`), or a bind
    mount (:func:`_bound`). A mounted bind shows its source there, so the directory's path
    below the source is then checked the same way, since it may be on a directory left on the
    disk below a drive's mount point with nothing mounted: the source's own, as when a bind is
    mounted by hand while the drive isn't, or one mounted further down the directory's path.
    One further down must also be shown by the bind, at the same path below its mount point,
    which a plain bind mounted after it doesn't do (:func:`_unshown`). That path is checked
    first for a bind that isn't mounted, too, so that a drive that isn't mounted below it is
    what is named, as the one to mount (:func:`_unmounted_among`).

    Args:
        directory: The vault's directory, from the config file, whether or not it exists.

    Returns:
        What isn't mounted: a drive at its mount point, the one that holds the directory, or,
        through a bind, the one that holds its path below the source; a bind that isn't
        mounted, at its mount point, or one whose source can't be looked up, with the error; or
        a mount point below a bind's source that the bind doesn't show, with the bind. Else
        None, as when no mount point but ``/`` holds the directory, or there's no
        ``/etc/fstab``.

    Raises:
        VaultError: If ``/etc/fstab`` is there but can't be read, saying so and what to do; the
            caller says what that stops.
    """
    listed = _fstab_mount_points(_FSTAB)
    if not listed:
        return None  # As on a usual macOS install: the directory isn't even looked at.
    return _unmounted_among(listed, directory, 0)


def _unmounted_among(
    listed: list[_MountPoint],
    directory: Path,
    depth: int,
    via: tuple[Path, Path, _MountPoint] | None = None,
) -> _Unmounted | None:
    """Find what isn't mounted where a directory is, among some of fstab's entries.

    As :func:`_unmounted` says. Through a mounted bind, the directory is the same path below the
    bind's source, so that path is looked for among the other entries, and the deepest that
    holds it decides: the source's own drive, or one mounted further down, along the
    directory's path (round 5 of #75). One further down must also be what the bind shows, at
    the same path below its mount point (:func:`_unshown`, round 6 of #75). For a bind that
    isn't mounted, that path is looked for too, and a drive that isn't mounted there is named
    rather than the bind, since mounting the drive comes first; with nothing wrong there, the
    bind is named. A bind whose source can't be looked up counts as nothing mounted too, since
    it can't be told, and is named with the error (round 5 of #75; round 6 for errors other
    than EACCES and EPERM). When this user may not look the source up, that is at once, since a
    look at what holds the source could fail the same way, and read as a drive not mounted.
    After any other error, that path is looked for first, as for a bind that isn't mounted,
    since an automount point at the source or above it gives such an error while its drive
    won't mount, and that drive is the one to mount. The bind itself is set aside, as is
    each bind followed before it: a bind of a directory onto itself is then decided by what
    holds that directory, and a loop of binds ends. A chain of binds deeper than
    :data:`_BIND_DEPTH` counts as nothing mounted, as does a bind whose source isn't an
    absolute path, which isn't followed.

    Args:
        listed: The entries that may hold the directory.
        directory: The directory, whether or not it exists.
        depth: How many binds were followed to get here.
        via: The mounted bind followed to get here, if any: its mount point and its source,
            each with its symbolic links followed, and its entry.

    Returns:
        What isn't mounted there; else None.
    """
    target = Path(os.path.realpath(directory))
    deepest: tuple[Path, _MountPoint] | None = None
    for entry in listed:
        resolved = Path(os.path.realpath(entry.path))
        if target.is_relative_to(resolved) and (
            deepest is None or len(resolved.parts) > len(deepest[0].parts)
        ):
            deepest = (resolved, entry)
    if deepest is None:
        return None
    resolved, entry = deepest
    if resolved == Path("/"):
        return None
    if entry.source is None:
        if not _mounted(resolved):
            return _Unmounted(entry.path)
        return _unshown(via, resolved, entry)
    bind = _Unmounted(entry.path, entry.source)
    if depth == _BIND_DEPTH or not os.path.isabs(entry.source):
        return bind
    try:
        mounted = _bound(resolved, entry.source)
    except PermissionError as error:  # A look at what holds the source could fail too.
        return _Unmounted(entry.path, entry.source, error.errno)
    except OSError as error:  # Can't be told; the path below the source is checked first.
        mounted, bind = False, _Unmounted(entry.path, entry.source, error.errno)
    others = [other for other in listed if other is not entry]
    through = Path(entry.source) / target.relative_to(resolved)
    if not mounted:
        return _unmounted_among(others, through, depth + 1) or bind
    unshown = _unshown(via, resolved, entry)
    if unshown is not None:
        return unshown
    source = Path(os.path.realpath(entry.source))
    return _unmounted_among(others, through, depth + 1, (resolved, source, entry))


def _unshown(
    via: tuple[Path, Path, _MountPoint] | None, mount_point: Path, entry: _MountPoint
) -> _Unmounted | None:
    """Say so when the bind followed to get here doesn't show what is mounted below its source.

    A mounted bind shows its source at its mount point, and what is mounted below the source
    shows at the same path below the mount point only while the bind carries it. ``rbind``
    carries what was mounted before it, and a bind of either kind what is mounted after it, by
    shared propagation, systemd's default; a plain bind mounted after a drive below its source
    shows the directory that drive is mounted over instead, on the disk below (round 6 of #75).
    So the bind's view of the mount point must be the same directory as the mount point itself
    (:data:`_samefile`), and a view that can't be looked up shows nothing there. The source's
    own drive, at the source or above it, needs no such look: the bind's source is on it, and
    :func:`_bound` compared that.

    Args:
        via: The mounted bind followed to get here, as :func:`_unmounted_among` takes it, if
            any.
        mount_point: The mount point found, with something mounted on it, its symbolic links
            followed.
        entry: Its entry.

    Returns:
        What isn't shown, with the bind; None when the bind shows it, or there's no bind.
    """
    if via is None:
        return None
    bind_point, bind_source, bind = via
    if mount_point == bind_source or not mount_point.is_relative_to(bind_source):
        return None  # The source's own drive.
    view = bind_point / mount_point.relative_to(bind_source)
    try:
        if _samefile(str(view), mount_point):
            return None
    except OSError:
        pass  # The view can't be looked up, so it can't show the mount point either.
    return _Unmounted(entry.path, entry.source, unshown_by=bind)


def _mounted(mount_point: Path) -> bool:
    """Say whether a drive is mounted at a mount point fstab lists for one.

    The mount point counts only once it can be gone into (:func:`_enter`). With
    ``x-systemd.automount`` in fstab, what is mounted there while the drive isn't plugged in is
    autofs, standing in for the drive; going in tries to mount the drive, and fails once
    systemd's device timeout is up. Going in comes first: :data:`_ismount` goes in too, as it
    looks up the mount point's parent through it (``..``), so asked first, it would wait for an
    unplugged drive as well, and the drive would be waited for twice.

    Then :data:`_ismount` tells a file system mounted there by its device, which differs from
    the parent directory's. An empty mount point that systemd binds onto itself, as
    ``ReadWritePaths=`` and ``BindPaths=`` do to a directory that isn't a mount point yet, is
    still that directory, with its parent's device, so nothing is mounted there.

    Args:
        mount_point: The mount point, with its symbolic links followed.

    Returns:
        True if a file system is mounted there, and can be gone into.
    """
    try:
        _enter(mount_point)
    except OSError:
        return False  # An automount point whose drive won't mount, as while it is unplugged.
    return _ismount(mount_point)


def _bound(mount_point: Path, source: str) -> bool:
    """Say whether a bind mount is mounted at a mount point fstab lists for one.

    It is gone into first, as for a drive (:func:`_mounted`). Then the mount point counts only
    while it is the same directory as the bind's source, by device and inode
    (:data:`_samefile`): a mounted bind shows its source there, from the same disk or another,
    so anything else mounted there isn't the bind, and an empty mount point that systemd binds
    onto itself is still itself. It doesn't count while the source isn't there, as on a drive
    that isn't plugged in. Any other error looking the source up is another matter, whether
    this user may not, as in a directory only root may enter, or it is EIO, ELOOP or the like:
    then it can't be told at all, which the caller says (round 6 of #75 for the others).

    Args:
        mount_point: The mount point, with its symbolic links followed.
        source: The directory the bind mounts there, from its entry: an absolute path, since
            what a relative one names would depend on this process's working directory.

    Returns:
        True if the bind is mounted there, and can be gone into.

    Raises:
        OSError: If the source can't be looked up, other than because it isn't there (ENOENT,
            ENOTDIR): a PermissionError if this user may not (EACCES or EPERM).
    """
    try:
        _enter(mount_point)
    except OSError:
        return False  # Going in failed, as for an automount point that won't mount.
    try:
        return _samefile(source, mount_point)
    except FileNotFoundError, NotADirectoryError:
        return False  # The source isn't there, as on a drive that isn't plugged in.


def _unreachable(root: Path, *, check_mounts: bool = True) -> str | None:
    """Say why the vault at a directory can't be reached, and what to do about it.

    A vault under a mount point that ``/etc/fstab`` lists, while nothing is mounted there, is on
    a drive that isn't mounted, even when its directory seems to be there: the mount point is
    left behind, empty (:func:`_unmounted`). A missing vault directly in a directory drives are
    mounted in is a drive's top, whose drive isn't connected. So is one in a user's directory of
    mounted drives, such as ``/media/<user>``, unless that is itself a mounted drive, such as
    ``/media/<label>``, which a vault in a folder on it hasn't been made on yet. The directories
    are compared as the disk takes names, so ``/volumes`` is ``/Volumes`` on macOS.

    Args:
        root: The vault's directory, from the config file.
        check_mounts: Read ``/etc/fstab``, for a drive that isn't mounted. Only the demo's own
            vault, a throwaway one in its temporary directory, goes without, as the demo's
            backends say (#89); the other checks stay.

    Returns:
        Why, and what to do, or None when it is there, or when it has never been made. An
        ``/etc/fstab`` that is there but can't be read is a why: it may list the vault's drive.
    """
    if check_mounts:
        try:
            unmounted = _unmounted(root)
        except VaultError as error:
            return str(error)
        if unmounted is not None:
            return f"{unmounted.reason}; {unmounted.remedy}"
    connect = "if the vault is on an external drive, connect it"
    if os.path.lexists(root) and not root.exists():
        return f"it is a link to {os.readlink(root)}, which isn't there; {connect}"
    if root.exists():
        return None
    parent = Path(os.path.abspath(root)).parent
    if not parent.is_dir():
        return f"{parent} doesn't exist; {connect}"
    if _is_one_of(parent, _DRIVE_ROOTS) or (
        _is_one_of(parent.parent, _USER_DRIVE_ROOTS) and not _ismount(parent)
    ):
        return f"it isn't there, and {parent} is where drives are mounted; {connect}"
    return None


def _is_one_of(directory: Path, roots: Iterable[Path]) -> bool:
    """Say whether a directory is one of some others, however its name is spelled.

    Args:
        directory: The directory, which exists.
        roots: The others; those that don't exist are passed over.

    Returns:
        True if it is the same directory as one of them.
    """
    for root in roots:
        try:
            if os.path.samefile(directory, root):
                return True
        except OSError:
            continue
    return False


def _check_records_readable(root: Path, *, check_mounts: bool = True) -> None:
    """Make sure the vault's records can be read, for a question that can't wait for them.

    Args:
        root: The vault's directory, from the config file.
        check_mounts: Read ``/etc/fstab``, as :func:`_unreachable` takes it.

    Raises:
        VaultError: If the vault is on a drive that isn't connected or mounted, or that
            ``/etc/fstab``, there but unreadable, may say isn't; or if it holds mail while
            ``vault.db`` is missing or has no records.
        sqlite3.Error: If ``vault.db`` can't be read.
    """
    why = _unreachable(root, check_mounts=check_mounts)
    if why is not None:
        raise VaultError(
            f"can't tell which accounts' mail the vault at {root} holds: {why}, and if that "
            "vault is gone for good, point the vault key elsewhere, or take the account out of "
            "the config file by hand"
        )
    if not (root / MARKER).is_file() or not _holds_mail(root / MAILDIR):
        return
    if not (root / DB_FILE).is_file():
        raise VaultError(
            f"the vault at {root} holds mail, but its {DB_FILE} is missing, so it can't tell "
            "whose; run mail-archive rebuild-index to rebuild it from the files"
        )
    if not _has_records(root / DB_FILE):
        raise VaultError(
            f"the vault at {root} holds mail, but its {DB_FILE} has no records (it is empty, or "
            f"was never set up), so it can't tell whose; {MOVE_ASIDE}"
        )


def _has_records(path: Path) -> bool:
    """Say whether a ``vault.db`` has its schema, reading it without changing what it records.

    Args:
        path: The file.

    Returns:
        True unless it is at schema version 0, as an empty file or one never migrated is.

    Raises:
        sqlite3.Error: If it can't be read.
    """
    uri = f"{path.resolve().as_uri()}?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT)) as connection:
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute("PRAGMA fullfsync = ON")  # Does nothing off macOS.
        return connection.execute("PRAGMA user_version").fetchone()[0] != 0


def records_advice(error: BaseException) -> str:
    """Say what to do about an error reading ``vault.db``, when moving it aside is the way on.

    Args:
        error: The error.

    Returns:
        ``"; "`` and :data:`MOVE_ASIDE`, when SQLite can't read the file at all or its schema
        isn't this mail-archive's, as with one made by an earlier build; else an empty string.
    """
    if isinstance(error, sqlite3.Error) and (
        is_corrupt(error) or str(error).startswith(("no such table", "no such column"))
    ):
        return f"; {MOVE_ASIDE}"
    return ""


def check_records(connection: sqlite3.Connection, path: Path) -> None:
    """Make sure an open ``vault.db`` has the schema this mail-archive writes.

    Its first migration changed before it was released, so a ``vault.db`` that an earlier build
    made is at the same schema version with fewer tables, columns or indexes, or with the
    folders' levels unique among every row rather than only confirmed ones.

    Args:
        connection: ``vault.db``, migrated.
        path: Its path, for the message.

    Raises:
        VaultError: If a table, column or index is missing.
    """
    names = {
        (kind, name)
        for kind, name in connection.execute(
            "SELECT type, name FROM sqlite_schema WHERE type IN ('table', 'index')"
        )
    }
    columns = {row[1] for row in connection.execute("PRAGMA table_info(messages)")}
    if (
        ("table", "retired_accounts") not in names
        or ("index", "folders_by_levels") not in names
        or "missing_since" not in columns
    ):
        raise VaultError(
            f"{path} was made by an earlier build of mail-archive, whose records differ from "
            f"this one's: {MOVE_ASIDE}"
        )


def hold_vault_lock(root: Path, lock_dir: Path) -> AbstractContextManager[None]:
    """Hold the lock of the vault at a directory, when there is a vault there.

    Args:
        root: The vault's directory, from the config file.
        lock_dir: The app data dir's lock directory.

    Returns:
        A context manager that holds the vault's lock for its block, or does nothing when the
        directory holds no vault.

    Raises:
        VaultError: If the vault's marker can't be read, or isn't a regular file, as a symbolic
            link to one isn't (:func:`_read_marker`).
        VaultBusy: If another command holds the lock, once the block is entered.
    """
    if not (root / MARKER).is_file():
        return nullcontext()
    return vault_lock(lock_dir, Vault(root, _read_marker(root)))


@dataclass(frozen=True, slots=True)
class RetiredAccount:
    """An account taken out of the config file while the vault holds its mail (D7).

    Attributes:
        account: Its id, which stays its own.
        host: The IMAP server its mail came from.
        username: The login its mail came from.
        retired_at: When it was retired, in Unix seconds.
        email: Its own address, as its config entry wrote it when it was retired, which search
            still takes as mine (#223); None for one retired before ``vault.db`` kept it (vault
            migration 0013).
    """

    account: str
    host: str
    username: str
    retired_at: int
    email: str | None = None

    def matches(self, host: str, username: str) -> bool:
        """Say whether an account is this one: the same user on the same server.

        Args:
            host: The account's IMAP server, compared as DNS compares names
                (:func:`normal_host`).
            username: Its login, compared exactly, since a server may tell case apart.

        Returns:
            True if it is.
        """
        return normal_host(self.host) == normal_host(host) and self.username == username


def normal_host(host: str) -> str:
    """Spell a server's name the way DNS compares it, so two spellings of one name are equal.

    Surrounding spaces and one trailing dot go, a name in Unicode becomes its ASCII form
    (punycode, through IDNA, which also folds composed and decomposed letters together), and
    letters are lowercased. Two names for one mailbox, such as ``imap.googlemail.com`` and
    ``imap.gmail.com``, stay apart: only the server knows they are one.

    Args:
        host: The name, as given.

    Returns:
        Its comparable form.
    """
    text = host.strip()
    text = text.removesuffix(".")
    try:
        text = text.encode("idna").decode("ascii")
    except UnicodeError:
        pass  # Not a name IDNA can encode; compared as it is.
    return text.lower()


def retired_accounts(root: Path) -> dict[str, RetiredAccount]:
    """List the retired accounts, reading ``vault.db`` without changing it.

    Nothing migrates it first, as loading the config reads it, so it may be one made before
    vault migration 0013 kept each account's address: its records read with none, as they
    would once migrated.

    Args:
        root: The vault's directory, from the config file.

    Returns:
        Each retired account, by id; none when there's no ``vault.db``.

    Raises:
        sqlite3.Error: If ``vault.db`` can't be read.
    """
    kept = _query(root, "SELECT 1 FROM pragma_table_info('retired_accounts') WHERE name = 'email'")
    email = "email" if kept else "NULL"
    rows = _query(
        root,
        f"SELECT account, host, username, retired_at, {email} FROM retired_accounts",  # noqa: S608
    )
    return {row[0]: RetiredAccount(*row) for row in rows}


def retire_account(
    root: Path,
    account: str,
    *,
    host: str,
    username: str,
    email: str | None = None,
    clock: Callable[[], datetime] = _now,
) -> RetiredAccount:
    """Record an account as retired, keeping its id for its mail in the vault (D7).

    Nothing in the vault changes but this record. Retiring an account already retired, as one
    listed again whose resume didn't finish, records it again as of now, keeping the server and
    user name first recorded, with the address given now, if one is. Another account can't
    take over that record: the id stays the first account's.

    Args:
        root: The vault's directory.
        account: The account's id.
        host: Its IMAP server.
        username: Its login.
        email: Its own address, as its config entry writes it, which search still takes as mine
            once it is retired (#223); None for none, or to keep the one recorded.
        clock: Tells the time.

    Returns:
        What was recorded.

    Raises:
        VaultError: If there's no ``vault.db``, which a vault that holds mail always has, or
            the id is retired already for another user or server.
        sqlite3.Error: If ``vault.db`` can't be written.
    """
    path = root / DB_FILE
    if not path.is_file():
        raise VaultError(f"there's no vault.db in {root}, so there's no mail to retire")
    now = int(clock().timestamp())
    with closing(connect(path, VAULT)) as connection, transaction(connection):
        row = connection.execute(
            "SELECT host, username, email FROM retired_accounts WHERE account = ?", (account,)
        ).fetchone()
        if row is not None:
            existing = RetiredAccount(
                account, row[0], row[1], now, row[2] if email is None else email
            )
            if not existing.matches(host, username):
                raise VaultError(
                    f"its id is retired already, for user {existing.username!r} on "
                    f"{existing.host!r}, not {username!r} on {host!r}, so this isn't the account "
                    "whose mail the vault keeps under it; that record stays as it is. Set the "
                    "entry's host and user name back to the recorded ones, or take the entry "
                    "out of the config file by hand"
                )
            connection.execute(
                "UPDATE retired_accounts SET retired_at = ?, email = ? WHERE account = ?",
                (now, existing.email, account),
            )
            return existing
        retired = RetiredAccount(account, host, username, now, email)
        connection.execute(
            "INSERT INTO retired_accounts (account, host, username, retired_at, email) "
            "VALUES (?, ?, ?, ?, ?)",
            (retired.account, retired.host, retired.username, retired.retired_at, retired.email),
        )
    return retired


def resume_account(root: Path, account: str) -> bool:
    """Take an id off the retired list, as an account added with it again carries on.

    Args:
        root: The vault's directory.
        account: The account's id.

    Returns:
        True if it was retired.

    Raises:
        sqlite3.Error: If ``vault.db`` can't be written.
    """
    path = root / DB_FILE
    if not path.is_file():
        return False
    with closing(connect(path, VAULT)) as connection, transaction(connection):
        cursor = connection.execute("DELETE FROM retired_accounts WHERE account = ?", (account,))
    return cursor.rowcount > 0


# --- File names (D2) --------------------------------------------------------------------------


def flag_letters(flags: Iterable[str]) -> str:
    """Turn IMAP flags into a file name's Maildir flag letters.

    Args:
        flags: The flags, such as ``\\Seen``. Case doesn't matter, and flags without a Maildir
            letter are left out: local state lives in ``vault.db``, never in the name (D2).

    Returns:
        The letters among ``DFPRST``, in that order, each at most once.
    """
    own = {flag.lower() for flag in flags}
    return "".join(letter for letter, flag in MAILDIR_FLAGS if flag.lower() in own)


def message_file_name(uidvalidity: int, uid: int, flags: Iterable[str]) -> str:
    """Name the file of a message archived from a server (D2).

    Args:
        uidvalidity: The folder's UIDVALIDITY. With it in the name, names stay unique across a
            UIDVALIDITY reset, so a reset never renames or deletes a file.
        uid: The message's UID.
        flags: Its IMAP flags.

    Returns:
        ``<uidvalidity>-<uid>:2,<FLAGS>.eml``.

    Raises:
        ValueError: If the UIDVALIDITY or the UID isn't a positive number that SQLite can store.
    """
    for value, what in ((uidvalidity, "UIDVALIDITY"), (uid, "UID")):
        if not 1 <= value <= _INT64:
            raise ValueError(f"a {what} is a positive number, not {value}")
    return f"{uidvalidity}-{uid}{SEPARATOR}2,{flag_letters(flags)}.eml"


def local_file_name(sha256: str, flags: Iterable[str]) -> str:
    """Name the file of a message with no server UID: an import, the outbox, a draft (D2).

    Args:
        sha256: The sha256 of the message's bytes, in lowercase hex.
        flags: Its flags.

    Returns:
        ``L<first 16 hex digits of the sha256>:2,<FLAGS>.eml``.

    Raises:
        ValueError: If ``sha256`` isn't 64 lowercase hex digits.
    """
    if not _SHA256.fullmatch(sha256):
        raise ValueError(f"not a sha256 in lowercase hex: {sha256!r}")
    return f"L{sha256[:16]}{SEPARATOR}2,{flag_letters(flags)}.eml"


@dataclass(frozen=True, slots=True)
class FileName:
    """A vault file name, read back by :func:`parse_file_name`.

    Attributes:
        uidvalidity: The folder's UIDVALIDITY, or None for an ``L<hash>`` name.
        uid: The message's UID, or None for an ``L<hash>`` name.
        local_hash: The 16 hex digits of an ``L<hash>`` name, else None.
        letters: The Maildir flag letters, as the name has them.
    """

    uidvalidity: int | None
    uid: int | None
    local_hash: str | None
    letters: str

    @property
    def base(self) -> str:
        """What stays the same when the message's flags change: ``<uidvalidity>-<uid>``."""
        if self.local_hash is not None:
            return f"L{self.local_hash}"
        return f"{self.uidvalidity}-{self.uid}"

    @property
    def flags(self) -> frozenset[str]:
        """The IMAP flags its letters stand for."""
        return frozenset(flag for letter, flag in MAILDIR_FLAGS if letter in self.letters)


def parse_file_name(name: str) -> FileName | None:
    """Read a vault file name, with ``:`` or ``;`` before ``2,``.

    ``;`` is what a Windows port would have to write, since ``:`` starts an NTFS alternate data
    stream (D2).

    Args:
        name: The file's name.

    Returns:
        What it says, or None if it isn't the name of a vault file.
    """
    match = _FILE_NAME.fullmatch(name)
    if match is None:
        return None
    if match["hash"] is not None:
        return FileName(None, None, match["hash"], match["letters"])
    uidvalidity, uid = int(match["uidvalidity"]), int(match["uid"])
    if uidvalidity > _INT64 or uid > _INT64:
        return None
    return FileName(uidvalidity, uid, None, match["letters"])


# --- Folder directories (D2) ------------------------------------------------------------------

# Percent-encoded in every level of a folder's directory: D2's list, plus "/", which no name on
# disk can hold, and the characters that safe_line() takes out of what it prints (D20) - the
# bidirectional controls and the line separators - so that every vault path prints as it is.
_ENCODED = frozenset('%\\:*?"<>|/')
_UNPRINTABLE = frozenset(
    chr(code) for code in (*range(0x202A, 0x202F), *range(0x2066, 0x206A), 0x2028, 0x2029)
)
_MAILDIR_SUBDIRECTORIES = frozenset({"cur", "new", "tmp"})
# What the distinct form keeps as it is: ASCII digits, space and punctuation. Every letter, and
# everything outside ASCII, is percent-encoded, so no disk can fold two distinct forms together.
_DISTINCT_KEEPS = frozenset(string.digits + " !#$&'()+,-.;=@[]^_`{}~")


def folder_segments(name: str, delimiter: str | None) -> tuple[str, ...]:
    """Split a folder's name into its levels, at the server's hierarchy delimiter.

    Args:
        name: The full name, decoded from modified UTF-7, as sync lists it.
        delimiter: The server's hierarchy delimiter, or None when its namespace is flat.

    Returns:
        Each level's name, from the top.

    Raises:
        ValueError: If a level is empty, which no directory can be named.
    """
    segments = tuple(name.split(delimiter)) if delimiter else (name,)
    if any(not segment for segment in segments):
        raise ValueError(f"the folder name {name!r} has an empty level, which can't be a directory")
    return segments


def _needs_encoding(character: str) -> bool:
    """Say whether a character is percent-encoded wherever it is in a level's name.

    Args:
        character: One character.

    Returns:
        True for D2's characters, ``/``, control characters, the characters safe_line() drops
        or replaces, and unpaired surrogates.
    """
    code = ord(character)
    return (
        character in _ENCODED
        or code < 0x20
        or 0x7F <= code <= 0x9F
        or character in _UNPRINTABLE
        or 0xD800 <= code <= 0xDFFF
    )


def _escape(character: str) -> str:
    """Percent-encode one character's UTF-8 bytes, in uppercase hex.

    Args:
        character: The character. An unpaired surrogate is encoded as UTF-8 would, if it could.

    Returns:
        Such as ``%3A``.
    """
    return "".join(f"%{byte:02X}" for byte in character.encode("utf-8", "surrogatepass"))


def encode_segment(segment: str, *, distinct: bool = False) -> str:
    """Turn one level of a folder's name into a directory name (D2).

    The plain form percent-encodes ``%``, ``\\``, ``:``, ``*``, ``?``, ``"``, ``<``, ``>``,
    ``|``, ``/``, control characters, the bidirectional controls and line separators, and a
    leading ``.``. A level named ``cur``, ``new`` or ``tmp`` in any case has its first
    character encoded too, so it can't be taken for a Maildir directory.

    The distinct form also encodes every letter, and every character outside ASCII. It is for a
    folder whose plain form a case-insensitive disk would take for a sibling's, such as
    ``Work`` beside ``work``: no disk can fold two distinct forms into one.

    Both forms decode, with :func:`decode_segment`, to the level's name.

    Args:
        segment: The level's name.
        distinct: Make the distinct form.

    Returns:
        The directory name.

    Raises:
        ValueError: If the level is empty.
    """
    if not segment:
        raise ValueError("an empty level of a folder name can't be a directory")
    encoded = [
        _escape(character)
        if _needs_encoding(character)
        or (index == 0 and character == ".")
        or (distinct and character not in _DISTINCT_KEEPS)
        else character
        for index, character in enumerate(segment)
    ]
    if segment.lower() in _MAILDIR_SUBDIRECTORIES:
        encoded[0] = _escape(segment[0])
    return "".join(encoded)


def decode_segment(component: str) -> str:
    """Turn a folder directory's name back into the level of the folder name it stands for.

    Args:
        component: The directory's name.

    Returns:
        The level's name.

    Raises:
        ValueError: If the name isn't one :func:`encode_segment` makes, in either form.
    """
    data = bytearray()
    index = 0
    while index < len(component):
        character = component[index]
        pair = component[index + 1 : index + 3]
        if character == "%" and len(pair) == 2 and all(c in string.hexdigits for c in pair):
            data.append(int(pair, 16))
            index += 3
        else:
            data += character.encode("utf-8", "surrogatepass")
            index += 1
    try:
        segment = data.decode("utf-8", "surrogatepass")
    except UnicodeDecodeError:
        raise ValueError(f"{component!r} isn't a folder directory the vault makes") from None
    if not segment or component not in (
        encode_segment(segment),
        encode_segment(segment, distinct=True),
    ):
        raise ValueError(f"{component!r} isn't a folder directory the vault makes")
    return segment


def fold_key(text: str) -> str:
    """Fold a name the way a case-insensitive, normalization-insensitive disk compares it.

    macOS's file systems usually ignore case, and APFS and HFS+ ignore Unicode normalization,
    so ``Work`` and ``work``, or ``Café`` composed and decomposed, are one name there. HFS+
    also ignores zero-width and directional format characters and the byte order mark, so
    ``Work`` with a zero-width joiner is ``Work`` there; they are dropped first, so that no
    combining mark is left out of its canonical order.

    Args:
        text: The name.

    Returns:
        Its canonical caseless form: equal for two names such a disk takes for one.
    """
    kept = text.translate(_IGNORED_BY_HFS)
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", kept).casefold())


def _json(values: Iterable[object]) -> str:
    """Write a list as compact JSON, keeping non-ASCII characters as they are.

    Args:
        values: The items.

    Returns:
        The JSON array.
    """
    return json.dumps(list(values), ensure_ascii=False, separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class VaultFolder:
    """A server folder's place in the vault, from :func:`vault_folder`.

    Attributes:
        id: Its row in ``vault.db``'s folders.
        account: The account id.
        segments: Its name's levels.
        path: Its directory, relative to ``Maildir/<account>/``, with ``/`` between levels.
    """

    id: int
    account: str
    segments: tuple[str, ...]
    path: str


@dataclass(frozen=True, slots=True)
class CachedFolder:
    """The messages the header cache keeps of a server folder, present or not.

    Attributes:
        by_number: Each message's Message-ID (normalized, or None) and RFC822.SIZE, by its
            UIDVALIDITY and UID.
        message_ids: Every Message-ID among them.
    """

    by_number: Mapping[tuple[int, int], tuple[str | None, int]]
    message_ids: frozenset[str]


@dataclass(frozen=True, slots=True)
class ServerFolders:
    """What the header cache knows of an account's folders, for telling which of them a
    directory that :func:`rebuild_index` recorded belongs to (:func:`_owner`).

    Attributes:
        levels: The levels of every folder the server listed at the last sync, and of each
            level above one (:func:`folder_levels`).
        cached: For each listed folder whose levels match a recorded directory's but for case
            and Unicode normalization, the messages the cache keeps of it.
        unlisted: The levels of each folder the cache keeps that the server no longer lists,
            whose levels match a recorded directory's but for case and Unicode normalization.
    """

    levels: frozenset[tuple[str, ...]]
    cached: Mapping[tuple[str, ...], CachedFolder]
    unlisted: frozenset[tuple[str, ...]] = frozenset()


def vault_folder(
    connection: sqlite3.Connection,
    vault: Vault,
    account: str,
    name: str,
    delimiter: str | None,
    *,
    server: ServerFolders | None = None,
) -> VaultFolder:
    """Find a server folder's directory in the vault, choosing one the first time.

    A folder is known by its name's levels, so the same folder always maps to the same
    directory. A new level gets the plain form of its name, unless a sibling already has a
    directory that a case-insensitive disk would take for that one, in ``vault.db`` or on the
    disk; then it gets the distinct form (:func:`encode_segment`). The choice is recorded in
    ``vault.db``.

    A level that :func:`rebuild_index` recorded from a directory, which no server folder has
    confirmed since, is this one's when its files show that it is (:func:`_owner`): its levels
    are what the directory's name decodes to, which a disk may have rewritten (HFS+, exFAT and
    FAT32 list a composed name decomposed) or someone renamed in case, so they can match this
    folder but for case and normalization, or match another folder exactly. The row is then
    confirmed, taking the server's spelling, so the folder keeps its files rather than getting a
    second directory; otherwise this level gets a directory of its own.

    Args:
        connection: ``vault.db``.
        vault: The vault.
        account: The account id.
        name: The folder's full name, as sync lists it.
        delimiter: The server's hierarchy delimiter, or None.
        server: What the header cache knows of the account's folders. None, when the cache
            lists none, confirms no recorded row.

    Returns:
        The folder.

    Raises:
        ValueError: If the name has an empty level, a level too long to be a directory name,
            or ``account`` isn't an account id.
        VaultError: If no directory name is free for a level, which only directories made by
            something else can cause.
    """
    if not _ACCOUNT_ID.fullmatch(account):
        raise ValueError(f"not an account id: {account!r}")
    segments = folder_segments(name, delimiter)
    account_dir = vault.maildir / account
    folder_id: int | None = None
    path = ""
    with transaction(connection):
        for depth in range(1, len(segments) + 1):
            prefix = segments[:depth]
            level_name = (delimiter or "").join(prefix)
            found = _match_level(connection, account, folder_id, path, prefix, server)
            if found is not None:
                folder_id, path, adopted = found
                if adopted:
                    connection.execute(
                        "UPDATE folders SET segments = ?, name = ? WHERE id = ?",
                        (_json(prefix), level_name, folder_id),
                    )
                else:
                    connection.execute(
                        "UPDATE folders SET name = ? WHERE id = ? AND name IS NOT ?",
                        (level_name, folder_id, level_name),
                    )
                continue
            parent_dir = account_dir / path if path else account_dir
            component = _new_component(connection, account, folder_id, parent_dir, prefix[-1])
            path = f"{path}/{component}" if path else component
            folder_id = _inserted(
                connection.execute(
                    "INSERT INTO folders (account, parent_id, segments, name, path, path_key) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (account, folder_id, _json(prefix), level_name, path, fold_key(path)),
                )
            )
    if folder_id is None:  # folder_segments() never returns no levels.
        raise ValueError(f"the folder name {name!r} has no levels")
    return VaultFolder(folder_id, account, segments, path)


def find_vault_folder(
    connection: sqlite3.Connection,
    account: str,
    name: str,
    delimiter: str | None,
    *,
    server: ServerFolders | None = None,
) -> int | None:
    """Find the folder row that stands for a server folder, changing nothing.

    It matches as :func:`vault_folder` does, a row that rebuild-index recorded included, by
    the same rule, but neither confirms that row nor makes any.

    Args:
        connection: ``vault.db``.
        account: The account id.
        name: The folder's full name, as sync lists it.
        delimiter: The server's hierarchy delimiter, or None.
        server: What the header cache knows of the account's folders, as :func:`vault_folder`
            takes it; None matches no recorded row.

    Returns:
        The row's id, or None if the vault has no directory for the folder yet.
    """
    try:
        segments = folder_segments(name, delimiter)
    except ValueError:
        return None
    folder_id: int | None = None
    path = ""
    for depth in range(1, len(segments) + 1):
        found = _match_level(connection, account, folder_id, path, segments[:depth], server)
        if found is None:
            return None
        folder_id, path, _ = found
    return folder_id


def folder_levels(names: Iterable[tuple[str, str | None]]) -> frozenset[tuple[str, ...]]:
    """List the levels of some server folders, and of each level above one.

    Args:
        names: Each folder's full name and hierarchy delimiter, as sync lists them.

    Returns:
        Every folder's levels, and each prefix of them; a name with an empty level, which can
        have no directory, is left out.
    """
    levels: set[tuple[str, ...]] = set()
    for name, delimiter in names:
        try:
            segments = folder_segments(name, delimiter)
        except ValueError:
            continue
        levels.update(segments[:depth] for depth in range(1, len(segments) + 1))
    return frozenset(levels)


def _match_level(
    connection: sqlite3.Connection,
    account: str,
    parent_id: int | None,
    parent_path: str,
    prefix: tuple[str, ...],
    server: ServerFolders | None,
) -> tuple[int, str, bool] | None:
    """Find the row that stands for one level of a server folder's name.

    The row a server folder has confirmed with exactly these levels is it. Failing that, a row
    that rebuild-index recorded (its ``name`` is still NULL) under the same parent, whose level
    matches this one but for case and normalization, is it when its files show that this is the
    folder they came from (:func:`_owner`), whatever its own spelling: the directory's name
    can't tell, since a disk that lists names decomposed rewrites a composed one into its
    decomposed twin's, and a directory can be renamed in case, or kept by a folder the server no
    longer lists while another takes a name like it. A row a server has confirmed is never taken
    for another spelling, so two sibling folders that differ only by case each keep their own.

    Args:
        connection: ``vault.db``.
        account: The account id.
        parent_id: The level above's row, or None at the top.
        parent_path: Its directory, relative to ``Maildir/<account>/``; empty at the top.
        prefix: The levels, down to this one.
        server: What the header cache knows of the account's folders; None takes no recorded
            row.

    Returns:
        The row's id, its path, and whether it is a recorded row that takes this spelling
        (False when it is confirmed with its own); or None.
    """
    row = connection.execute(
        "SELECT id, path FROM folders WHERE account = ? AND segments = ? AND name IS NOT NULL",
        (account, _json(prefix)),
    ).fetchone()
    if row is not None:
        return row[0], row[1], False
    if server is None:
        return None
    key = fold_key(prefix[-1])
    for row_id, path, segments in connection.execute(
        "SELECT id, path, segments FROM folders WHERE account = ? AND parent_id IS ? "
        "AND name IS NULL ORDER BY id",
        (account, parent_id),
    ).fetchall():
        levels = tuple(json.loads(segments))
        if fold_key(levels[-1]) == key and _owner(connection, server, row_id, levels) == prefix:
            return row_id, path, levels != prefix
    return None


def _folds(levels: tuple[str, ...]) -> tuple[str, ...]:
    """Fold each level of a folder name as a case- and normalization-insensitive disk does.

    Args:
        levels: The levels.

    Returns:
        Their :func:`fold_key` forms.
    """
    return tuple(fold_key(level) for level in levels)


def folder_owner(
    connection: sqlite3.Connection, server: ServerFolders, folder_id: int
) -> tuple[str, ...] | None:
    """Tell which listed server folder a folder row that rebuild-index recorded belongs to.

    Args:
        connection: ``vault.db``.
        server: What the header cache knows of the account's folders.
        folder_id: The row, whose ``name`` is NULL.

    Returns:
        The owner's levels, or None (:func:`_owner`).
    """
    (segments,) = connection.execute(
        "SELECT segments FROM folders WHERE id = ?", (folder_id,)
    ).fetchone()
    return _owner(connection, server, folder_id, tuple(json.loads(segments)))


def _owner(
    connection: sqlite3.Connection,
    server: ServerFolders,
    row_id: int,
    levels: tuple[str, ...],
) -> tuple[str, ...] | None:
    """Tell which listed server folder a row that rebuild-index recorded belongs to, if any.

    The row's levels are what its directory's name decodes to, so they can't tell on their own.
    Its files can: each one's name carries the UIDVALIDITY and UID its message was fetched under,
    and the header cache knows each folder's messages by those, with their Message-IDs. Of the
    listed folders whose levels match the row's but for case and normalization, each is weighed
    on all the row's files, so that one odd message never decides:

    - it agrees with a file when the cache has a message under the file's numbers with the same
      Message-ID (or, neither having one, the same size), or, failing a message under those
      numbers, one with the same Message-ID, as after a UIDVALIDITY change;
    - it disagrees with a file when the cache has a message with another Message-ID under the
      file's numbers: another message, since the cache and the file both take a message's first
      Message-ID field, whichever one ENVELOPE reports (#68);
    - a size alone never disagrees, since servers report sizes that differ from the bytes
      (docs/PLAN.md §10);
    - a folder whose disagreements are at least as many as its agreements is ruled out; of the
      rest, the one with the most agreements, less its disagreements, owns the row, and a tie
      leaves it to none.

    With no agreement at all, as for a level with no files of its own, the row belongs to the
    listed folder with exactly its levels, unless that one was ruled out, or the row has files
    and the cache knows another folder, listed or not, with the same levels but for Unicode
    normalization: a disk that lists names decomposed (HFS+, exFAT, FAT32) may have given the
    other's directory this spelling, so the spelling alone tells nothing. Failing that, a level
    with no files belongs to the one listed folder whose levels match its, if there is one.

    Args:
        connection: ``vault.db``.
        server: What the header cache knows of the account's folders.
        row_id: The row.
        levels: Its levels.

    Returns:
        The owner's levels, or None.
    """
    folded = _folds(levels)
    candidates = [
        other for other in server.levels if len(other) == len(levels) and _folds(other) == folded
    ]
    files = connection.execute(
        "SELECT uidvalidity, uid, message_id, size FROM messages WHERE folder_id = ? "
        "AND uid IS NOT NULL",
        (row_id,),
    ).fetchall()
    scores: dict[tuple[str, ...], tuple[int, int]] = {}
    ruled_out: set[tuple[str, ...]] = set()
    for candidate in candidates:
        cached = server.cached.get(candidate)
        if cached is None:
            continue
        exact = by_id = against = 0
        for uidvalidity, uid, message_id, size in files:
            known = cached.by_number.get((uidvalidity, uid))
            if known is None:
                if message_id is not None and message_id in cached.message_ids:
                    by_id += 1
            elif known[0] != message_id:
                against += 1
            elif message_id is not None or known[1] == size:
                exact += 1
            # Else neither has a Message-ID and the sizes differ, which tells nothing either way.
        if against and against >= exact + by_id:
            ruled_out.add(candidate)
        elif exact or by_id:
            scores[candidate] = (exact + by_id - against, exact)
    if scores:
        ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
        if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
            return None
        return ranked[0][0]
    if levels in server.levels and levels not in ruled_out:
        decomposed = tuple(_nfd(level) for level in levels)
        twinned = any(
            other != levels and tuple(_nfd(level) for level in other) == decomposed
            for other in (*candidates, *server.unlisted)
        )
        if not files or not twinned:
            return levels
    if not files and len(candidates) == 1:
        return candidates[0]
    return None


def _too_long(component: str) -> bool:
    """Say whether a directory name is too long for some disk the vault can be on.

    Args:
        component: The directory name.

    Returns:
        True if it is over 255 bytes of UTF-8, as Linux counts, composed or decomposed, or
        over 255 UTF-16 units once decomposed, as HFS+ counts. HFS+ keeps names decomposed, so
        a vault copied from it to Linux has the decomposed name, which takes more bytes.
    """
    decomposed = unicodedata.normalize("NFD", component)
    return (
        max(
            len(component.encode("utf-8", "surrogatepass")),
            len(decomposed.encode("utf-8", "surrogatepass")),
            len(decomposed.encode("utf-16-le", "surrogatepass")) // 2,
        )
        > _NAME_MAX
    )


def _inserted(cursor: sqlite3.Cursor) -> int:
    """Read the id of the row an ``INSERT`` made.

    Args:
        cursor: The ``INSERT``'s cursor.

    Returns:
        The row id.

    Raises:
        sqlite3.DatabaseError: If it made no row.
    """
    if cursor.lastrowid is None:
        raise sqlite3.DatabaseError("an INSERT made no row")
    return cursor.lastrowid


def _new_component(
    connection: sqlite3.Connection,
    account: str,
    parent_id: int | None,
    parent_dir: Path,
    segment: str,
) -> str:
    """Choose a new level's directory name, keeping clear of its siblings'.

    Args:
        connection: ``vault.db``, in a transaction.
        account: The account id.
        parent_id: The level above's row, or None at the top.
        parent_dir: The level above's directory, which may not exist yet.
        segment: The new level's name.

    Returns:
        The plain form of its name, or else its distinct form.

    Raises:
        ValueError: If the form it needs is too long to be a directory name.
        VaultError: If a sibling has each form already.
    """
    siblings = {
        fold_key(path.rpartition("/")[2])
        for (path,) in connection.execute(
            "SELECT path FROM folders WHERE account = ? AND parent_id IS ?", (account, parent_id)
        )
    }
    try:
        on_disk = os.listdir(parent_dir)
    except FileNotFoundError:
        on_disk = []
    for candidate in (encode_segment(segment), encode_segment(segment, distinct=True)):
        # The distinct form is never shorter than the plain one, so a plain form too long
        # leaves no name to try.
        if _too_long(candidate):
            raise ValueError(
                "a level of its name is too long to be a directory name once encoded: disks "
                f"allow {_NAME_MAX} bytes, or on HFS+ {_NAME_MAX} characters once decomposed"
            )
        key = fold_key(candidate)
        if key in siblings:
            continue
        # A directory with exactly this name, unknown to vault.db, is this folder's: both
        # forms decode to its name. One that differs only by case belongs to another folder.
        if any(fold_key(entry) == key and entry != candidate for entry in on_disk):
            continue
        return candidate
    raise VaultError(
        f"no directory name is free for the folder level {segment!r} in {parent_dir}: other "
        "directories there already have both of its names"
    )


# --- Writing ----------------------------------------------------------------------------------


def full_fsync(descriptor: int) -> None:
    """Flush an open file or directory to the disk itself.

    On macOS ``fsync()`` only hands the data to the drive, which may hold it in a cache that a
    power cut loses, so ``F_FULLFSYNC`` is used where it exists. Where the file system says it
    can't do that, a plain ``fsync()`` is the next best. Any other error, such as an I/O error,
    is a flush that failed, and is raised.

    Args:
        descriptor: The open file's descriptor.

    Raises:
        OSError: If the file can't be flushed.
    """
    full = getattr(fcntl, "F_FULLFSYNC", None)
    if full is not None:
        try:
            fcntl.fcntl(descriptor, full)
            return
        except OSError as error:
            if error.errno not in _NO_FULL_FSYNC:
                raise
    os.fsync(descriptor)


def fsync_directory(path: Path) -> None:
    """Flush a directory to disk, so that the names just made or removed in it last.

    It is opened as a directory only (``O_DIRECTORY``), so anything else at its path fails at
    once: a FIFO, which a plain open would wait on until something opened it for writing (#215).

    Args:
        path: The directory.

    Raises:
        NotADirectoryError: If something other than a directory is there.
        OSError: If it can't be opened or flushed.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        full_fsync(descriptor)
    finally:
        os.close(descriptor)


def _uncached(descriptor: int) -> None:
    """Keep a file about to be written out of the system's cache, where the system allows it.

    Otherwise the re-read that verifies a file comes from the cache, which still holds the
    pages just written, and checks memory rather than the disk. On macOS ``F_NOCACHE`` keeps
    the pages out. It is a request: a file system that refuses it only narrows the check.

    Args:
        descriptor: The new file's descriptor, before anything is written to it.
    """
    nocache = getattr(fcntl, "F_NOCACHE", None)
    if nocache is None:
        return
    try:
        fcntl.fcntl(descriptor, nocache, 1)
    except OSError as error:
        logger.debug("F_NOCACHE refused (%s); a re-read may come from the cache", error.strerror)


def _drop_cached(descriptor: int) -> None:
    """Drop a flushed file's pages from the system's cache, where the system allows it.

    On Linux ``posix_fadvise(POSIX_FADV_DONTNEED)`` drops them once they are on disk, so the
    re-read that verifies the file comes from the disk. It is a request, as :func:`_uncached`
    is.

    Args:
        descriptor: The file's descriptor, after it was flushed.
    """
    advise = getattr(os, "posix_fadvise", None)
    if advise is None:
        return
    try:
        advise(descriptor, 0, 0, os.POSIX_FADV_DONTNEED)
    except OSError as error:
        logger.debug("posix_fadvise refused (%s); a re-read may come from the cache", error)


@contextmanager
def open_regular(path: Path) -> Iterator[tuple[int, os.stat_result]]:
    """Open a vault or bin file to read or flush it, only while it is a regular file (#215).

    It is opened without following a symbolic link at its last level, and without waiting on a
    FIFO, as a plain open would until something opened it for writing; then the descriptor
    itself says what it opened (``fstat``), so nothing swapped in after a look by name is read.
    The descriptor is closed whatever happens: a directory opened so is never left open, as
    ``os.fdopen()`` leaves one open when it refuses it.

    Args:
        path: The file.

    Yields:
        Its descriptor, read-only, and what ``fstat`` says of it.

    Raises:
        NotRegularFile: If something other than a regular file is there.
        OSError: If it can't be opened, as when nothing is there (``FileNotFoundError``), or
            this user may not read it.
    """
    try:
        descriptor = os.open(path, _READ_REGULAR)
    except FileNotFoundError, NotADirectoryError:
        raise
    except OSError as error:
        # The open itself refuses a symbolic link (ELOOP, as O_NOFOLLOW asks), a socket
        # (EOPNOTSUPP on macOS, ENXIO on Linux) and a directory this user may not read (EACCES):
        # what is there tells those from a regular file that can't be opened.
        if _other_than_regular(path):
            raise _not_regular(path) from error
        raise
    try:
        found = os.fstat(descriptor)
        if not stat.S_ISREG(found.st_mode):
            raise _not_regular(path)
        yield descriptor, found
    finally:
        os.close(descriptor)


def _other_than_regular(path: Path) -> bool:
    """Say whether something other than a regular file is at a path, never following a symbolic
    link; False when nothing there can be looked at either."""
    try:
        return not stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _not_regular(path: Path) -> NotRegularFile:
    """Say that something other than a regular file is at a path (:class:`NotRegularFile`)."""
    return NotRegularFile(errno.EINVAL, "not a regular file", os.fspath(path))


def read_file(path: Path, limit: int | None = None) -> bytes:
    """Read a vault or bin file's bytes, never through a symbolic link, and never waiting on a
    FIFO: through the one descriptor that found it a regular file (:func:`open_regular`).

    Args:
        path: The file.
        limit: The most bytes to read, from its start; None to read it all.

    Returns:
        Its bytes, or as many of its first ones as ``limit`` says.

    Raises:
        NotRegularFile: If something other than a regular file is there.
        OSError: If it can't be read, as when it isn't there.
    """
    with open_regular(path) as (descriptor, _), open(descriptor, "rb", closefd=False) as file:
        return file.read(limit)


def sha256_file(path: Path, *, size: int | None = None) -> str | None:
    """Hash a vault or bin file's bytes as they are on disk, never through a symbolic link, and
    never waiting on a FIFO: through the one descriptor that found it a regular file
    (:func:`open_regular`).

    Given the length a row records, its length is read from that descriptor first, and a file
    of another length isn't read at all; nor is more than that length and one byte of any file
    read, so one that grows meanwhile is never read to its end (#215).

    Args:
        path: The file.
        size: The length it should have, or None to hash it whatever its length.

    Returns:
        The sha256, in lowercase hex; or None when ``size`` is given and the file's length
        isn't that.

    Raises:
        NotRegularFile: If something other than a regular file is there.
        OSError: If it can't be read, as when it isn't there.
    """
    with open_regular(path) as (descriptor, found):
        if size is None:
            with open(descriptor, "rb", buffering=0, closefd=False) as file:
                return hashlib.file_digest(file, "sha256").hexdigest()
        if found.st_size != size:
            return None
        return _sha256_of(descriptor, size)


def sha256_on_disk(path: Path) -> str:
    """Hash a vault file as the disk holds it, for archive & delete's check of a copy before it
    deletes the server's (#14; D9, invariant 1).

    A file found in the vault, rather than written by the run, may have pages in the system's
    cache from an earlier read, and a plain re-read would check memory. So the read asks to go to
    the disk, as a new file's re-read does (:meth:`FolderWriter.verify`): on Linux the file's
    clean pages are dropped first (``POSIX_FADV_DONTNEED``); on macOS the descriptor reads with
    ``F_NOCACHE``, which keeps the pages it reads out of the cache, though it can't evict pages
    another reader brought in before. Each is a request a file system may refuse, which only
    narrows the check. It reads through the one descriptor that found the file a regular one
    (:func:`open_regular`), never through a symbolic link, and never waiting on a FIFO.

    Args:
        path: The file.

    Returns:
        Its sha256, in lowercase hex.

    Raises:
        NotRegularFile: If something other than a regular file is there.
        OSError: If it can't be read, as when it isn't there.
    """
    with open_regular(path) as (descriptor, _):
        _uncached(descriptor)
        _drop_cached(descriptor)
        with open(descriptor, "rb", buffering=0, closefd=False) as file:
            return hashlib.file_digest(file, "sha256").hexdigest()


def size_and_sha256(path: Path) -> tuple[int, str] | None:
    """Take a vault file's length and sha256 from the one descriptor that found it a regular
    file, never through a symbolic link, and never waiting on a FIFO (:func:`open_regular`).

    Its length is what that descriptor's ``fstat`` says, and exactly that many bytes are read
    through it and hashed: so the two describe the same bytes, whatever happens at its name
    meanwhile (#309). A file that grows or shrinks while it is read, as one another program
    writes to, has neither taken; no more than its length and one byte of it is read.

    Args:
        path: The file.

    Returns:
        Its length in bytes and its sha256, in lowercase hex; or None when its length changed
        while it was read.

    Raises:
        NotRegularFile: If something other than a regular file is there.
        OSError: If it can't be read, as when it isn't there.
    """
    with open_regular(path) as (descriptor, found):
        digest = _sha256_of(descriptor, found.st_size)
    return None if digest is None else (found.st_size, digest)


def _sha256_of(descriptor: int, size: int) -> str | None:
    """Hash a length's bytes from a descriptor just opened, and read one byte more, which tells
    a file that grew: None when the file holds more bytes than that, or fewer."""
    digest, left = hashlib.sha256(), size + 1
    while left:
        chunk = os.read(descriptor, min(left, _READ_CHUNK))
        if not chunk:
            break
        digest.update(chunk)
        left -= len(chunk)
    return digest.hexdigest() if left == 1 else None


def message_id_of(data: bytes) -> str | None:
    """Read a message's Message-ID, as its identity uses it.

    It reads the first Message-ID field with
    :func:`~mail_archive.core.imap.first_message_id`, the reader that header rows and identity
    rows use too, so a vault copy's Message-ID is theirs. A field counts by its exact name, in
    any letter case, as :func:`~mail_archive.core.imap.message_id_fields` says.

    Args:
        data: The message's bytes, or at least its header.

    Returns:
        The first Message-ID field, normalized by
        :func:`~mail_archive.core.identity.normalize_message_id`, or None if there's none, or
        the first holds no ID.
    """
    end = _HEADER_END.search(data)
    header = data if end is None else data[: end.end()]
    return normalize_message_id(first_message_id(header))


def vault_identity(
    gm_msgid: int | None, message_id: str | None, rfc822_size: int | None
) -> str | None:
    """Work out a vault copy's identity, when what it needs is known.

    Args:
        gm_msgid: Its X-GM-MSGID on Gmail, else None.
        message_id: Its Message-ID, else None.
        rfc822_size: The RFC822.SIZE the server reported, else None. The file's own length
            won't do: some servers report a size that differs from the bytes.

    Returns:
        What :func:`~mail_archive.core.identity.message_identity` gives, or None when the
        identity needs an RFC822.SIZE that isn't known.
    """
    if gm_msgid is None and rfc822_size is None:
        return None
    return message_identity(gm_msgid=gm_msgid, message_id=message_id, size=rfc822_size or 0)


def _place(temp: Path, target: Path) -> bool:
    """Give a finished temporary file its name in ``cur/``, never replacing a file there.

    A hard link fails if the name is taken, so it can't replace anything. A file system
    without hard links, such as exFAT, gets a rename instead, after a check that the name is
    free. Between the check and the rename another process could take the name, so the
    commands that write to the vault hold :func:`vault_lock`. That lock is in the app data
    dir, so it keeps apart the commands of one machine, not two machines sharing a vault on a
    network drive; the vault is for one machine at a time. A rename that refuses to replace,
    ``renamex_np(RENAME_EXCL)`` on macOS or ``renameat2(RENAME_NOREPLACE)`` on Linux, would
    close the gap, but Python reaches neither without ``ctypes``, which the I/O scan
    (``tests/core/test_no_unguarded_io.py``) refuses.

    Args:
        temp: The file in ``tmp/``.
        target: Its name in ``cur/``.

    Returns:
        True if the file now has that name, False if the name was taken.

    Raises:
        OSError: If neither can be done.
    """
    try:
        os.link(temp, target)
        return True
    except FileExistsError:
        return False
    except OSError as error:
        if error.errno not in _NO_HARD_LINKS:
            raise
    if os.path.lexists(target):
        return False
    os.rename(temp, target)
    return True


def _check_account_directory(vault: Vault, account: str) -> None:
    """Refuse to write into an account's directory renamed in letter case.

    An account's directory is known by its id alone, which doctor and rebuild-index read from
    its name, so they don't follow one renamed: they would take its files for missing, and the
    directory for something else's. On a case-insensitive disk the writer would still reach it
    by the id, and write mail there that they'd never see; on a case-sensitive one it would
    make a second directory beside it.

    Args:
        vault: The vault.
        account: The account id.

    Raises:
        VaultError: If ``Maildir/`` holds the account's directory under another spelling.
    """
    try:
        names = os.listdir(vault.maildir)
    except FileNotFoundError, NotADirectoryError:
        return
    if account in names:
        return
    for name in names:
        if name.casefold() == account.casefold():
            raise VaultError(
                f"{vault.maildir / name} is account {account!r}'s directory, renamed in letter "
                f"case; doctor and rebuild-index know it only as {account}, so nothing is written "
                f"there until it has that name again: rename it back to {account}"
            )


def check_vault_present(root: Path, cause: BaseException | None = None) -> None:
    """Make sure the vault is still at its directory, as its drive may have been pulled.

    Its marker is looked for, not only its directory. A drive unmounted while a job runs, as by
    a lazy unmount (``umount -l``), leaves its mount point behind: for a vault at the drive's
    top, that is the vault's directory, there still but empty, on the disk that holds it, where
    nothing of the vault may be made again (#66).

    Args:
        root: The vault's directory.
        cause: The error that made it worth asking, if any.

    Raises:
        VaultGone: If the directory or its marker is gone.
    """
    if not root.is_dir():
        raise VaultGone(
            f"the vault's directory, {root}, is gone; is its drive connected?"
        ) from cause
    if not (root / MARKER).is_file():
        raise VaultGone(
            f"the vault's marker, {root / MARKER}, is gone, as when the vault's drive is no "
            f"longer mounted at {root}; is its drive connected and mounted?"
        ) from cause


def _make_directories(path: Path, root: Path, *, flush: bool = True) -> list[Path]:
    """Make a directory and any missing ones above it, inside the vault, for this user only.

    Every level below the vault's directory must be a directory of its own, never a symbolic
    link: a link would put mail outside the vault, where doctor and rebuild-index don't look,
    and they would take its files for missing. The vault's directory itself can be a link.
    Each new directory's name is flushed to disk in its parent, unless ``flush`` is False: the
    vault bin's batches make the directories of many entries first, then hand the parent of
    every level they made or found to the drive themselves, each directory once, before one
    full flush puts them all on the disk (#339).

    A level found there already, or made by another process just before this one could make it,
    is returned instead, unflushed: an earlier run may have made it and stopped, or failed,
    before it flushed its name, which on exFAT or FAT32 nothing else orders before what goes
    into it next. The vault bin's moves flush each one before they move a file into it (#215);
    a folder's writer doesn't, as its files are copies of mail a server holds.

    Args:
        path: The directory, inside ``root``.
        root: The vault's directory, which must still exist, with its marker.
        flush: Whether to flush each new level's name in its parent.

    Returns:
        The levels it found rather than made, from the top down.

    Raises:
        VaultGone: If the vault's directory or its marker is gone, as when its drive was
            disconnected or unmounted (:func:`check_vault_present`).
        VaultError: If a level is a symbolic link, or something other than a directory.
        OSError: If a directory can't be made.
    """
    check_vault_present(root)
    current = root
    found: list[Path] = []
    for part in path.relative_to(root).parts:
        current = current / part
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            try:
                current.mkdir(mode=0o700)
            except FileExistsError:
                mode = os.lstat(current).st_mode
            else:
                if flush:
                    fsync_directory(current.parent)
                continue
        if stat.S_ISLNK(mode):
            raise VaultError(
                f"{current} is a symbolic link, and the vault keeps mail only in directories "
                "of its own; put the directory itself there"
            )
        if not stat.S_ISDIR(mode):
            raise VaultError(f"{current} is in the way of a folder's directory: it isn't one")
        found.append(current)
    return found


def clean_temporary_files(tmp: Path, cur: Path) -> tuple[int, list[Path]]:
    """Remove what interrupted writes left in a folder's ``tmp/``.

    A file there that never reached ``cur/`` isn't a vault file, and its message is still on
    the server, so it is removed. One whose name, less the random prefix the writer gave it,
    is in ``cur/`` is removed only if it is another hard link to that very file, which a crash
    between the link and the removal of its ``tmp/`` name leaves. Otherwise it is left as it
    is, and reported: after a crash in a rename on exFAT or FAT32 it could share the ``cur/``
    file's data, which removing it would free, and on a drive shared with another machine it
    could be that machine's write under way. The caller holds :func:`vault_lock`, so no other
    write by this machine is.

    Args:
        tmp: The folder's ``tmp/``.
        cur: Its ``cur/``.

    Returns:
        How many files were removed, and the ones left in place. Hidden files, such as
        Finder's, are left alone, and not counted.
    """
    try:
        entries = list(os.scandir(tmp))
    except FileNotFoundError:
        return 0, []
    removed = 0
    kept: list[Path] = []
    for entry in entries:
        if entry.name.startswith(".") or entry.is_dir(follow_symlinks=False):
            continue
        match = _TEMPORARY_NAME.fullmatch(entry.name)
        if match is not None and not _second_link(entry, cur / match["name"]):
            kept.append(Path(entry.path))
            continue
        os.unlink(entry.path)
        removed += 1
    return removed, kept


def _second_link(entry: os.DirEntry[str], placed: Path) -> bool:
    """Say whether a ``tmp/`` file can go, because ``cur/`` holds no file of its name, or this one.

    Args:
        entry: The file in ``tmp/``.
        placed: Where the writer would have put it in ``cur/``.

    Returns:
        True if nothing in ``cur/`` has the name, or the two names are hard links to one
        file, which the file system counts as such; False if removing it could cost
        ``cur/``'s file.
    """
    try:
        there = os.lstat(placed)
    except FileNotFoundError:
        return True
    here = entry.stat(follow_symlinks=False)
    return (
        stat.S_ISREG(here.st_mode)
        and (here.st_dev, here.st_ino) == (there.st_dev, there.st_ino)
        and here.st_nlink > 1
    )


@dataclass(frozen=True, slots=True)
class Written:
    """A message's file in ``cur/``, from :meth:`FolderWriter.write`.

    Attributes:
        name: The file's name.
        sha256: The sha256 of the bytes it was asked to hold.
        size: Their length.
        new: True if this call wrote it; False if it was there already, with the same bytes.
    """

    name: str
    sha256: str
    size: int
    new: bool


class FolderWriter:
    """Writes messages into one folder's directory: to ``tmp/``, then into ``cur/``.

    Opening one makes the folder's ``cur/``, ``new/`` and ``tmp/``, removes what interrupted
    writes left in ``tmp/``, and notes every file already in ``cur/``, so that a message whose
    file is there under other flags is found rather than written twice. The caller holds
    :func:`vault_lock` while it writes.

    Attributes:
        directory: The folder's directory.
        removed: How many leftover temporary files opening it removed.
        kept: The leftover temporary files it left in place, since ``cur/`` holds a file of
            the same name (:func:`clean_temporary_files`).
    """

    def __init__(self, vault: Vault, folder: VaultFolder) -> None:
        """Get a folder's directory ready for writing.

        Args:
            vault: The vault.
            folder: The folder, from :func:`vault_folder`.

        Raises:
            VaultGone: If the vault's directory or its marker is gone.
            VaultError: If a level of the folder's directory is a symbolic link, or a file; or
                the account's directory has been renamed in letter case.
            OSError: If a directory can't be made or read.
        """
        _check_account_directory(vault, folder.account)
        self._open(vault, vault.folder_directory(folder))

    def _open(self, vault: Vault, directory: Path) -> None:
        """Get a Maildir's directories ready, and note the files in its ``cur/``.

        Args:
            vault: The vault.
            directory: The Maildir, inside the vault.

        Raises:
            VaultGone: If the vault's directory or its marker is gone.
            VaultError: If a level of the directory is a symbolic link, or a file.
            OSError: If a directory can't be made or read.
        """
        self.directory = directory
        self._cur = self.directory / "cur"
        self._tmp = self.directory / "tmp"
        for name in ("cur", "new", "tmp"):
            # The levels found aren't flushed here, unlike the vault bin's (#215): that would be
            # four flushes or more for each folder an archive writes to, for a loss no one has
            # seen, of files whose mail a server still holds.
            _make_directories(self.directory / name, vault.root)
        self.removed, self.kept = clean_temporary_files(self._tmp, self._cur)
        self._names: dict[str, str] = {}
        for entry in os.scandir(self._cur):
            # Only plain files are messages, as doctor and rebuild-index see it too.
            if not entry.is_file(follow_symlinks=False):
                continue
            parsed = parse_file_name(entry.name)
            if parsed is not None:
                self._names.setdefault(parsed.base, entry.name)
        self._unsynced = False

    def files(self) -> dict[str, str]:
        """List the message files in ``cur/``, as noted when it opened and written since.

        Returns:
            Each file's name, by what stays the same when its flags change
            (:attr:`FileName.base`).
        """
        return dict(self._names)

    def existing(self, base: str) -> str | None:
        """Find a message's file in ``cur/``, under any flags.

        Args:
            base: Its :attr:`FileName.base`, such as ``1700000001-5``.

        Returns:
            The file's name, or None.
        """
        return self._names.get(base)

    def read(self, name: str) -> bytes:
        """Read a file in ``cur/``.

        Args:
            name: Its name.

        Returns:
            Its bytes.

        Raises:
            OSError: If it can't be read.
        """
        return read_file(self._cur / name)

    def accept(self, name: str, data: bytes) -> Written:
        """Take a file already in ``cur/`` as a message's copy, as read with :meth:`read`.

        Its name may not be on disk yet, if a crash came between its link and the flush of
        ``cur/``, so the next :meth:`sync` flushes ``cur/`` again.

        Args:
            name: Its name.
            data: Its bytes.

        Returns:
            The file, as not new.
        """
        self._unsynced = True
        return Written(name, hashlib.sha256(data).hexdigest(), len(data), new=False)

    def write(self, name: str, data: bytes, sha256: str) -> Written:
        """Put a message in ``cur/``, unless it is there already.

        If ``cur/`` already has a file for the message (the same ``<uidvalidity>-<uid>``, under
        any flags) it is left as it is, provided it holds the same bytes. Otherwise the bytes go
        to a new file in ``tmp/``, kept out of the system's cache and flushed to disk, which is
        then linked into ``cur/`` under ``name``. Call :meth:`sync` and :meth:`verify` before
        relying on the file.

        Args:
            name: The file's name, from :func:`message_file_name` or :func:`local_file_name`.
            data: The message's bytes, exactly as fetched.
            sha256: Their sha256, in lowercase hex.

        Returns:
            The file.

        Raises:
            ValueError: If ``name`` isn't a vault file name.
            WriteConflict: If a file for the message is there, with different bytes.
            OSError: If the file can't be written.
        """
        parsed = parse_file_name(name)
        if parsed is None:
            raise ValueError(f"not a vault file name: {name!r}")
        existing = self._names.get(parsed.base)
        if existing is not None:
            return self._already(existing, sha256, len(data))
        temp = self._tmp / f"{secrets.token_hex(8)}-{name}"
        left = True
        try:
            descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            _uncached(descriptor)
            with os.fdopen(descriptor, "wb") as file:
                file.write(data)
                file.flush()
                full_fsync(file.fileno())
                _drop_cached(file.fileno())
                # Placed, and its tmp/ name gone, before it closes: on macOS a small file that
                # is renamed, or loses its first name, once closed has its pages cached again,
                # and verify() would read those rather than the disk (as disk images of HFS+,
                # exFAT, FAT32 and APFS showed).
                placed = _place(temp, self._cur / name)
                temp.unlink(missing_ok=True)
                left = False
        finally:
            if left:
                temp.unlink(missing_ok=True)
        if not placed:
            return self._already(name, sha256, len(data))
        self._names[parsed.base] = name
        self._unsynced = True
        return Written(name, sha256, len(data), new=True)

    def sync(self) -> None:
        """Flush ``cur/`` to disk, so the names written or relied on since the last call last."""
        if self._unsynced:
            fsync_directory(self._cur)
            self._unsynced = False

    def verify(self, written: Written) -> None:
        """Re-read a file from disk, and check that it holds the bytes it was meant to.

        The file was written out of the system's cache, or dropped from it once flushed, where
        the system allows that, so the re-read comes from the disk rather than from memory.

        Args:
            written: The file, from :meth:`write`.

        Raises:
            VerificationError: If its sha256 differs. The file is left where it is.
            OSError: If it can't be read.
        """
        found = sha256_file(self._cur / written.name)
        if found != written.sha256:
            raise VerificationError(
                f"{written.name} reads back with sha256 {found}, not the {written.sha256} of "
                "the bytes that were fetched; the file is left as it is"
            )

    def _already(self, name: str, sha256: str, size: int) -> Written:
        """Accept a file already in ``cur/``, if it holds the same bytes.

        Its name may not be on disk yet, if a crash came between its link and the flush of
        ``cur/``, so the next :meth:`sync` flushes ``cur/`` again. It is hashed through the one
        descriptor that found it a plain file, so nothing put there after a look by name, such
        as a FIFO, is read or waited on (#215).

        Args:
            name: Its name.
            sha256: The sha256 it should have.
            size: The length it should have.

        Returns:
            The file, as not new.

        Raises:
            WriteConflict: If it holds different bytes, or isn't a plain file.
            OSError: If it can't be read.
        """
        try:
            found = sha256_file(self._cur / name)
        except NotRegularFile:
            raise WriteConflict(
                f"{name} is in the vault, but isn't a plain file; it is left as it is"
            ) from None
        if found != sha256:
            raise WriteConflict(
                f"{name} is already in the vault, holding different bytes; it is left as it is"
            )
        self._unsynced = True
        return Written(name, sha256, size, new=False)


class LocalWriter(FolderWriter):
    """Writes messages into a local mailbox: a Maildir under ``Local/``, for mail that exists
    only on this machine, such as an import's ``Local/Imported/<source>/`` (D2, #17).

    It writes as :class:`FolderWriter` does, to ``tmp/`` and then into ``cur/``, never replacing
    a file, with :func:`local_file_name`'s ``L<hash>`` names: the same bytes, the same name. A
    leftover in ``tmp/`` is removed as there, since what it could hold is still in its source.
    The caller holds :func:`vault_lock` while it writes.
    """

    def __init__(self, vault: Vault, *levels: str) -> None:
        """Get a local mailbox's directory ready for writing.

        Args:
            vault: The vault.
            *levels: Its directory's levels below ``Local/``, such as ``"Imported"`` and an
                import source's directory, each a single name.

        Raises:
            ValueError: If no level is given, or one isn't a single name.
            VaultGone: If the vault's directory or its marker is gone.
            VaultError: If a level of the directory is a symbolic link, or a file.
            OSError: If a directory can't be made or read.
        """
        if not levels or any(
            level in ("", ".", "..") or "/" in level or "\0" in level for level in levels
        ):
            raise ValueError(f"not a local mailbox's levels: {levels!r}")
        self._open(vault, vault.root / LOCAL / Path(*levels))


# --- Renaming for flags (D2) ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Renamed:
    """A vault file whose name now matches its message's flags (:func:`rename_for_flags`).

    Attributes:
        message_row: The ``messages`` row it belongs to.
        was: The name the row recorded before.
        now: The name it records now, which is the name on disk.
        renamed: Whether a file was renamed. False when the name already matched, or when the
            row was only brought back in step with a name a crash had left on disk.
    """

    message_row: int
    was: str
    now: str
    renamed: bool


def rename_for_flags(
    vault: Vault, vault_db: sqlite3.Connection, message_row: int, flags: Iterable[str]
) -> Renamed | None:
    """Rename one vault file so its Maildir letters match a message's flags (D2).

    This is the only place a vault file is renamed, whether the flags changed in the TUI or a
    sync found a change made elsewhere, such as in webmail (#9). The bytes are never touched:
    only the name's ``:2,<FLAGS>`` part changes, so the file's sha256 stays what ``vault.db``
    records.

    **Which file.** The row's own, and only that one. A file that holds the same bytes for
    several copies keeps the flags of the folder it was first archived from, so a flag change
    on another copy renames nothing (D2, "Copies with the same bytes"): the caller finds the
    row whose folder, UIDVALIDITY and UID are the message's.

    **Atomically, and recorded in the same step.** The rename is one ``os.rename`` within
    ``cur/``, inside the transaction that records the new name, and it goes ahead only once the
    new name is checked to be free, under :func:`vault_lock`, which the caller holds: so it
    never replaces a file, and no file is ever deleted (D9, invariant 5). A crash between the
    rename and the commit leaves the file under its new name and the row under the old one; the
    next call repairs that, by recording the name it finds for the row's own message.

    Args:
        vault: The vault.
        vault_db: ``vault.db``, with the caller holding the vault's lock.
        message_row: The file's row in ``messages``.
        flags: The message's IMAP flags now. Only the ones with a Maildir letter count
            (:func:`flag_letters`).

    Returns:
        What it did, or None when there is no such row, the row's file is recorded missing, or
        it has an ``L<hash>`` name that no server's flags govern.

    Raises:
        VaultGone: If the vault's directory or its marker is gone.
        VaultError: If the row's file isn't there, or the name it needs is taken.
        OSError: If the file can't be renamed.
        sqlite3.Error: If ``vault.db`` can't be written.
    """
    found = vault_db.execute(
        "SELECT m.account, f.path, m.file_name, m.missing_since FROM messages m "
        "JOIN folders f ON f.id = m.folder_id WHERE m.id = ?",
        (message_row,),
    ).fetchone()
    if found is None:
        return None
    account, folder_path, file_name, missing_since = found
    if missing_since is not None:
        return None
    parsed = parse_file_name(file_name)
    if parsed is None:
        return None
    check_vault_present(vault.root)
    cur = vault.maildir.joinpath(account, *folder_path.split("/"), "cur")
    wanted = f"{parsed.base}{SEPARATOR}2,{flag_letters(flags)}.eml"
    # A crash can have left the file under a name the row doesn't record yet; the row's own
    # message is the one whose base matches, so that name is what to rename, or to record.
    on_disk = file_name if (cur / file_name).is_file() else _named(cur, parsed.base)
    if on_disk is None:
        raise VaultError(
            f"{cur / file_name} isn't there, so its flags weren't written to its name; "
            "mail-archive doctor says what the vault holds"
        )
    if on_disk == wanted:
        if on_disk == file_name:
            return Renamed(message_row, file_name, wanted, renamed=False)
        _record_file_name(vault_db, message_row, file_name, wanted)
        return Renamed(message_row, file_name, wanted, renamed=False)
    with transaction(vault_db):
        _record_file_name(vault_db, message_row, file_name, wanted, started=True)
        if os.path.lexists(cur / wanted):
            raise VaultError(
                f"{cur / wanted} is taken, so {on_disk} wasn't renamed; mail-archive doctor "
                "says what the vault holds"
            )
        os.rename(cur / on_disk, cur / wanted)
    fsync_directory(cur)
    logger.info("Renamed a vault file for its flags: %s is now %s", on_disk, wanted)
    return Renamed(message_row, file_name, wanted, renamed=True)


def _named(cur: Path, base: str) -> str | None:
    """Find the file in ``cur/`` that a message's name base belongs to, under any flags.

    Args:
        cur: The folder's ``cur/``.
        base: The name's :attr:`FileName.base`, such as ``1700000001-5``.

    Returns:
        The file's name, or None when no plain file there has that base.

    Raises:
        OSError: If ``cur/`` can't be read, other than not being there.
    """
    try:
        entries = list(os.scandir(cur))
    except FileNotFoundError, NotADirectoryError:
        return None
    for entry in entries:
        if not entry.is_file(follow_symlinks=False):
            continue
        parsed = parse_file_name(entry.name)
        if parsed is not None and parsed.base == base:
            return entry.name
    return None


def _record_file_name(
    vault_db: sqlite3.Connection, message_row: int, was: str, now: str, *, started: bool = False
) -> None:
    """Record a vault file's new name, failing rather than write it to the wrong row.

    Args:
        vault_db: ``vault.db``.
        message_row: The row.
        was: The name it records now, which must still be there.
        now: The name to record.
        started: Whether a transaction is open already.

    Raises:
        VaultError: If the row no longer records ``was``.
        sqlite3.Error: If it can't be written.
    """
    with nullcontext() if started else transaction(vault_db):
        cursor = vault_db.execute(
            "UPDATE messages SET file_name = ? WHERE id = ? AND file_name = ?",
            (now, message_row, was),
        )
        if cursor.rowcount != 1:
            raise VaultError(
                f"vault.db no longer records {was!r} for message {message_row}, so its name "
                "was left as it is"
            )


# --- Scanning the files -----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Found:
    """A file under ``Maildir/``, as :func:`_scan` classifies it.

    Attributes:
        kind: ``"message"``, a vault file name in a folder's ``cur/``; ``"temporary"``, in a
            folder's ``tmp/``; or ``"other"``, anything else.
        path: The file.
        relative: Its path under the vault's directory, with ``/`` between levels.
        account: The account directory it is in, for a message.
        components: Its folder's directory names, under the account's, for a message.
        name: Its file name, read, for a message.
    """

    kind: str
    path: Path
    relative: str
    account: str | None = None
    components: tuple[str, ...] = ()
    name: FileName | None = None


@dataclass(frozen=True, slots=True)
class _Unlisted:
    """A directory under ``Maildir/`` that :func:`_scan` couldn't list, so nothing below it was
    seen (#218).

    Attributes:
        kind: ``"maildir"``, ``Maildir/`` itself; ``"folder"``, an account's directory or a
            folder's, which hides that folder's files and its subfolders'; ``"cur"``, a folder's
            ``cur/``, which hides that folder's files alone; or ``"other"``, anything else, as
            ``new/``, ``tmp/`` or a directory the vault doesn't make, which hides none of the
            files ``vault.db`` records.
        relative: Its path under the vault's directory, with ``/`` between levels.
        error: Why it couldn't be listed.
        account: The account id, for an account's directory, a folder's, or one of a folder's
            ``cur/``, ``new/`` and ``tmp/``.
        components: The folder's directory names, under the account's: none for the account's
            own directory.
    """

    kind: str
    relative: str
    error: OSError
    account: str = ""
    components: tuple[str, ...] = ()


@dataclass(slots=True)
class _Scan:
    """What :func:`_scan` found under ``Maildir/``.

    Attributes:
        files: Every file, in name order, hidden ones left out.
        directories: Every folder directory: what its names, under the account's directory,
            decode to, by account and those names.
        unlisted: Every directory it couldn't list, in the order it met them.
    """

    files: list[_Found] = field(default_factory=list)
    directories: dict[tuple[str, tuple[str, ...]], tuple[str, ...]] = field(default_factory=dict)
    unlisted: list[_Unlisted] = field(default_factory=list)


def _scan(vault: Vault) -> _Scan:
    """Walk ``Maildir/`` and classify everything in it, leaving out hidden files.

    Hidden files and directories, whose names start with ``.``, are not messages in Maildir,
    and macOS makes some of its own, such as ``.DS_Store``, and ``._`` files on exFAT. A
    symbolic link is never followed: it isn't the vault's, as the writer never writes through
    one. A directory it can't list, as one this user may not read, is noted with why, and the
    walk goes on past it (#218): nothing below it is seen, so its files can't be told missing.

    Args:
        vault: The vault.

    Returns:
        What it found.
    """
    scan = _Scan()
    if vault.maildir.is_symlink():
        scan.files.append(_Found("other", vault.maildir, MAILDIR))
        return scan
    try:
        entries = _listing(vault.maildir)
    except FileNotFoundError:
        return scan
    except OSError as error:
        scan.unlisted.append(_Unlisted("maildir", MAILDIR, error))
        return scan
    for entry in entries:
        if entry.name.startswith("."):
            continue
        path = Path(entry.path)
        if entry.is_dir(follow_symlinks=False) and _ACCOUNT_ID.fullmatch(entry.name):
            _scan_folder(vault, scan, entry.name, path, (), ())
        else:
            _others(vault, scan, path)
    return scan


def _listing(directory: Path) -> list[os.DirEntry[str]]:
    """List a directory in name order, closing it whatever happens.

    Raises:
        OSError: If it can't be listed.
    """
    with os.scandir(directory) as found:
        return sorted(found, key=lambda entry: entry.name)


def _scan_folder(
    vault: Vault,
    scan: _Scan,
    account: str,
    directory: Path,
    components: tuple[str, ...],
    segments: tuple[str, ...],
) -> None:
    """Walk an account's directory, or a folder's, and what is below it.

    Args:
        vault: The vault.
        scan: Where to note what it finds.
        account: The account id.
        directory: The directory.
        components: Its folder's directory names, under the account's; none for the account's.
        segments: What they decode to.
    """
    try:
        entries = _listing(directory)
    except OSError as error:
        relative = directory.relative_to(vault.root).as_posix()
        scan.unlisted.append(_Unlisted("folder", relative, error, account, components))
        return
    for entry in entries:
        if entry.name.startswith("."):
            continue
        path = Path(entry.path)
        if not entry.is_dir(follow_symlinks=False):
            _others(vault, scan, path)
        elif components and entry.name in _MAILDIR_SUBDIRECTORIES:
            _scan_maildir(vault, scan, account, path, components)
        else:
            try:
                segment = decode_segment(entry.name)
            except ValueError:
                _others(vault, scan, path)
                continue
            below = (*components, entry.name)
            scan.directories[(account, below)] = (*segments, segment)
            _scan_folder(vault, scan, account, path, below, (*segments, segment))


def _scan_maildir(
    vault: Vault,
    scan: _Scan,
    account: str,
    directory: Path,
    components: tuple[str, ...],
) -> None:
    """Classify the files in a folder's ``cur/``, ``new/`` or ``tmp/``, and anything below it
    as ``"other"``.

    Args:
        vault: The vault.
        scan: Where to note what it finds.
        account: The account id.
        directory: The ``cur/``, ``new/`` or ``tmp/``.
        components: The folder's directory names.
    """
    try:
        entries = _listing(directory)
    except OSError as error:
        kind = "cur" if directory.name == "cur" else "other"  # new/ and tmp/ hold no record's.
        relative = directory.relative_to(vault.root).as_posix()
        scan.unlisted.append(_Unlisted(kind, relative, error, account, components))
        return
    for entry in entries:
        if entry.name.startswith("."):
            continue
        path = Path(entry.path)
        relative = path.relative_to(vault.root).as_posix()
        if not entry.is_file(follow_symlinks=False):
            _others(vault, scan, path)
        elif directory.name == "tmp":
            scan.files.append(_Found("temporary", path, relative))
        elif directory.name == "cur" and (name := parse_file_name(entry.name)) is not None:
            scan.files.append(_Found("message", path, relative, account, components, name))
        else:
            scan.files.append(_Found("other", path, relative))


def _others(vault: Vault, scan: _Scan, path: Path) -> None:
    """Note a file, or every file below a directory, as not the vault's: each as ``"other"``,
    leaving out hidden ones; and each directory below it that can't be listed.

    Args:
        vault: The vault.
        scan: Where to note what it finds.
        path: The file or directory.
    """
    if not path.is_dir() or path.is_symlink():
        scan.files.append(_Found("other", path, path.relative_to(vault.root).as_posix()))
        return
    unlisted: list[OSError] = []
    for top, directories, files in os.walk(path, onerror=unlisted.append):
        directories[:] = sorted(name for name in directories if not name.startswith("."))
        for name in sorted(files):
            if not name.startswith("."):
                file = Path(top) / name
                scan.files.append(_Found("other", file, file.relative_to(vault.root).as_posix()))
    for error in unlisted:  # os.walk() names the directory it couldn't list.
        where = path if error.filename is None else Path(os.fsdecode(error.filename))
        scan.unlisted.append(_Unlisted("other", where.relative_to(vault.root).as_posix(), error))


def _nfd(text: str) -> str:
    """Compare names as a disk that rewrites them decomposed does: HFS+, exFAT and FAT32.

    Args:
        text: A name or a path.

    Returns:
        Its NFD form.
    """
    return unicodedata.normalize("NFD", text)


@dataclass(frozen=True, slots=True)
class _FolderRow:
    """A row of ``vault.db``'s folders.

    Attributes:
        id: Its id.
        account: Its account.
        parent_id: The level above's row, or None at the top.
        segments: The folder name's levels.
        path: Its directory under ``Maildir/<account>/``, as recorded.
    """

    id: int
    account: str
    parent_id: int | None
    segments: tuple[str, ...]
    path: str

    @property
    def component(self) -> str:
        """The last level's directory name."""
        return self.path.rpartition("/")[2]


def _folder_rows(connection: sqlite3.Connection) -> list[_FolderRow]:
    """Read every folder row.

    Args:
        connection: ``vault.db``.

    Returns:
        The rows, by id.
    """
    return [
        _FolderRow(row_id, account, parent_id, tuple(json.loads(segments)), path)
        for row_id, account, parent_id, segments, path in connection.execute(
            "SELECT id, account, parent_id, segments, path FROM folders ORDER BY id"
        )
    ]


@dataclass(slots=True)
class _Matching:
    """Which folder row each folder directory on disk stands for.

    Attributes:
        rows: Each matched directory's row, by account and its names under the account's.
        renamed: The directory name the disk gives a matched row's last level, where it
            differs from the recorded one beyond Unicode normalization, by row id.
    """

    rows: dict[tuple[str, tuple[str, ...]], _FolderRow] = field(default_factory=dict)
    renamed: dict[int, str] = field(default_factory=dict)


#: Makes a folder row for a directory that none stands for, for rebuild-index: given the
#: account, the parent row, the directory's names and what they decode to.
_AddFolder = Callable[[str, _FolderRow | None, tuple[str, ...], tuple[str, ...]], _FolderRow | None]


def _match_folders(
    rows: list[_FolderRow], scan: _Scan, *, add: _AddFolder | None = None
) -> _Matching:
    """Match the folder directories on disk to ``vault.db``'s folders, level by level.

    A directory stands for its parent's child row with:

    1. the same directory name, exactly;
    2. failing that, the same name once both are decomposed, as HFS+, exFAT and FAT32 list a
       composed name decomposed;
    3. failing that, a name a case- and normalization-insensitive disk takes for this one, if
       the row's own spelling isn't on disk beside it: a directory renamed only in case, or by
       a format character HFS+ ignores.

    A row stands for one directory at most, so of two directories that a case-sensitive disk
    keeps apart, the one spelled as recorded is the folder's. With ``add``, a directory no row
    stands for gets one, names that no disk can have rewritten (ASCII) first.

    Args:
        rows: The folder rows; rows that ``add`` makes join it.
        scan: What is on disk.
        add: Makes a row for a directory that none stands for, or returns None.

    Returns:
        The matching.
    """
    children: dict[tuple[str, int | None], list[_FolderRow]] = defaultdict(list)
    for row in rows:
        children[(row.account, row.parent_id)].append(row)
    on_disk: dict[tuple[str, tuple[str, ...]], list[tuple[str, ...]]] = defaultdict(list)
    for account, components in scan.directories:
        on_disk[(account, components[:-1])].append(components)
    matching = _Matching()
    taken: set[int] = set()

    def walk(account: str, parent: _FolderRow | None, components: tuple[str, ...]) -> None:
        here = sorted(
            on_disk.get((account, components), []),
            key=lambda entry: (not entry[-1].isascii(), entry[-1]),
        )
        kids = children[(account, None if parent is None else parent.id)]
        names = {entry[-1] for entry in here}
        decomposed = {_nfd(entry[-1]) for entry in here}
        chosen: dict[tuple[str, ...], _FolderRow] = {}

        def claim(entry: tuple[str, ...], row: _FolderRow | None) -> None:
            if row is not None and entry not in chosen and row.id not in taken:
                taken.add(row.id)
                chosen[entry] = row

        exact = {row.component: row for row in kids}
        for entry in here:
            claim(entry, exact.get(entry[-1]))
        by_nfd = {_nfd(row.component): row for row in kids if row.component not in names}
        for entry in here:
            claim(entry, by_nfd.get(_nfd(entry[-1])))
        folded = {
            fold_key(row.component): row for row in kids if _nfd(row.component) not in decomposed
        }
        for entry in here:
            claim(entry, folded.get(fold_key(entry[-1])))
        if add is not None:
            for entry in here:
                if entry not in chosen:
                    row = add(account, parent, entry, scan.directories[(account, entry)])
                    if row is not None:
                        kids.append(row)
                        claim(entry, row)
        for entry in here:
            row = chosen.get(entry)
            if row is None:
                continue  # Not the vault's, nor anything below it.
            matching.rows[(account, entry)] = row
            if _nfd(row.component) != _nfd(entry[-1]):
                matching.renamed[row.id] = entry[-1]
            walk(account, row, entry)

    for account in sorted({account for account, _ in scan.directories}):
        walk(account, None, ())
    return matching


@dataclass(frozen=True, slots=True)
class Checked:
    """Progress through re-hashing the vault's files.

    Attributes:
        done: Files hashed so far.
        total: Files to hash.
    """

    done: int
    total: int


# --- doctor -----------------------------------------------------------------------------------


@dataclass(slots=True)
class DoctorReport:
    """What :func:`doctor` found. Paths are under the vault's directory, and untrusted (D20).

    Attributes:
        files: Message files hashed.
        bytes: Their total size.
        missing: Files ``vault.db`` records that aren't on disk.
        changed: Files whose bytes no longer match the sha256 ``vault.db`` records.
        orphans: Files under ``Maildir/`` that ``vault.db`` doesn't record.
        renamed: Folder directories renamed on disk, in letter case or by a character a disk
            ignores, from what ``vault.db`` records: each as recorded, then as on disk.
            ``rebuild-index`` records the new name.
        temporary: Files that interrupted writes left in a folder's ``tmp/``. They are harmless,
            and the next archive of that folder removes them, unless ``cur/`` holds a file of
            the same name.
        unreadable: Directories it couldn't list, and files it couldn't read, by path: each
            with the system's reason, and how many files ``vault.db`` records under it, none for
            a file. Those files can't be told missing or changed, so they are neither checked
            nor counted as missing (#218).
    """

    files: int = 0
    bytes: int = 0
    missing: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    orphans: list[str] = field(default_factory=list)
    renamed: list[tuple[str, str]] = field(default_factory=list)
    temporary: list[str] = field(default_factory=list)
    unreadable: list[tuple[str, str, int]] = field(default_factory=list)

    @property
    def problems(self) -> int:
        """How many missing, changed, orphan and unreadable files, and renamed and unreadable
        directories, there are."""
        return (
            len(self.missing)
            + len(self.changed)
            + len(self.orphans)
            + len(self.renamed)
            + len(self.unreadable)
        )


def doctor(
    vault: Vault,
    connection: sqlite3.Connection,
    *,
    progress: Callable[[Checked], object] | None = None,
) -> DoctorReport:
    """Re-hash every vault file against ``vault.db``, and find what's missing, changed or stray.

    Each folder directory on disk is matched to its row as :func:`rebuild_index` matches it,
    so a disk that lists names decomposed, as HFS+, exFAT and FAT32 do, finds nothing wrong.
    It reads ``Maildir/`` alone: the vault bin, ``.bin/``, is
    :func:`mail_archive.core.bin.check`'s, which ``doctor`` reports apart (#33). It only reads:
    nothing in the vault changes. The caller holds :func:`vault_lock`, so that
    an archive under way can't make a file look stray before its row is written.

    A directory it can't list, or a file it can't read, as one this user may not read, is noted
    with why, and the check goes on (#218). The files ``vault.db`` records under a directory it
    couldn't list are counted with it: they can't be told missing, so they never are.

    Args:
        vault: The vault.
        connection: ``vault.db``.
        progress: Called after each file is hashed, or found unreadable.

    Returns:
        What it found.
    """
    scan = _scan(vault)
    rows = _folder_rows(connection)
    matching = _match_folders(rows, scan)
    by_id = {row.id: row for row in rows}
    report = DoctorReport()
    for row_id, name in sorted(matching.renamed.items()):
        row = by_id[row_id]
        parent = row.path.rpartition("/")[0]
        on_disk = f"{parent}/{name}" if parent else name
        report.renamed.append(
            (f"{MAILDIR}/{row.account}/{row.path}", f"{MAILDIR}/{row.account}/{on_disk}")
        )
    recorded = {
        (folder_id, file_name): sha256
        for folder_id, file_name, sha256 in connection.execute(
            "SELECT folder_id, file_name, sha256 FROM messages"
        )
    }
    keyed = [(entry, _file_key(matching, entry)) for entry in scan.files]
    hashable = sum(1 for _, key in keyed if key in recorded)
    seen: set[tuple[int, str]] = set()
    done = 0
    for entry, key in keyed:
        if entry.kind == "temporary":
            report.temporary.append(entry.relative)
        elif key is None or key not in recorded:
            report.orphans.append(entry.relative)
        else:
            seen.add(key)  # On the disk, whether or not it can be read: never missing.
            done += 1
            try:
                size = entry.path.stat().st_size
                digest = sha256_file(entry.path)
            except OSError as error:
                report.unreadable.append((entry.relative, error.strerror or str(error), 0))
            else:
                report.files += 1
                report.bytes += size
                if digest != recorded[key]:
                    report.changed.append(entry.relative)
            if progress is not None:
                progress(Checked(done, hashable))
    hidden = _hidden(rows, matching, scan)
    unchecked: Counter[str] = Counter()
    for folder_id, account, path, file_name in connection.execute(
        "SELECT m.folder_id, m.account, f.path, m.file_name FROM messages m "
        "JOIN folders f ON f.id = m.folder_id"
    ):
        if (folder_id, file_name) in seen:
            continue
        if folder_id in hidden:
            unchecked[hidden[folder_id]] += 1
        else:
            report.missing.append(f"{MAILDIR}/{account}/{path}/cur/{file_name}")
    report.missing.sort()
    for unlisted in scan.unlisted:
        why = unlisted.error.strerror or str(unlisted.error)
        report.unreadable.append((unlisted.relative, why, unchecked[unlisted.relative]))
    report.unreadable.sort()
    return report


def _hidden(rows: list[_FolderRow], matching: _Matching, scan: _Scan) -> dict[int, str]:
    """Find the folders whose files a directory that :func:`_scan` couldn't list hides (#218).

    A folder's files are hidden by its directory's ``cur/``, by its directory, by a folder's
    above it, by its account's or by ``Maildir/``: by whichever of those couldn't be listed, as
    nothing below one that couldn't be is seen. Its directory is the one :func:`_match_folders`
    matched it to; a folder whose directory wasn't found, below a directory that was listed,
    isn't hidden, so its files are missing.

    Args:
        rows: The folder rows.
        matching: Which directory each row was matched to.
        scan: What is on disk, and what couldn't be listed.

    Returns:
        The path of the directory that hides each such folder's files, by its row's id.
    """
    maildir = next((each.relative for each in scan.unlisted if each.kind == "maildir"), None)
    unlisted = {
        (each.kind, each.account, each.components): each.relative
        for each in scan.unlisted
        if each.kind in ("folder", "cur")
    }
    places = {row.id: place for place, row in matching.rows.items()}
    by_id = {row.id: row for row in rows}
    within: dict[int, str | None] = {}

    def hides(row: _FolderRow) -> str | None:
        """Find the directory that hides everything in the row's directory, if one does."""
        if row.id not in within:
            within[row.id] = None  # Rows that loop, as only a hand-edited vault.db's could.
            place = places.get(row.id)
            if place is not None:  # Its directory was seen, so each one above it was listed.
                within[row.id] = unlisted.get(("folder", *place))
            elif row.parent_id is None:
                within[row.id] = unlisted.get(("folder", row.account, ())) or maildir
            elif (parent := by_id.get(row.parent_id)) is not None:
                within[row.id] = hides(parent)
        return within[row.id]

    hidden = {}
    for row in rows:
        place = places.get(row.id)
        found = hides(row) or (None if place is None else unlisted.get(("cur", *place)))
        if found is not None:
            hidden[row.id] = found
    return hidden


def _file_key(matching: _Matching, entry: _Found) -> tuple[int, str] | None:
    """Key a message file as ``vault.db`` records it: its folder's row, and its name.

    Args:
        matching: Which row each folder directory stands for.
        entry: The file.

    Returns:
        The row's id and the file's name, or None if it isn't a message in a folder the
        vault knows.
    """
    if entry.kind != "message" or entry.account is None:
        return None
    row = matching.rows.get((entry.account, entry.components))
    return None if row is None else (row.id, entry.path.name)


# --- rebuild-index ----------------------------------------------------------------------------


@dataclass(slots=True)
class RebuildReport:
    """What :func:`rebuild_index` did. Paths are under the vault's directory, and untrusted.

    Attributes:
        files: Message files indexed.
        added: Rows added, for files ``vault.db`` didn't record.
        updated: Rows that now say something new about their file: its name or place, or
            that it is back.
        changed: Files whose bytes no longer match the sha256 recorded. Their rows keep it,
            as the record of the bytes the server sent.
        missing: Files recorded but not on disk. Their rows are kept, marked missing.
        found: Files marked missing before, that are back.
        moved: Files found in another folder from the one their rows record, with the same
            bytes and name, whose rows follow them: each as recorded, then as found.
        renamed: Folder directories renamed on disk in letter case or by a character a disk
            ignores, whose rows follow them: each as recorded, then as on disk.
        skipped: Files left out: they aren't vault files, or their place is taken.
    """

    files: int = 0
    added: int = 0
    updated: int = 0
    changed: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    found: list[str] = field(default_factory=list)
    moved: list[tuple[str, str]] = field(default_factory=list)
    renamed: list[tuple[str, str]] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    @property
    def problems(self) -> int:
        """How many files it left out, found changed, or found missing."""
        return len(self.skipped) + len(self.changed) + len(self.missing)


@dataclass(frozen=True, slots=True)
class _Derived:
    """What a file's name, place and bytes say about it.

    Attributes:
        found: The file.
        folder_id: Its folder's row.
        sha256: Its bytes' sha256.
        size: Their length.
        message_id: Its Message-ID, normalized.
        archived_at: When it was written, by its modification time.
    """

    found: _Found
    folder_id: int
    sha256: str
    size: int
    message_id: str | None
    archived_at: int


@dataclass(frozen=True, slots=True)
class _MessageRow:
    """A row of ``vault.db``'s messages, as rebuild-index weighs it."""

    id: int
    account: str
    folder_id: int
    file_name: str
    sha256: str
    message_id: str | None
    identity: str | None
    gm_msgid: int | None
    rfc822_size: int | None
    missing_since: int | None

    @property
    def base(self) -> str | None:
        """What stays the same in its file's name when the flags change."""
        parsed = parse_file_name(self.file_name)
        return None if parsed is None else parsed.base


def rebuild_index(
    vault: Vault,
    connection: sqlite3.Connection,
    *,
    progress: Callable[[Checked], object] | None = None,
    clock: Callable[[], datetime] = _now,
) -> RebuildReport:
    """Rebuild ``vault.db``'s folder and message rows from the files, losing no record.

    Each folder directory is matched to its row as :func:`doctor` matches it; a directory
    renamed in letter case, or by a character a disk ignores, keeps its row, which records the
    new name. From each file in a folder's ``cur/`` it re-derives the account, the folder,
    UIDVALIDITY, UID, the sha256, the size and the Message-ID. What it can't re-derive it
    keeps from the file's row: when it was archived, when its server copy went, X-GM-MSGID,
    X-GM-THRID (#157), RFC822.SIZE, INTERNALDATE and Gmail labels, and the folder's name as
    the server spells it. A file without a row gets one, which takes its modification time as
    when it was archived and leaves the rest unknown; an archive later fills that in from the
    header cache, while it has a row of the message.

    No row is ever deleted, and no record of what the server sent is replaced:

    - a file whose bytes changed keeps the sha256 of the bytes the server sent, so
      :func:`doctor` still reports it;
    - a row whose file isn't there is kept, marked missing, until the file is back;
    - a file found in another folder, with the same bytes and name as one missing, takes that
      row along, with all it records.

    The files themselves are never touched, and the job journal is left alone. The vault bin's
    entries are :func:`mail_archive.core.bin.record_again`'s, which ``rebuild-index`` runs after
    it (#130). The caller holds :func:`vault_lock`.

    A directory under ``Maildir/`` that can't be listed stops it before anything changes, as
    it always has: what is under it can't be told missing, and a row marked missing is no copy,
    so the next archive would fetch the message again (#218).

    Args:
        vault: The vault, opened with ``rebuilding=True`` if ``vault.db`` was lost.
        connection: ``vault.db``.
        progress: Called after each file is hashed.
        clock: Tells the time, for when a row was found missing.

    Returns:
        What it did.

    Raises:
        OSError: If a directory or file can't be read: the first directory that couldn't be
            listed, or the file.
    """
    report = RebuildReport()
    scan = _scan(vault)
    if scan.unlisted:
        raise scan.unlisted[0].error
    messages = [entry for entry in scan.files if entry.kind == "message"]
    report.skipped = [entry.relative for entry in scan.files if entry.kind == "other"]
    hashed: list[tuple[_Found, str, int, str | None, int]] = []
    for done, entry in enumerate(messages, start=1):
        data = read_file(entry.path)
        modified = int(entry.path.stat(follow_symlinks=False).st_mtime)
        digest = hashlib.sha256(data).hexdigest()
        hashed.append((entry, digest, len(data), message_id_of(data), modified))
        if progress is not None:
            progress(Checked(done, len(messages)))
    now = int(clock().timestamp())
    with transaction(connection):
        rows = _folder_rows(connection)
        matching = _match_folders(rows, scan, add=_folder_adder(connection, rows))
        _follow_renames(connection, rows, matching, report)
        derived = []
        for entry, *rest in hashed:
            row = (
                None
                if entry.account is None
                else matching.rows.get((entry.account, entry.components))
            )
            if row is None:
                report.skipped.append(entry.relative)  # Another directory stands for its folder.
            else:
                derived.append(_Derived(entry, row.id, *rest))
        kept = _rebuild_messages(connection, derived, report)
        for row_id, account, path, file_name, missing_since in connection.execute(
            "SELECT m.id, m.account, f.path, m.file_name, m.missing_since FROM messages m "
            "JOIN folders f ON f.id = m.folder_id"
        ).fetchall():
            if row_id in kept:
                continue
            if missing_since is None:
                connection.execute(
                    "UPDATE messages SET missing_since = ? WHERE id = ?", (now, row_id)
                )
            report.missing.append(f"{MAILDIR}/{account}/{path}/cur/{file_name}")
    report.files = len(kept)
    for paths in (report.changed, report.missing, report.found, report.skipped):
        paths.sort()
    report.moved.sort()
    report.renamed.sort()
    return report


def _folder_adder(connection: sqlite3.Connection, rows: list[_FolderRow]) -> _AddFolder:
    """Make the callback with which :func:`_match_folders` adds rows for rebuild-index.

    Args:
        connection: ``vault.db``, in a transaction.
        rows: The folder rows, which each new row joins.

    Returns:
        The callback.
    """

    def add(
        account: str,
        parent: _FolderRow | None,
        components: tuple[str, ...],
        segments: tuple[str, ...],
    ) -> _FolderRow | None:
        row = _add_folder(connection, account, parent, components, segments)
        if row is not None:
            rows.append(row)
        return row

    return add


def _add_folder(
    connection: sqlite3.Connection,
    account: str,
    parent: _FolderRow | None,
    components: tuple[str, ...],
    segments: tuple[str, ...],
) -> _FolderRow | None:
    """Record a folder directory that no row stands for.

    Its levels are what its name decodes to. A disk that lists names decomposed may have
    rewritten a composed one, so if another directory's levels already have that spelling, the
    composed and then the decomposed spelling are tried. The name as the server spells it stays
    unknown until the folder is archived again, since the directories don't say what the
    server's hierarchy delimiter is; :func:`vault_folder` then confirms the row for the server
    folder its files show it belongs to (:func:`_owner`), in that folder's spelling.

    Args:
        connection: ``vault.db``, in a transaction.
        account: The account id.
        parent: The level above's row, or None at the top.
        components: The directory's names, under the account's.
        segments: What they decode to.

    Returns:
        The new row, or None if another row has its levels, or a directory a
        case-insensitive disk takes for its own.
    """
    component = components[-1]
    path = component if parent is None else f"{parent.path}/{component}"
    above = () if parent is None else parent.segments
    spellings = [segments[-1]]
    if not component.isascii():
        for form in ("NFC", "NFD"):
            spelling = unicodedata.normalize(form, segments[-1])
            if spelling not in spellings:
                spellings.append(spelling)
    for spelling in spellings:
        levels = (*above, spelling)
        taken = connection.execute(
            "SELECT 1 FROM folders WHERE account = ? AND segments = ?", (account, _json(levels))
        ).fetchone()
        if taken is not None:
            continue
        try:
            row_id = _inserted(
                connection.execute(
                    "INSERT INTO folders (account, parent_id, segments, path, path_key) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        account,
                        None if parent is None else parent.id,
                        _json(levels),
                        path,
                        fold_key(path),
                    ),
                )
            )
        except sqlite3.IntegrityError:
            return None  # A row stands for a directory a case-insensitive disk takes for this.
        return _FolderRow(row_id, account, None if parent is None else parent.id, levels, path)
    return None


def folder_at(
    connection: sqlite3.Connection, account: str, components: tuple[str, ...]
) -> int | None:
    """Find the folder row of a folder directory by its path, or record one as rebuild-index
    records a directory it finds, for a vault bin entry recorded again (#130).

    An entry's message goes back, on a restore, under its folder's row in the ``vault.db`` it
    goes back to. :func:`rebuild_index` made that row from the folder's directory, which is
    found by its path, compared decomposed as a disk that lists names so spells it. Where the
    directory has gone, it and each level above it that has no row get one, as
    :func:`_add_folder` makes one: unconfirmed, until a server folder confirms it.

    Args:
        connection: ``vault.db``, in a transaction.
        account: The account id.
        components: The directory's names, under ``Maildir/<account>/``.

    Returns:
        The row's id; or None when a level's name decodes to no folder's, or another row
        stands for a directory a case-insensitive disk takes for it.
    """
    rows = [row for row in _folder_rows(connection) if row.account == account]
    parent: _FolderRow | None = None
    for depth in range(1, len(components) + 1):
        wanted = _nfd("/".join(components[:depth]))
        row = next((each for each in rows if _nfd(each.path) == wanted), None)
        if row is None:
            try:
                segments = tuple(decode_segment(each) for each in components[:depth])
            except ValueError:
                return None
            row = _add_folder(connection, account, parent, components[:depth], segments)
            if row is None:
                return None
            rows.append(row)
        parent = row
    return None if parent is None else parent.id


def _follow_renames(
    connection: sqlite3.Connection,
    rows: list[_FolderRow],
    matching: _Matching,
    report: RebuildReport,
) -> None:
    """Record the names that renamed folder directories have now, and their subfolders' paths.

    A name that differs from the recorded one only in Unicode normalization is left as
    recorded: the disk that lists it decomposed takes either for the same.

    Args:
        connection: ``vault.db``, in a transaction.
        rows: Every folder row.
        matching: Which directory each row was matched to.
        report: Where to list the renamed directories.
    """
    by_id = {row.id: row for row in rows}
    paths: dict[int, str] = {}

    def new_path(row: _FolderRow) -> str:
        if row.id not in paths:
            name = matching.renamed.get(row.id, row.component)
            parent = None if row.parent_id is None else by_id.get(row.parent_id)
            paths[row.id] = name if parent is None else f"{new_path(parent)}/{name}"
        return paths[row.id]

    for row in rows:
        path = new_path(row)
        if path == row.path:
            continue
        connection.execute(
            "UPDATE folders SET path = ?, path_key = ? WHERE id = ?",
            (path, fold_key(path), row.id),
        )
        if row.id in matching.renamed:
            report.renamed.append(
                (f"{MAILDIR}/{row.account}/{row.path}", f"{MAILDIR}/{row.account}/{path}")
            )


def _rebuild_messages(
    connection: sqlite3.Connection, derived: list[_Derived], report: RebuildReport
) -> set[int]:
    """Write each file's row, keeping what can't be re-derived from the row it had.

    Args:
        connection: ``vault.db``, in a transaction.
        derived: What each file says about itself.
        report: Where to count and list what changed.

    Returns:
        The ids of the rows that now stand for a file.
    """
    rows: dict[int, _MessageRow] = {}
    by_name: dict[tuple[int, str], _MessageRow] = {}
    by_base: dict[tuple[int, str], _MessageRow] = {}
    for values in connection.execute(
        "SELECT id, account, folder_id, file_name, sha256, message_id, identity, gm_msgid, "
        "rfc822_size, missing_since FROM messages ORDER BY id"
    ):
        row = _MessageRow(*values)
        rows[row.id] = row
        by_name[(row.folder_id, row.file_name)] = row
        if row.base is not None:
            by_base.setdefault((row.folder_id, row.base), row)
    places = {
        folder_id: f"{MAILDIR}/{account}/{path}/cur"
        for folder_id, account, path in connection.execute("SELECT id, account, path FROM folders")
    }
    kept: set[int] = set()
    unrecorded: list[_Derived] = []
    for item in derived:
        name = item.found.name
        if name is None:  # _scan() reads every message's name.
            continue
        file_name = item.found.path.name
        row = by_name.get((item.folder_id, file_name)) or by_base.get((item.folder_id, name.base))
        if row is None:
            unrecorded.append(item)
            continue
        if row.id in kept:
            report.skipped.append(item.found.relative)  # Two files for one message.
            continue
        kept.add(row.id)
        changes: dict[str, object] = {}
        if file_name != row.file_name:
            changes["file_name"] = file_name
        if row.missing_since is not None:
            changes["missing_since"] = None
            report.found.append(item.found.relative)
        if item.sha256 != row.sha256:
            report.changed.append(item.found.relative)  # The row keeps what the server sent.
        else:
            identity = vault_identity(row.gm_msgid, item.message_id, row.rfc822_size)
            if item.message_id != row.message_id:
                changes["message_id"] = item.message_id
            if identity != row.identity:
                changes["identity"] = identity
        if changes:
            assignments = ", ".join(f"{column} = ?" for column in changes)
            connection.execute(
                f"UPDATE messages SET {assignments} WHERE id = ?",  # noqa: S608 - fixed names
                (*changes.values(), row.id),
            )
            report.updated += 1
    _attach(connection, rows, kept, unrecorded, places, report)
    return kept


def _attach(
    connection: sqlite3.Connection,
    rows: dict[int, _MessageRow],
    kept: set[int],
    unrecorded: list[_Derived],
    places: dict[int, str],
    report: RebuildReport,
) -> None:
    """Give each file without a row the row of the same file moved, or a new one.

    A file is the one a row records, moved, when the row's file is missing and the two have
    the same account, bytes and name but for its flags, and no other missing row or new file
    has those too. The row then follows it, with all it records.

    Args:
        connection: ``vault.db``, in a transaction.
        rows: Every message row, by id.
        kept: The rows that stand for a file so far; rows given to a file join it.
        unrecorded: The files without a row.
        places: Each folder's ``cur/``, under the vault's directory, by row id.
        report: Where to count and list what changed.
    """

    def key(account: str | None, sha256: str, base: str | None) -> tuple[object, ...]:
        return (account, sha256, base)

    lost: dict[tuple[object, ...], list[_MessageRow]] = defaultdict(list)
    for row in rows.values():
        if row.id not in kept:
            lost[key(row.account, row.sha256, row.base)].append(row)
    arrivals: dict[tuple[object, ...], int] = defaultdict(int)
    for item in unrecorded:
        if item.found.name is not None:
            arrivals[key(item.found.account, item.sha256, item.found.name.base)] += 1
    for item in unrecorded:
        name = item.found.name
        if name is None:
            continue
        file_name = item.found.path.name
        same = lost.get(key(item.found.account, item.sha256, name.base), [])
        if len(same) == 1 and arrivals[key(item.found.account, item.sha256, name.base)] == 1:
            row = same[0]
            try:
                connection.execute(
                    "UPDATE messages SET folder_id = ?, file_name = ?, missing_since = NULL "
                    "WHERE id = ?",
                    (item.folder_id, file_name, row.id),
                )
            except sqlite3.IntegrityError:
                pass  # Recorded as a new row below, if it can be.
            else:
                kept.add(row.id)
                report.updated += 1
                report.moved.append(
                    (f"{places[row.folder_id]}/{row.file_name}", item.found.relative)
                )
                continue
        try:
            row_id = _inserted(
                connection.execute(
                    "INSERT INTO messages (account, folder_id, uidvalidity, uid, message_id, "
                    "size, sha256, file_name, archived_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        item.found.account,
                        item.folder_id,
                        name.uidvalidity,
                        name.uid,
                        item.message_id,
                        item.size,
                        item.sha256,
                        file_name,
                        item.archived_at,
                    ),
                )
            )
        except sqlite3.IntegrityError:
            report.skipped.append(item.found.relative)
            continue
        kept.add(row_id)
        report.added += 1
