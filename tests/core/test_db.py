"""The databases: connections, transactions and the migration runner (decisions D8)."""

import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from mail_archive.core.db import (
    BUSY_TIMEOUT,
    CACHE,
    Database,
    DatabaseError,
    Migration,
    connect,
    load_migrations,
    migrate,
    parse_migration,
    schema_version,
    transaction,
)


@pytest.fixture
def blank(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """An empty database file, opened as connect() opens one but not migrated.

    Yields:
        Its connection.
    """
    connection = sqlite3.connect(tmp_path / "blank.db", autocommit=True)
    yield connection
    connection.close()


def schema(connection: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """Describe every table, index and trigger in a database.

    Args:
        connection: The database.

    Returns:
        ``(type, name, sql)`` for each, sorted.
    """
    return sorted(
        connection.execute(
            "SELECT type, name, sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"
        ).fetchall()
    )


def test_every_cache_migration_applies_and_rolls_back(blank: sqlite3.Connection) -> None:
    """Each migration's Up and Down sections run, and Down leaves the schema as it found it."""
    migrations = load_migrations(CACHE)
    assert migrations, "the cache has no migrations"
    before = [schema(blank)]
    for migration in migrations:
        migrate(blank, migrations, migration.number)
        assert schema_version(blank) == migration.number
        before.append(schema(blank))
        assert before[-1] != before[-2], f"migration {migration.number} changed nothing"
    for migration in reversed(migrations):
        migrate(blank, migrations, migration.number - 1)
        assert schema_version(blank) == migration.number - 1
        assert schema(blank) == before[migration.number - 1]
    migrate(blank, migrations)
    assert schema(blank) == before[-1]


def test_the_first_cache_migration_creates_the_sync_tables(blank: sqlite3.Connection) -> None:
    """The initial schema holds accounts, folders and server messages, as strict tables."""
    migrate(blank, load_migrations(CACHE), 1)
    tables = {name for kind, name, _ in schema(blank) if kind == "table"}
    assert tables == {"accounts", "folders", "server_messages"}
    columns = {row[1] for row in blank.execute("PRAGMA table_info(server_messages)")}
    assert {
        "account",
        "folder_id",
        "uidvalidity",
        "uid",
        "identity",
        "message_id",
        "gm_msgid",
        "gm_thrid",
        "labels",
        "flags",
        "internal_date",
        "size",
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
        "present",
        "superseded",
    } <= columns
    with pytest.raises(sqlite3.IntegrityError):  # STRICT: types are checked.
        blank.execute("INSERT INTO accounts (id, last_complete_sweep) VALUES ('a', 'soon')")


#: A folder row as a complete sync leaves it: id, name, UIDVALIDITY.
FOLDER = (
    "INSERT INTO folders (id, account, name, selectable, swept, uidvalidity, uidnext, messages, "
    "highest_modseq, last_complete_sweep) VALUES (?, 'work', ?, 1, 1, ?, 9, 2, 40, 1)"
)

#: A header row: id, folder id, UID.
HEADER_ROW = (
    "INSERT INTO server_messages (id, account, folder_id, uidvalidity, uid, identity, flags, "
    "internal_date, size, to_names, to_addresses, cc_names, cc_addresses, has_attachment) "
    "VALUES (?, 'work', ?, 7, ?, 'mid:5:<a@example.com>', '[]', 0, 5, '[]', '[]', '[]', '[]', 0)"
)

#: A minimal row, which holds where its message is, its identity and size, and no headers: id,
#: folder id, UID.
MINIMAL_ROW = (
    "INSERT INTO server_messages (id, account, folder_id, uidvalidity, uid, identity, size, "
    "unreadable_headers) VALUES (?, 'work', ?, 7, ?, 'mid:5:<b@example.com>', 5, 1)"
)


def test_the_unreadable_headers_migration_keeps_every_row(blank: sqlite3.Connection) -> None:
    """0002 keeps every row, as a header row with its id, and still requires a header row's
    columns of every row but a minimal one."""
    migrations = load_migrations(CACHE)
    migrate(blank, migrations, 1)
    blank.execute("INSERT INTO accounts (id, last_complete_sweep) VALUES ('work', 1)")
    blank.execute(FOLDER, (1, "INBOX", 7))
    blank.execute(HEADER_ROW, (10, 1, 1))

    migrate(blank, migrations, 2)

    rows = blank.execute("SELECT id, uid, unreadable_headers, flags FROM server_messages")
    assert rows.fetchall() == [(10, 1, 0, "[]")]
    blank.execute(MINIMAL_ROW, (11, 1, 2))
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        blank.execute(
            "INSERT INTO server_messages (account, folder_id, uidvalidity, uid, size) "
            "VALUES ('work', 1, 7, 3, 5)"
        )


def test_rolling_back_minimal_rows_leaves_their_accounts_unswept(
    blank: sqlite3.Connection,
) -> None:
    """0001 has no room for a minimal row, so Down drops them, and what relied on them.

    Each stood for a message still on the server. Without it, its folder forgets its state, so
    the next sync looks in it again, and its account stops reading as completely swept, or that
    message could count as absent (decisions D9, invariant 3). Other folders keep theirs.
    """
    migrations = load_migrations(CACHE)
    migrate(blank, migrations, 2)
    blank.execute("INSERT INTO accounts (id, last_complete_sweep) VALUES ('work', 1)")
    blank.execute(FOLDER, (1, "INBOX", 7))
    blank.execute(FOLDER, (2, "Archive", 8))
    blank.execute(HEADER_ROW, (10, 1, 1))
    blank.execute(MINIMAL_ROW, (11, 1, 2))
    blank.execute(HEADER_ROW, (12, 2, 1))

    migrate(blank, migrations, 1)

    assert blank.execute("SELECT id FROM server_messages ORDER BY id").fetchall() == [(10,), (12,)]
    folders = blank.execute(
        "SELECT name, uidvalidity, uidnext, messages, highest_modseq, last_complete_sweep, stale "
        "FROM folders ORDER BY id"
    )
    assert folders.fetchall() == [
        ("INBOX", 7, None, None, None, None, 1),
        ("Archive", 8, 9, 2, 40, 1, 0),
    ]
    assert blank.execute("SELECT last_complete_sweep, dirty FROM accounts").fetchall() == [(1, 1)]


def test_the_cache_uses_wal_a_busy_timeout_and_foreign_keys(tmp_path: Path) -> None:
    """connect() sets the cache up as D8 says, and migrates it to the newest schema."""
    cache = connect(tmp_path / "cache.db", CACHE)
    try:
        assert cache.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert cache.execute("PRAGMA busy_timeout").fetchone() == (int(BUSY_TIMEOUT * 1000),)
        assert cache.execute("PRAGMA foreign_keys").fetchone() == (1,)
        assert cache.execute("PRAGMA synchronous").fetchone() == (1,)  # NORMAL
        assert schema_version(cache) == len(load_migrations(CACHE))
        assert cache.autocommit is True
    finally:
        cache.close()


def test_opening_again_changes_nothing(tmp_path: Path) -> None:
    """A migrated database is left alone, with no write lock taken."""
    connect(tmp_path / "cache.db", CACHE).close()
    cache = connect(tmp_path / "cache.db", CACHE)
    statements: list[str] = []
    cache.set_trace_callback(statements.append)
    try:
        migrate(cache, load_migrations(CACHE))
    finally:
        cache.close()
    assert statements == ["PRAGMA user_version"]


def test_a_failing_migration_changes_nothing(blank: sqlite3.Connection) -> None:
    """Migrations apply in one transaction, so a failure leaves the schema where it was."""
    migrations = (
        Migration(1, "good", "CREATE TABLE one (x INTEGER);", "DROP TABLE one;"),
        Migration(2, "bad", "CREATE TABLE two (x INTEGER); NOT SQL;", "DROP TABLE two;"),
    )
    with pytest.raises(sqlite3.OperationalError):
        migrate(blank, migrations)
    assert schema_version(blank) == 0
    assert schema(blank) == []
    assert not blank.in_transaction


def test_a_database_from_a_newer_version_is_refused(blank: sqlite3.Connection) -> None:
    """A schema newer than any migration here belongs to a newer mail-archive."""
    blank.execute("PRAGMA user_version = 99")
    with pytest.raises(DatabaseError, match="newer"):
        migrate(blank, load_migrations(CACHE))
    assert schema_version(blank) == 99


def test_a_target_beyond_the_migrations_is_refused(blank: sqlite3.Connection) -> None:
    """There is no version to migrate to past the newest, or below 0."""
    for target in (-1, len(load_migrations(CACHE)) + 1):
        with pytest.raises(ValueError, match="schema version"):
            migrate(blank, load_migrations(CACHE), target)


def test_a_migration_file_is_read_into_its_sections() -> None:
    """The text before Up is ignored; Up and Down are kept, trimmed."""
    migration = parse_migration(
        "0007_add_tags.sql",
        "-- Tags.\n\n-- Up\nCREATE TABLE tags (x);\n\n-- Down\nDROP TABLE tags;\n",
    )
    assert migration == Migration(7, "add_tags", "CREATE TABLE tags (x);", "DROP TABLE tags;")


@pytest.mark.parametrize(
    ("name", "text", "problem"),
    [
        ("7_tags.sql", "-- Up\nA;\n-- Down\nB;\n", "name"),
        ("0007_Tags.sql", "-- Up\nA;\n-- Down\nB;\n", "name"),
        ("0007_tags.txt", "-- Up\nA;\n-- Down\nB;\n", "name"),
        ("0007_tags.sql", "CREATE TABLE tags (x);\n", "Up"),
        ("0007_tags.sql", "-- Down\nB;\n-- Up\nA;\n", "Up"),
        ("0007_tags.sql", "-- Up\nA;\n-- Up\nA;\n-- Down\nB;\n", "Up"),
        ("0007_tags.sql", "-- Up\n\n-- Down\nB;\n", "empty"),
        ("0007_tags.sql", "-- Up\nA;\n-- Down\n", "empty"),
    ],
)
def test_a_malformed_migration_file_is_refused(name: str, text: str, problem: str) -> None:
    """A bad name, missing or misordered sections, and empty sections are all errors."""
    with pytest.raises(DatabaseError, match=problem):
        parse_migration(name, text)


def test_a_transaction_commits_when_the_block_ends(blank: sqlite3.Connection) -> None:
    """The writes in the block land together."""
    blank.execute("CREATE TABLE t (x INTEGER)")
    with transaction(blank):
        blank.execute("INSERT INTO t VALUES (1)")
        blank.execute("INSERT INTO t VALUES (2)")
    assert blank.execute("SELECT count(*) FROM t").fetchone() == (2,)


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_a_transaction_rolls_back_on_any_exception(
    blank: sqlite3.Connection, error: type[BaseException]
) -> None:
    """An exception, Ctrl-C included, undoes the block's writes and passes on."""
    blank.execute("CREATE TABLE t (x INTEGER)")
    with pytest.raises(error):
        with transaction(blank):
            blank.execute("INSERT INTO t VALUES (1)")
            raise error
    assert blank.execute("SELECT count(*) FROM t").fetchone() == (0,)
    assert not blank.in_transaction


class InterruptedAfterBegin(sqlite3.Connection):
    """A connection where Ctrl-C lands just as BEGIN IMMEDIATE returns."""

    def execute(self, sql: str, *args: object) -> sqlite3.Cursor:
        """Run a statement, then raise KeyboardInterrupt if it began a transaction.

        Args:
            sql: The statement.
            *args: Its parameters.

        Returns:
            The cursor.

        Raises:
            KeyboardInterrupt: Just after BEGIN IMMEDIATE.
        """
        cursor = super().execute(sql, *args)
        if sql == "BEGIN IMMEDIATE":
            raise KeyboardInterrupt
        return cursor


def test_ctrl_c_just_after_begin_leaves_no_transaction_open(tmp_path: Path) -> None:
    """A connection that lives on, as the TUI's do, isn't left holding the write lock."""
    connection = sqlite3.connect(
        tmp_path / "blank.db", autocommit=True, factory=InterruptedAfterBegin
    )
    try:
        with pytest.raises(KeyboardInterrupt):
            with transaction(connection):
                pytest.fail("the block never runs")
        assert not connection.in_transaction
    finally:
        connection.close()


def test_each_thread_gets_its_own_connection(tmp_path: Path) -> None:
    """A Database hands each thread one connection of its own, and the same one each time."""
    database = Database(tmp_path / "cache.db", CACHE)
    main = database.connection()
    assert database.connection() is main
    seen: list[int] = []

    def worker() -> None:
        connection = database.connection()
        assert connection is database.connection()
        connection.execute("SELECT count(*) FROM folders").fetchone()
        seen.append(id(connection))
        database.close()

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    assert seen and seen[0] != id(main)
    database.close()
    assert database.connection() is not main
    database.close()
