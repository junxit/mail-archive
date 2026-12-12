"""SQLite for the app: connections, write transactions, and the migration runner (D8).

The app keeps two SQLite files (docs/decisions.md, D8):

- ``cache.db`` in the app data dir: the header cache and sync state. It uses WAL, so the TUI
  can read while a sync writes, and it is disposable: deleting it costs a re-sync, nothing
  more. Its schema is :data:`CACHE`.
- ``vault.db`` inside the vault: custody records, in rollback-journal mode so a vault on an
  external or network drive stays safe. It isn't disposable: it records where each vault file
  came from, and the journal of every job. Its schema is :data:`VAULT`, and each commit is
  flushed to the disk itself (``synchronous = FULL``, and ``fullfsync`` on macOS).

**Connections.** A connection belongs to the thread that opened it, which sqlite3 enforces.
:class:`Database` hands each thread its own, opened on first use. Every connection gets a busy
timeout, so a writer waits its turn instead of failing, and runs in autocommit mode: writes
happen only inside :func:`transaction`, which takes the write lock up front, or, for writes to
``cache.db`` alone from a connection with ``vault.db`` attached, :func:`cache_transaction`,
which takes only ``cache.db``'s. Reads that must agree with each other, statement after
statement, go inside :func:`read_transaction`.

**Migrations.** Each schema is a series of numbered SQL files in this package, at
``mail_archive/core/migrations/<schema>/NNNN_description.sql``. Each file has a ``-- Up``
section, then a ``-- Down`` section that undoes it; neither holds ``BEGIN`` or ``COMMIT``. The
number of the last one applied is the database's ``PRAGMA user_version``. Opening a database
applies the ones it lacks, all in one transaction, so a crash leaves the schema as it was.

Typical usage example:

    with closing(connect(data_dir() / CACHE_FILE, CACHE)) as cache:
        with transaction(cache):
            cache.execute("UPDATE folders SET stale = 1 WHERE id = ?", (folder_id,))
"""

import contextlib
import functools
import re
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Literal

#: The cache's file name, in the app data dir (docs/decisions.md, D7).
CACHE_FILE = "cache.db"

#: Seconds a connection waits for another one's write lock before giving up.
BUSY_TIMEOUT = 10.0

_MIGRATION_FILE = re.compile(r"([0-9]{4})_([a-z0-9_]+)\.sql")
_SECTION = re.compile(r"^-- (Up|Down)[ \t]*$", re.MULTILINE)


class DatabaseError(Exception):
    """A database can't be used: its schema is newer than this app, or a migration is bad."""


def is_corrupt(error: sqlite3.Error) -> bool:
    """Say whether an error means the file isn't a database SQLite can read at all.

    Such a file won't read better by waiting, unlike a busy or locked one.

    Args:
        error: The error.

    Returns:
        True for ``file is not a database`` and ``database disk image is malformed``.
    """
    code = getattr(error, "sqlite_errorcode", None)
    return code is not None and code & 0xFF in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


@dataclass(frozen=True, slots=True)
class Schema:
    """A kind of database: where its migrations live, and its journal mode.

    Attributes:
        name: The directory under ``mail_archive/core/migrations/`` that holds its migrations.
        journal_mode: ``"wal"``, or ``"delete"`` for a rollback journal.
    """

    name: str
    journal_mode: Literal["wal", "delete"]


#: The header cache, ``cache.db``.
CACHE = Schema("cache", "wal")

#: The vault's custody records, ``vault.db``.
VAULT = Schema("vault", "delete")


@dataclass(frozen=True, slots=True)
class Migration:
    """One numbered schema change.

    Attributes:
        number: Its number, counting from 1. A database at this ``user_version`` has it.
        name: The description from its file name, such as ``"initial"``.
        up: The SQL that applies it.
        down: The SQL that undoes it.
    """

    number: int
    name: str
    up: str
    down: str


def parse_migration(file_name: str, text: str) -> Migration:
    """Read a migration file.

    Anything before the ``-- Up`` line, such as a comment saying what the migration is for, is
    ignored.

    Args:
        file_name: Its name, such as ``"0001_initial.sql"``.
        text: Its contents.

    Returns:
        The migration.

    Raises:
        DatabaseError: If the name isn't ``NNNN_description.sql``, or the file doesn't have one
            non-empty ``-- Up`` section followed by one non-empty ``-- Down`` section.
    """
    match = _MIGRATION_FILE.fullmatch(file_name)
    if match is None:
        raise DatabaseError(f"{file_name}: a migration's name must look like 0001_initial.sql")
    markers = list(_SECTION.finditer(text))
    if [marker.group(1) for marker in markers] != ["Up", "Down"]:
        raise DatabaseError(f"{file_name}: needs one '-- Up' line, then one '-- Down' line")
    up = text[markers[0].end() : markers[1].start()].strip()
    down = text[markers[1].end() :].strip()
    if not up or not down:
        raise DatabaseError(f"{file_name}: its Up and Down sections can't be empty")
    return Migration(int(match.group(1)), match.group(2), up, down)


@functools.cache
def load_migrations(schema: Schema) -> tuple[Migration, ...]:
    """Read a schema's migrations from the package.

    Args:
        schema: The schema.

    Returns:
        Its migrations, in order.

    Raises:
        DatabaseError: If a file is malformed, or the numbers don't run 1, 2, 3 and so on.
    """
    folder = resources.files("mail_archive.core.migrations") / schema.name
    migrations = sorted(
        (
            parse_migration(entry.name, entry.read_text(encoding="utf-8"))
            for entry in folder.iterdir()
            if entry.name.endswith(".sql")
        ),
        key=lambda migration: migration.number,
    )
    numbers = [migration.number for migration in migrations]
    if numbers != list(range(1, len(migrations) + 1)):
        raise DatabaseError(f"the {schema.name} migrations must be numbered 1, 2, 3...: {numbers}")
    return tuple(migrations)


def schema_version(connection: sqlite3.Connection) -> int:
    """Read the number of the last migration a database has.

    Args:
        connection: The database.

    Returns:
        Its ``PRAGMA user_version``, 0 for a new file.
    """
    return connection.execute("PRAGMA user_version").fetchone()[0]


@contextmanager
def transaction(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a block as one write transaction.

    It begins with ``BEGIN IMMEDIATE``, which takes the write lock at once (waiting up to the
    busy timeout), so the transaction can't fail later for want of it. The block commits when
    it ends, and rolls back if anything is raised, ``KeyboardInterrupt`` included, even one that
    lands just as ``BEGIN`` returns, so a connection that lives on isn't left holding the lock.

    Args:
        connection: A connection in autocommit mode, from :func:`connect`.

    Yields:
        The connection.
    """
    try:
        connection.execute("BEGIN IMMEDIATE")
        yield connection
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            with contextlib.suppress(sqlite3.Error):
                connection.execute("ROLLBACK")
        raise


@contextmanager
def cache_transaction(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a block as one write transaction that locks ``cache.db`` alone.

    :func:`transaction`'s ``BEGIN IMMEDIATE`` takes the write lock of every database the
    connection has attached: with ``vault.db`` attached
    (:func:`~mail_archive.core.state.attach_vault`), as on the TUI's data thread, ``vault.db``'s
    too, so the block would wait out another writer there, such as an archive, for up to
    :data:`BUSY_TIMEOUT`, and hold that writer up in turn. This begins with a plain ``BEGIN``,
    which locks nothing, then a write to ``cache.db`` that changes nothing, which takes its write
    lock alone, waiting for it as ``BEGIN IMMEDIATE`` does. The write comes first because in WAL
    mode a transaction that began by reading can't wait for the write lock: it fails at once
    while another connection holds it. It commits and rolls back as :func:`transaction` does.

    The block uses ``cache.db`` alone: a read of an attached ``vault.db`` would share-lock it to
    the block's end, which holds up the commits of its writers.

    Args:
        connection: A connection to ``cache.db`` in autocommit mode, from :func:`connect`.

    Yields:
        The connection.
    """
    try:
        connection.execute("BEGIN")
        # Any of cache.db's tables would do: matching no row, it changes nothing.
        connection.execute("DELETE FROM main.ui_state WHERE false")
        yield connection
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            with contextlib.suppress(sqlite3.Error):
                connection.execute("ROLLBACK")
        raise


@contextmanager
def read_transaction(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a block's reads on one snapshot of every database the connection has attached.

    Without it, each statement reads the databases as they are when it starts, so a commit by
    another connection between two statements makes them disagree. It begins with a plain
    ``BEGIN``, which takes no lock until the first read; the snapshot of each database starts
    at its first read and lasts to the end of the block. A rollback-journal database, such as
    an attached ``vault.db``, is share-locked for that time, so its writers wait until the
    block ends: keep it short. Inside a transaction the caller has open, the block runs in
    that one.

    Args:
        connection: A connection in autocommit mode, from :func:`connect`.

    Yields:
        The connection.
    """
    if connection.in_transaction:
        yield connection
        return
    connection.execute("BEGIN")
    try:
        yield connection
    finally:
        if connection.in_transaction:
            with contextlib.suppress(sqlite3.Error):
                connection.execute("ROLLBACK")  # It only read.


def migrate(
    connection: sqlite3.Connection, migrations: Sequence[Migration], target: int | None = None
) -> None:
    """Bring a database's schema to a version, applying or undoing migrations in one transaction.

    Args:
        connection: The database, in autocommit mode.
        migrations: Its schema's migrations, in order, from :func:`load_migrations`.
        target: The version to reach; None means the newest. Lower than the database's version,
            it undoes migrations with their Down sections, newest first.

    Raises:
        ValueError: If ``target`` is below 0 or beyond the newest migration.
        DatabaseError: If the database is at a version newer than any migration here, because a
            newer mail-archive wrote it.
        sqlite3.Error: If a migration fails. Nothing is changed.
    """
    latest = len(migrations)
    target = latest if target is None else target
    if not 0 <= target <= latest:
        raise ValueError(f"no schema version {target}: the newest is {latest}")
    if schema_version(connection) == target:
        return  # The usual case, which needs no write lock.
    with transaction(connection):
        current = schema_version(connection)  # Again, now that no one else can migrate.
        if current > latest:
            raise DatabaseError(
                f"the database is at schema version {current}, newer than this mail-archive "
                f"knows ({latest}), so a newer version wrote it"
            )
        while current < target:
            connection.executescript(migrations[current].up)
            current += 1
            connection.execute(f"PRAGMA user_version = {current:d}")
        while current > target:
            connection.executescript(migrations[current - 1].down)
            current -= 1
            connection.execute(f"PRAGMA user_version = {current:d}")


def connect(path: Path, schema: Schema, *, checkpoints: bool = True) -> sqlite3.Connection:
    """Open a database, set it up, and migrate it to the newest schema.

    The connection is in autocommit mode, with foreign keys enforced and a busy timeout of
    :data:`BUSY_TIMEOUT`. A WAL database uses ``synchronous = NORMAL``: a crash can lose the last
    transactions but never leaves the file inconsistent. A rollback-journal database, the
    vault's, uses ``synchronous = FULL`` and ``fullfsync``, so a commit that returns is on the
    disk itself; on macOS a plain fsync only reaches the drive's cache.

    A WAL database's log is checkpointed, as SQLite does by default, by the commit that leaves
    it over 1,000 pages, whichever connection's that is: the commit copies the log's pages into
    the database and flushes both to the disk before it returns, which on CI's runners took 2 to
    15 ms, and up to 590 ms on a slow disk (#439). A connection whose commits nothing should wait
    on, such as the TUI's data thread's, leaves that to another connection.

    Args:
        path: The file. Its directory must exist; the file is created if it doesn't.
        schema: Which kind of database it is.
        checkpoints: Whether this connection's commits checkpoint a WAL database's log. With
            False, another connection must, or the log grows until the last connection to the
            database closes.

    Returns:
        The connection, usable only by the thread that opened it.

    Raises:
        DatabaseError: If the schema is newer than this app, or the journal mode can't be set.
        sqlite3.Error: If the file can't be opened or migrated.
    """
    connection = sqlite3.connect(path, timeout=BUSY_TIMEOUT, autocommit=True)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        mode = connection.execute(f"PRAGMA journal_mode = {schema.journal_mode}").fetchone()[0]
        if mode != schema.journal_mode:
            raise DatabaseError(f"{path} can't use the {schema.journal_mode} journal mode")
        if schema.journal_mode == "wal":
            connection.execute("PRAGMA synchronous = NORMAL")
            if not checkpoints:
                connection.execute("PRAGMA wal_autocheckpoint = 0")
        else:
            connection.execute("PRAGMA synchronous = FULL")
            connection.execute("PRAGMA fullfsync = ON")  # Does nothing off macOS.
        migrate(connection, load_migrations(schema))
    except BaseException:
        connection.close()
        raise
    return connection


class Database:
    """A database file, with one connection for each thread that uses it.

    Each thread gets its own connection from :meth:`connection`, opened and migrated the first
    time that thread asks, and closes it with :meth:`close` when done, such as at the end of a
    worker.
    """

    def __init__(self, path: Path, schema: Schema) -> None:
        """Describe the database. Nothing is opened yet.

        Args:
            path: The file.
            schema: Which kind of database it is.
        """
        self.path = path
        self.schema = schema
        self._local = threading.local()

    def connection(self) -> sqlite3.Connection:
        """Return this thread's connection, opening it the first time.

        Returns:
            The connection.
        """
        connection: sqlite3.Connection | None = getattr(self._local, "connection", None)
        if connection is None:
            connection = connect(self.path, self.schema)
            self._local.connection = connection
        return connection

    def close(self) -> None:
        """Close this thread's connection, if it has one. Asking again opens a new one."""
        connection: sqlite3.Connection | None = getattr(self._local, "connection", None)
        if connection is not None:
            self._local.connection = None
            connection.close()
