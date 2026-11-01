"""The vault: every archived message as a plain ``.eml`` file, and the records that vouch for it.

The user's copy is the product (docs/PLAN.md §1), so this module keeps three promises
(decisions D2 and D9):

- **A file holds exactly the bytes the server returned**, CRLF line endings and all. Nothing
  here rewrites a message.
- **A file is never overwritten.** Archiving a message that is already in the vault finds the
  file there, checks that it holds the same bytes, and leaves it alone.
- **A file is never renamed or deleted because a folder's UIDVALIDITY changed.** Nothing here
  deletes a vault file at all: removal comes later, on request, through ``.bin/`` (#33).

**Layout** (docs/PLAN.md §5.3, D2 and D7)::

    <vault>/
    ├── .mail-archive-vault        the marker: the vault's format version and its id
    ├── vault.db                   custody records: core/migrations/vault/
    ├── Maildir/<account>/<folder>/cur/<uidvalidity>-<uid>:2,<FLAGS>.eml
    ├── Local/                     reserved, for mail that exists only here (#17, #18)
    └── .bin/                      reserved, for the vault bin (#33)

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
(``F_FULLFSYNC`` on macOS), then links it into ``cur/``, which fails rather than replace a file.
:meth:`FolderWriter.sync` flushes ``cur/`` itself, and :meth:`FolderWriter.verify` re-reads the
file and compares its sha256 with the fetched bytes'. So ``cur/`` never holds a partial file:
a crash leaves at most a file in ``tmp/``, which the next run removes, since every message it
could hold is still on the server.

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
import os
import re
import secrets
import sqlite3
import string
import tomllib
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from mail_archive.core.db import BUSY_TIMEOUT, VAULT, connect, transaction
from mail_archive.core.identity import message_identity, normalize_message_id
from mail_archive.core.imap import iter_header_fields, unfold
from mail_archive.core.locks import hold_lock

# --- Layout -----------------------------------------------------------------------------------

#: The marker file at the vault's root, which says the directory is a vault.
MARKER = ".mail-archive-vault"

#: The custody records, at the vault's root.
DB_FILE = "vault.db"

#: The directory of mail archived from servers, one directory per account inside it.
MAILDIR = "Maildir"

#: Reserved at the vault's root, for mail that exists only on this machine (D2).
LOCAL = "Local"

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

# What a new vault's directory may hold besides nothing at all: Finder's view settings.
_HARMLESS = frozenset({".DS_Store"})

# The errors with which a file system says it has no hard links, such as exFAT and FAT32.
_NO_HARD_LINKS = frozenset(
    {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK, errno.ENOSYS}
)

# Where a message's header ends: the first empty line, with CRLF or bare LF line endings.
_HEADER_END = re.compile(rb"\r?\n\r?\n")


class VaultError(Exception):
    """The vault can't be used: it's missing, isn't a vault, is too new, or is out of order.

    The message can name a folder's directory, which comes from a server: untrusted text (D20).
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
        """
        return connect(self.db_path, VAULT)

    def folder_directory(self, folder: VaultFolder) -> Path:
        """Find a folder's directory.

        Args:
            folder: The folder, from :func:`vault_folder`.

        Returns:
            ``Maildir/<account>/<folder's path>``.
        """
        return self.maildir / folder.account / folder.path


def open_vault(root: Path, *, create: bool = False, rebuilding: bool = False) -> Vault:
    """Open the vault at a directory, or make one there.

    A vault is made only in a directory that doesn't exist yet, or is empty, and only when the
    directory above it exists. So a vault on an external drive that isn't connected is never
    quietly made again on the internal disk.

    Args:
        root: The vault's directory, from the config file.
        create: Make the vault if there isn't one.
        rebuilding: Open it even though ``vault.db`` is missing while the vault holds mail, for
            :func:`rebuild_index`.

    Returns:
        The vault.

    Raises:
        VaultError: If there's no vault and ``create`` is false; the directory isn't empty and
            isn't a vault; its marker can't be read or is from a newer version; the directory
            above it doesn't exist; or ``vault.db`` is missing while the vault holds mail.
    """
    marker = root / MARKER
    if not root.exists():
        if not create:
            raise VaultError(f"there's no vault at {root} yet; mail-archive archive makes one")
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
    if marker.exists():
        vault_id = _read_marker(root)
    else:
        if any(name not in _HARMLESS for name in os.listdir(root)):
            raise VaultError(
                f"{root} isn't empty, and it isn't a mail-archive vault: it has no {MARKER} "
                "file. Choose an empty or new directory for the vault (the vault key in the "
                "config file)"
            )
        if not create:
            raise VaultError(f"there's no vault at {root} yet; mail-archive archive makes one")
        vault_id = _write_marker(root)
    vault = Vault(root, vault_id)
    if not rebuilding and not vault.db_path.exists() and _holds_mail(vault.maildir):
        raise VaultError(
            f"the vault at {root} holds mail, but its {DB_FILE} is missing; run "
            "mail-archive rebuild-index to rebuild it from the files"
        )
    return vault


def _read_marker(root: Path) -> str:
    """Read the vault's marker.

    Args:
        root: The vault's directory.

    Returns:
        The vault's id.

    Raises:
        VaultError: If the marker can't be read, isn't a marker, or is from a newer version.
    """
    path = root / MARKER
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise VaultError(f"the vault's marker, {path}, can't be read: {error}") from None
    form, vault_id = data.get("format"), data.get("id")
    if (
        not isinstance(form, int)
        or isinstance(form, bool)
        or form < 1
        or not isinstance(vault_id, str)
        or not _VAULT_ID.fullmatch(vault_id)
    ):
        raise VaultError(f"{path} isn't a mail-archive vault marker")
    if form > FORMAT:
        raise VaultError(
            f"the vault at {root} is in format {form}, newer than this mail-archive knows "
            f"({FORMAT}), so a newer version made it"
        )
    return vault_id


def _write_marker(root: Path) -> str:
    """Write a new vault's marker, unless another process just has.

    Args:
        root: The vault's directory.

    Returns:
        The vault's id.
    """
    vault_id = secrets.token_hex(16)
    try:
        descriptor = os.open(root / MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _read_marker(root)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(_MARKER_TEXT.format(format=FORMAT, id=vault_id))
        file.flush()
        full_fsync(file.fileno())
    fsync_directory(root)
    return vault_id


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
    # be rolled back before the read; a read-only connection would fail on it instead.
    uri = f"{path.resolve().as_uri()}?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT)) as connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] == 0:
            return []
        return connection.execute(sql, args).fetchall()


def archived_accounts(root: Path, *, strict: bool = False) -> frozenset[str]:
    """List the accounts whose mail the vault holds, reading ``vault.db`` without changing it.

    The config file must keep listing them, unless they are retired, since an account id names
    the account's directories in the vault and so can't change (D7).

    Args:
        root: The vault's directory, from the config file.
        strict: Refuse to answer when the vault's records can't be read: when the directory
            above the vault is gone, as when its drive isn't connected, or when a vault (with
            its marker) holds mail but ``vault.db`` is missing.

    Returns:
        The account ids, or none when there's no ``vault.db``, as when the vault doesn't exist
        yet or, unless ``strict``, is on a drive that isn't connected.

    Raises:
        VaultError: If ``strict``, and the vault's records can't be read.
        sqlite3.Error: If ``vault.db`` can't be read.
    """
    if strict and not (root / DB_FILE).is_file():
        if not root.parent.is_dir():
            raise VaultError(
                f"can't tell which accounts' mail the vault at {root} holds, because "
                f"{root.parent} doesn't exist; if the vault is on an external drive, connect it"
            )
        if (root / MARKER).is_file() and _holds_mail(root / MAILDIR):
            raise VaultError(
                f"the vault at {root} holds mail, but its {DB_FILE} is missing, so it can't "
                "tell whose; run mail-archive rebuild-index to rebuild it from the files"
            )
    rows = _query(root, "SELECT DISTINCT account FROM messages")
    return frozenset(account for (account,) in rows)


@dataclass(frozen=True, slots=True)
class RetiredAccount:
    """An account taken out of the config file while the vault holds its mail (D7).

    Attributes:
        account: Its id, which stays its own.
        host: The IMAP server its mail came from.
        username: The login its mail came from.
        retired_at: When it was retired, in Unix seconds.
    """

    account: str
    host: str
    username: str
    retired_at: int

    def matches(self, host: str, username: str) -> bool:
        """Say whether an account is this one: the same user on the same server.

        Args:
            host: The account's IMAP server. Host names ignore case.
            username: Its login, compared exactly, since a server may tell case apart.

        Returns:
            True if it is.
        """
        return self.host.lower() == host.lower() and self.username == username


def retired_accounts(root: Path) -> dict[str, RetiredAccount]:
    """List the retired accounts, reading ``vault.db`` without changing it.

    Args:
        root: The vault's directory, from the config file.

    Returns:
        Each retired account, by id; none when there's no ``vault.db``.

    Raises:
        sqlite3.Error: If ``vault.db`` can't be read.
    """
    rows = _query(root, "SELECT account, host, username, retired_at FROM retired_accounts")
    return {row[0]: RetiredAccount(*row) for row in rows}


def retire_account(
    root: Path,
    account: str,
    *,
    host: str,
    username: str,
    clock: Callable[[], datetime] = _now,
) -> RetiredAccount:
    """Record an account as retired, keeping its id for its mail in the vault (D7).

    Nothing in the vault changes but this record. Retiring an account already retired records
    it again, as of now.

    Args:
        root: The vault's directory.
        account: The account's id.
        host: Its IMAP server.
        username: Its login.
        clock: Tells the time.

    Returns:
        What was recorded.

    Raises:
        VaultError: If there's no ``vault.db``, which a vault that holds mail always has.
        sqlite3.Error: If ``vault.db`` can't be written.
    """
    path = root / DB_FILE
    if not path.is_file():
        raise VaultError(f"there's no vault.db in {root}, so there's no mail to retire")
    retired = RetiredAccount(account, host, username, int(clock().timestamp()))
    with closing(connect(path, VAULT)) as connection, transaction(connection):
        connection.execute(
            "INSERT INTO retired_accounts (account, host, username, retired_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (account) DO UPDATE SET host = excluded.host, "
            "username = excluded.username, retired_at = excluded.retired_at",
            (retired.account, retired.host, retired.username, retired.retired_at),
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
    so ``Work`` and ``work``, or ``Café`` composed and decomposed, are one name there.

    Args:
        text: The name.

    Returns:
        Its canonical caseless form: equal for two names such a disk takes for one.
    """
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", text).casefold())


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


def vault_folder(
    connection: sqlite3.Connection,
    vault: Vault,
    account: str,
    name: str,
    delimiter: str | None,
) -> VaultFolder:
    """Find a server folder's directory in the vault, choosing one the first time.

    A folder is known by its name's levels, so the same folder always maps to the same
    directory. A new level gets the plain form of its name, unless a sibling already has a
    directory that a case-insensitive disk would take for that one, in ``vault.db`` or on the
    disk; then it gets the distinct form (:func:`encode_segment`). The choice is recorded in
    ``vault.db``, and never changes.

    Args:
        connection: ``vault.db``.
        vault: The vault.
        account: The account id.
        name: The folder's full name, as sync lists it.
        delimiter: The server's hierarchy delimiter, or None.

    Returns:
        The folder.

    Raises:
        ValueError: If the name has an empty level, or ``account`` isn't an account id.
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
            row = connection.execute(
                "SELECT id, path FROM folders WHERE account = ? AND segments = ?",
                (account, _json(prefix)),
            ).fetchone()
            if row is not None:
                folder_id, path = row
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
    power cut loses, so ``F_FULLFSYNC`` is used where it exists. Where the file system refuses
    it, a plain ``fsync()`` is the next best.

    Args:
        descriptor: The open file's descriptor.

    Raises:
        OSError: If neither can flush it.
    """
    full = getattr(fcntl, "F_FULLFSYNC", None)
    if full is not None:
        try:
            fcntl.fcntl(descriptor, full)
            return
        except OSError:
            pass
    os.fsync(descriptor)


def fsync_directory(path: Path) -> None:
    """Flush a directory to disk, so that the names just made or removed in it last.

    Args:
        path: The directory.

    Raises:
        OSError: If it can't be opened or flushed.
    """
    descriptor = os.open(path, os.O_RDONLY)
    try:
        full_fsync(descriptor)
    finally:
        os.close(descriptor)


def sha256_file(path: Path) -> str:
    """Hash a file's bytes as they are on disk.

    Args:
        path: The file.

    Returns:
        The sha256, in lowercase hex.

    Raises:
        OSError: If the file can't be read.
    """
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def message_id_of(data: bytes) -> str | None:
    """Read a message's Message-ID, as its identity uses it.

    Args:
        data: The message's bytes, or at least its header.

    Returns:
        The first Message-ID header, normalized by
        :func:`~mail_archive.core.identity.normalize_message_id`, or None if there's none.
    """
    end = _HEADER_END.search(data)
    header = data if end is None else data[: end.end()]
    for name, value in iter_header_fields(header):
        if name == "message-id":
            return normalize_message_id(unfold(value))
    return None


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
    commands that write to the vault hold :func:`vault_lock`.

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


def _make_directories(path: Path, root: Path) -> None:
    """Make a directory and any missing ones above it, inside the vault, for this user only.

    Each new directory's name is flushed to disk in its parent.

    Args:
        path: The directory.
        root: The vault's directory, which must still exist.

    Raises:
        VaultError: If the vault's directory is gone, as when its drive was disconnected.
    """
    missing: list[Path] = []
    probe = path
    while not probe.is_dir():
        if probe == root or root not in probe.parents:
            raise VaultError(f"the vault's directory, {root}, is gone; is its drive connected?")
        missing.append(probe)
        probe = probe.parent
    for directory in reversed(missing):
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            if not directory.is_dir():
                raise
        else:
            fsync_directory(directory.parent)


def clean_temporary_files(tmp: Path) -> int:
    """Remove what interrupted writes left in a folder's ``tmp/``.

    A file there never reached ``cur/``, so it isn't a vault file, and its message is still on
    the server. The caller holds :func:`vault_lock`, so no other write is under way.

    Args:
        tmp: The folder's ``tmp/``.

    Returns:
        How many files were removed. Hidden files, such as Finder's, are left alone.
    """
    try:
        entries = list(os.scandir(tmp))
    except FileNotFoundError:
        return 0
    removed = 0
    for entry in entries:
        if entry.name.startswith(".") or entry.is_dir(follow_symlinks=False):
            continue
        os.unlink(entry.path)
        removed += 1
    return removed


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
    """

    def __init__(self, vault: Vault, folder: VaultFolder) -> None:
        """Get a folder's directory ready for writing.

        Args:
            vault: The vault.
            folder: The folder, from :func:`vault_folder`.

        Raises:
            VaultError: If the vault's directory is gone.
            OSError: If a directory can't be made or read.
        """
        self.directory = vault.folder_directory(folder)
        self._cur = self.directory / "cur"
        self._tmp = self.directory / "tmp"
        for name in ("cur", "new", "tmp"):
            _make_directories(self.directory / name, vault.root)
        self.removed = clean_temporary_files(self._tmp)
        self._names: dict[str, str] = {}
        for entry in os.scandir(self._cur):
            parsed = parse_file_name(entry.name)
            if parsed is not None:
                self._names.setdefault(parsed.base, entry.name)
        self._unsynced = False

    def write(self, name: str, data: bytes, sha256: str) -> Written:
        """Put a message in ``cur/``, unless it is there already.

        If ``cur/`` already has a file for the message (the same ``<uidvalidity>-<uid>``, under
        any flags) it is left as it is, provided it holds the same bytes. Otherwise the bytes go
        to a new file in ``tmp/``, flushed to disk, which is then linked into ``cur/`` under
        ``name``. Call :meth:`sync` and :meth:`verify` before relying on the file.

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
        try:
            descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as file:
                file.write(data)
                file.flush()
                full_fsync(file.fileno())
            placed = _place(temp, self._cur / name)
        finally:
            temp.unlink(missing_ok=True)
        if not placed:
            return self._already(name, sha256, len(data))
        self._names[parsed.base] = name
        self._unsynced = True
        return Written(name, sha256, len(data), new=True)

    def sync(self) -> None:
        """Flush ``cur/`` to disk, so the names written since the last call last."""
        if self._unsynced:
            fsync_directory(self._cur)
            self._unsynced = False

    def verify(self, written: Written) -> None:
        """Re-read a file from disk, and check that it holds the bytes it was meant to.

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

        Args:
            name: Its name.
            sha256: The sha256 it should have.
            size: The length it should have.

        Returns:
            The file, as not new.

        Raises:
            WriteConflict: If it holds different bytes.
        """
        found = sha256_file(self._cur / name)
        if found != sha256:
            raise WriteConflict(
                f"{name} is already in the vault, holding different bytes; it is left as it is"
            )
        return Written(name, sha256, size, new=False)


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
        segments: What they decode to.
        name: Its file name, read, for a message.
    """

    kind: str
    path: Path
    relative: str
    account: str | None = None
    components: tuple[str, ...] = ()
    segments: tuple[str, ...] = ()
    name: FileName | None = None


def _scan(vault: Vault) -> Iterator[_Found]:
    """Walk ``Maildir/`` and classify every file in it, leaving out hidden ones.

    Hidden files and directories, whose names start with ``.``, are not messages in Maildir,
    and macOS makes some of its own, such as ``.DS_Store``.

    Args:
        vault: The vault.

    Yields:
        Each file, in name order.
    """
    try:
        entries = sorted(os.scandir(vault.maildir), key=lambda entry: entry.name)
    except FileNotFoundError:
        return
    for entry in entries:
        if entry.name.startswith("."):
            continue
        path = Path(entry.path)
        if entry.is_dir(follow_symlinks=False) and _ACCOUNT_ID.fullmatch(entry.name):
            yield from _scan_folder(vault, entry.name, path, (), ())
        else:
            yield from _others(vault, path)


def _scan_folder(
    vault: Vault,
    account: str,
    directory: Path,
    components: tuple[str, ...],
    segments: tuple[str, ...],
) -> Iterator[_Found]:
    """Walk an account's directory, or a folder's, and what is below it.

    Args:
        vault: The vault.
        account: The account id.
        directory: The directory.
        components: Its folder's directory names, under the account's; none for the account's.
        segments: What they decode to.

    Yields:
        Each file below it.
    """
    for entry in sorted(os.scandir(directory), key=lambda entry: entry.name):
        if entry.name.startswith("."):
            continue
        path = Path(entry.path)
        if not entry.is_dir(follow_symlinks=False):
            yield from _others(vault, path)
        elif components and entry.name in _MAILDIR_SUBDIRECTORIES:
            yield from _scan_maildir(vault, account, path, components, segments)
        else:
            try:
                segment = decode_segment(entry.name)
            except ValueError:
                yield from _others(vault, path)
                continue
            yield from _scan_folder(
                vault, account, path, (*components, entry.name), (*segments, segment)
            )


def _scan_maildir(
    vault: Vault,
    account: str,
    directory: Path,
    components: tuple[str, ...],
    segments: tuple[str, ...],
) -> Iterator[_Found]:
    """Classify the files in a folder's ``cur/``, ``new/`` or ``tmp/``.

    Args:
        vault: The vault.
        account: The account id.
        directory: The ``cur/``, ``new/`` or ``tmp/``.
        components: The folder's directory names.
        segments: What they decode to.

    Yields:
        Each file in it, and anything below it as ``"other"``.
    """
    for entry in sorted(os.scandir(directory), key=lambda entry: entry.name):
        if entry.name.startswith("."):
            continue
        path = Path(entry.path)
        relative = path.relative_to(vault.root).as_posix()
        if not entry.is_file(follow_symlinks=False):
            yield from _others(vault, path)
        elif directory.name == "tmp":
            yield _Found("temporary", path, relative)
        elif directory.name == "cur" and (name := parse_file_name(entry.name)) is not None:
            yield _Found("message", path, relative, account, components, segments, name)
        else:
            yield _Found("other", path, relative)


def _others(vault: Vault, path: Path) -> Iterator[_Found]:
    """Yield a file, or every file below a directory, as not the vault's.

    Args:
        vault: The vault.
        path: The file or directory.

    Yields:
        Each file, as ``"other"``, leaving out hidden ones.
    """
    if not path.is_dir() or path.is_symlink():
        yield _Found("other", path, path.relative_to(vault.root).as_posix())
        return
    for top, directories, files in os.walk(path):
        directories[:] = sorted(name for name in directories if not name.startswith("."))
        for name in sorted(files):
            if not name.startswith("."):
                file = Path(top) / name
                yield _Found("other", file, file.relative_to(vault.root).as_posix())


def _path_key(relative: str) -> str:
    """Compare paths as a disk that ignores normalization does, as HFS+ rewrites names.

    Args:
        relative: A path under the vault.

    Returns:
        Its NFD form.
    """
    return unicodedata.normalize("NFD", relative)


def _recorded_paths(connection: sqlite3.Connection) -> dict[str, tuple[int, str]]:
    """List the files ``vault.db`` records.

    Args:
        connection: ``vault.db``.

    Returns:
        Each file's path under the vault, as :func:`_path_key` keys it, mapped to its row id
        and its sha256.
    """
    rows = connection.execute(
        "SELECT m.id, m.account, f.path, m.file_name, m.sha256 "
        "FROM messages m JOIN folders f ON f.id = m.folder_id"
    )
    return {
        _path_key(f"{MAILDIR}/{account}/{path}/cur/{file_name}"): (row_id, sha256)
        for row_id, account, path, file_name, sha256 in rows
    }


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
        temporary: Files that interrupted writes left in a folder's ``tmp/``. They are harmless,
            and the next archive of that folder removes them.
    """

    files: int = 0
    bytes: int = 0
    missing: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    orphans: list[str] = field(default_factory=list)
    temporary: list[str] = field(default_factory=list)

    @property
    def problems(self) -> int:
        """How many missing, changed and orphan files there are."""
        return len(self.missing) + len(self.changed) + len(self.orphans)


def doctor(
    vault: Vault,
    connection: sqlite3.Connection,
    *,
    progress: Callable[[Checked], object] | None = None,
) -> DoctorReport:
    """Re-hash every vault file against ``vault.db``, and find what's missing, changed or stray.

    It only reads: nothing in the vault changes. The caller holds :func:`vault_lock`, so that an
    archive under way can't make a file look stray before its row is written.

    Args:
        vault: The vault.
        connection: ``vault.db``.
        progress: Called after each file is hashed.

    Returns:
        What it found.

    Raises:
        OSError: If a directory can't be read.
    """
    recorded = _recorded_paths(connection)
    report = DoctorReport()
    found = list(_scan(vault))
    seen: set[str] = set()
    hashable = [entry for entry in found if _path_key(entry.relative) in recorded]
    done = 0
    for entry in found:
        key = _path_key(entry.relative)
        if entry.kind == "temporary":
            report.temporary.append(entry.relative)
        elif key not in recorded:
            report.orphans.append(entry.relative)
        else:
            seen.add(key)
            report.files += 1
            report.bytes += entry.path.stat().st_size
            if sha256_file(entry.path) != recorded[key][1]:
                report.changed.append(entry.relative)
            done += 1
            if progress is not None:
                progress(Checked(done, len(hashable)))
    report.missing = sorted(
        f"{MAILDIR}/{account}/{path}/cur/{file_name}"
        for account, path, file_name in connection.execute(
            "SELECT m.account, f.path, m.file_name FROM messages m "
            "JOIN folders f ON f.id = m.folder_id"
        )
        if _path_key(f"{MAILDIR}/{account}/{path}/cur/{file_name}") not in seen
    )
    return report


# --- rebuild-index ----------------------------------------------------------------------------


@dataclass(slots=True)
class RebuildReport:
    """What :func:`rebuild_index` did. Paths are under the vault's directory, and untrusted.

    Attributes:
        files: Message files indexed.
        added: Rows added, for files ``vault.db`` didn't record.
        updated: Rows whose values were re-derived differently from the file.
        changed: Files whose sha256 differed from the one recorded; the row now has the new one.
        removed: Rows removed, because their files are gone.
        skipped: Files left out: they aren't vault files, or their place is taken.
    """

    files: int = 0
    added: int = 0
    updated: int = 0
    changed: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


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


def rebuild_index(
    vault: Vault,
    connection: sqlite3.Connection,
    *,
    progress: Callable[[Checked], object] | None = None,
) -> RebuildReport:
    """Rebuild ``vault.db``'s folder and message rows from the files.

    From each file in a folder's ``cur/`` it re-derives the account, the folder, UIDVALIDITY,
    UID, the sha256, the size and the Message-ID. What it can't re-derive, it keeps from the
    file's row when there is one: when it was archived, when its server copy went, X-GM-MSGID,
    RFC822.SIZE, INTERNALDATE and Gmail labels, and the folder's name as the server spells it.
    A file without a row takes its modification time as when it was archived, and leaves the
    rest unknown. Rows whose files are gone are removed, and the job journal is left alone.

    Files are never touched, and a file whose bytes changed gets its new sha256 in its row: run
    :func:`doctor` first to see which those are. The caller holds :func:`vault_lock`.

    Args:
        vault: The vault, opened with ``rebuilding=True`` if ``vault.db`` was lost.
        connection: ``vault.db``.
        progress: Called after each file is hashed.

    Returns:
        What it did.

    Raises:
        OSError: If a directory or file can't be read.
    """
    report = RebuildReport()
    found = list(_scan(vault))
    messages = [entry for entry in found if entry.kind == "message"]
    report.skipped = [entry.relative for entry in found if entry.kind == "other"]
    hashed: list[tuple[_Found, str, int, str | None, int]] = []
    for done, entry in enumerate(messages, start=1):
        data = entry.path.read_bytes()
        stat = entry.path.stat()
        digest = hashlib.sha256(data).hexdigest()
        hashed.append((entry, digest, len(data), message_id_of(data), int(stat.st_mtime)))
        if progress is not None:
            progress(Checked(done, len(messages)))
    with transaction(connection):
        folders = _rebuild_folders(connection, [entry for entry, *_ in hashed], report)
        derived = [
            _Derived(entry, folders[(entry.account, entry.segments)], *rest)
            for entry, *rest in hashed
            if (entry.account, entry.segments) in folders
        ]
        kept = _rebuild_messages(connection, derived, report)
        for row_id, account, path, file_name in connection.execute(
            "SELECT m.id, m.account, f.path, m.file_name FROM messages m "
            "JOIN folders f ON f.id = m.folder_id"
        ).fetchall():
            if row_id not in kept:
                connection.execute("DELETE FROM messages WHERE id = ?", (row_id,))
                report.removed.append(f"{MAILDIR}/{account}/{path}/cur/{file_name}")
    report.files = len(kept)
    report.removed.sort()
    return report


def _rebuild_folders(
    connection: sqlite3.Connection,
    entries: list[_Found],
    report: RebuildReport,
) -> dict[tuple[str | None, tuple[str, ...]], int]:
    """Make sure each folder the files are in has its row, and every level above it.

    A folder keeps its row, and its name as the server spells it, when its directory is the
    one recorded. A new one's name stays unknown until it is archived again, since the
    directories don't say what the server's hierarchy delimiter is.

    Args:
        connection: ``vault.db``, in a transaction.
        entries: The message files.
        report: Where to note files left out, when another directory already stands for
            their folder.

    Returns:
        Each folder's row id, by account and levels.
    """
    known = {
        (account, tuple(json.loads(segments))): (row_id, path)
        for row_id, account, segments, path in connection.execute(
            "SELECT id, account, segments, path FROM folders"
        )
    }
    result: dict[tuple[str | None, tuple[str, ...]], int] = {}
    refused: set[tuple[str | None, tuple[str, ...]]] = set()
    for entry in entries:
        key = (entry.account, entry.segments)
        if key not in result and key not in refused:
            folder_id = _rebuild_folder(connection, known, entry)
            if folder_id is None:
                refused.add(key)
            else:
                result[key] = folder_id
        if key in refused:
            report.skipped.append(entry.relative)
    return result


def _rebuild_folder(
    connection: sqlite3.Connection,
    known: dict[tuple[str | None, tuple[str, ...]], tuple[int, str]],
    entry: _Found,
) -> int | None:
    """Find or add the rows of a message file's folder, and every level above it.

    Args:
        connection: ``vault.db``, in a transaction.
        known: Each folder row's id and path, by account and levels; new rows join it.
        entry: The message file.

    Returns:
        The folder's row id, or None if another directory already stands for a level of it.
    """
    parent_id: int | None = None
    for depth in range(1, len(entry.segments) + 1):
        level = (entry.account, entry.segments[:depth])
        path = "/".join(entry.components[:depth])
        row = known.get(level)
        if row is None:
            try:
                row_id = _inserted(
                    connection.execute(
                        "INSERT INTO folders (account, parent_id, segments, path, path_key) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (entry.account, parent_id, _json(level[1]), path, fold_key(path)),
                    )
                )
            except sqlite3.IntegrityError:
                return None  # Another directory folds to the same name.
            row = known[level] = (row_id, path)
        if _path_key(row[1]) != _path_key(path):
            return None  # Another directory stands for this folder.
        parent_id = row[0]
    return parent_id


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
    by_name: dict[tuple[int, str], tuple] = {}
    by_uid: dict[tuple[int, int | None, int | None], tuple] = {}
    for row in connection.execute(
        "SELECT id, folder_id, uidvalidity, uid, file_name, sha256, size, message_id, identity, "
        "gm_msgid, rfc822_size FROM messages"
    ):
        by_name[(row[1], row[4])] = row
        if row[2] is not None:
            by_uid[(row[1], row[2], row[3])] = row
    kept: set[int] = set()
    for item in derived:
        name = item.found.name
        if name is None:  # _scan() reads every message's name.
            continue
        file_name = item.found.path.name
        row = by_name.get((item.folder_id, file_name))
        if row is None and name.uidvalidity is not None:
            row = by_uid.get((item.folder_id, name.uidvalidity, name.uid))
        if row is not None and row[0] in kept:
            report.skipped.append(item.found.relative)  # Two files for one message.
            continue
        if row is None:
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
            continue
        row_id, _, _, _, old_name, old_sha256, old_size, old_message_id, old_identity = row[:9]
        identity = vault_identity(row[9], item.message_id, row[10])
        values = (
            name.uidvalidity,
            name.uid,
            file_name,
            item.sha256,
            item.size,
            item.message_id,
            identity,
        )
        if values != (row[2], row[3], old_name, old_sha256, old_size, old_message_id, old_identity):
            connection.execute(
                "UPDATE messages SET uidvalidity = ?, uid = ?, file_name = ?, sha256 = ?, "
                "size = ?, message_id = ?, identity = ? WHERE id = ?",
                (*values, row_id),
            )
            report.updated += 1
            if item.sha256 != old_sha256:
                report.changed.append(item.found.relative)
        kept.add(row_id)
    return kept
