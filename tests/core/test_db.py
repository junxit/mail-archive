"""The databases: connections, transactions and the migration runner (decisions D8)."""

import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from mail_archive.core.db import (
    BUSY_TIMEOUT,
    CACHE,
    VAULT,
    Database,
    DatabaseError,
    Migration,
    Schema,
    cache_transaction,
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

    Foreign keys are on, as connect() turns them on before it migrates, so migrations run here
    as they do in the app.

    Yields:
        Its connection.
    """
    connection = sqlite3.connect(tmp_path / "blank.db", autocommit=True)
    connection.execute("PRAGMA foreign_keys = ON")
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


#: Migrations that only repair a database an earlier build made, so that one the migrations
#: before them made as they are now gains nothing: vault 0003 makes 0002's indexes again (#6).
REPAIRS = {(VAULT, 3)}


@pytest.mark.parametrize("kind", [CACHE, VAULT], ids=["cache", "vault"])
def test_every_migration_applies_and_rolls_back(blank: sqlite3.Connection, kind: Schema) -> None:
    """Each migration's Up and Down sections run, and Down leaves the schema as it found it.

    Each changes the schema, but for a repair, which changes nothing in a new database.
    """
    migrations = load_migrations(kind)
    assert migrations, f"the {kind.name} has no migrations"
    before = [schema(blank)]
    for migration in migrations:
        migrate(blank, migrations, migration.number)
        assert schema_version(blank) == migration.number
        before.append(schema(blank))
        if (kind, migration.number) in REPAIRS:
            assert before[-1] == before[-2], f"repair {migration.number} changed a new database"
        else:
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


#: Every column 0001 gives server_messages, in order.
COLUMNS_0001 = (
    "id",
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
)

#: A row of 0001's server_messages, a value for each of its 29 columns.
ROW_0001 = (
    "INSERT INTO server_messages VALUES "
    "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)

#: Header rows as 0001 holds them: every column filled; every column that can be NULL left
#: NULL, in a row no longer present; and the largest numbers IMAP has, a date before 1970 and
#: empty text, in another folder.
ROWS_0001 = [
    (
        10, "work", 1, 7, 1, "gm:1800000000000000001", "<a@example.com>",
        1800000000000000001, 1800000000000000002, '["Receipts"]', '["$Forwarded"]',
        1790000000, 1234, "Café menu", "Boulangerie Léa", "news@lea.example.net",
        '["Ines Moreau",null]', '["ines@example.com","tobias@example.org"]', "[]", "[]",
        1789990000, 1, "<b@example.com>", "<b@example.com> <c@example.com>",
        "<mailto:leave@example.com>", "bulk", "auto-generated", 1, 0,
    ),
    (
        11, "work", 1, 7, 2, None, None, None, None, None, "[]", 0, 0, None, None, None,
        "[]", "[]", "[]", "[]", None, 0, None, None, None, None, None, 0, 1,
    ),
    (
        12, "work", 2, 4294967295, 4294967295, "mid:2147483648:<c@example.com>",
        "<c@example.com>", None, None, None, "[]", 4102444800, 2147483648, "", "", "",
        '[""]', '[""]', '[""]', '[""]', -86400, 0, "", "", "", "", "", 1, 0,
    ),
]  # fmt: skip


def stored(connection: sqlite3.Connection) -> list[dict[str, tuple[object, str]]]:
    """Read every message row in 0001's columns, each value with its storage class.

    Python's sqlite3 returns each storage class as a type of its own: NULL as None, INTEGER as
    int, REAL as float, TEXT as str and BLOB as bytes. So a value kept under another class
    reads differently here, as typeof() would show, even where == can't tell, as for 1 and 1.0.

    Args:
        connection: The database.

    Returns:
        Each row's values and their types' names, by column, in order of id.
    """
    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row
    rows = cursor.execute("SELECT * FROM server_messages ORDER BY id").fetchall()
    return [{name: (row[name], type(row[name]).__name__) for name in COLUMNS_0001} for row in rows]


def assert_consistent(connection: sqlite3.Connection) -> None:
    """Check that a database passes its integrity check, and that its foreign keys hold.

    Args:
        connection: The database.
    """
    assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_the_unreadable_headers_migration_keeps_every_row(blank: sqlite3.Connection) -> None:
    """0002 keeps every row exactly, as a header row, and its Down section puts them back.

    Each of 0001's columns keeps its value and its storage class, with foreign keys on, as
    connect() has them, and the database stays consistent both ways. 0002 still requires a
    header row's columns of every row but a minimal one, and Down drops the minimal rows alone.
    """
    migrations = load_migrations(CACHE)
    migrate(blank, migrations, 1)
    columns = blank.execute("PRAGMA table_info(server_messages)").fetchall()
    assert tuple(column[1] for column in columns) == COLUMNS_0001
    blank.execute("INSERT INTO accounts (id, last_complete_sweep) VALUES ('work', 1)")
    blank.execute(FOLDER, (1, "INBOX", 7))
    blank.execute(FOLDER, (2, "Archive", 4294967295))
    blank.executemany(ROW_0001, ROWS_0001)
    before = stored(blank)
    assert [row["id"] for row in before] == [(10, "int"), (11, "int"), (12, "int")]

    migrate(blank, migrations, 2)

    assert stored(blank) == before
    flags = blank.execute("SELECT unreadable_headers FROM server_messages").fetchall()
    assert flags == [(0,), (0,), (0,)]
    assert_consistent(blank)
    blank.execute(MINIMAL_ROW, (13, 1, 3))
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        blank.execute(
            "INSERT INTO server_messages (account, folder_id, uidvalidity, uid, size) "
            "VALUES ('work', 1, 7, 4, 5)"
        )

    migrate(blank, migrations, 1)

    assert stored(blank) == before
    assert_consistent(blank)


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


#: The columns that only a header row fills, each with a value of its type.
HEADER_ONLY = {
    "gm_thrid": 7,
    "labels": "[]",
    "flags": "[]",
    "internal_date": 0,
    "subject": "Hello",
    "from_name": "Ines Moreau",
    "from_address": "ines@example.com",
    "to_names": "[]",
    "to_addresses": "[]",
    "cc_names": "[]",
    "cc_addresses": "[]",
    "date": 0,
    "has_attachment": 0,
    "in_reply_to": "<a@example.com>",
    "refs": "<a@example.com>",
    "list_unsubscribe": "<mailto:leave@example.com>",
    "precedence": "bulk",
    "auto_submitted": "auto-generated",
}

#: The columns a minimal row holds.
MINIMAL_COLUMNS = {
    "id",
    "account",
    "folder_id",
    "uidvalidity",
    "uid",
    "identity",
    "message_id",
    "gm_msgid",
    "size",
    "unreadable_headers",
    "present",
    "superseded",
}

#: A minimal row, with a value by name for its UID and each column that only a header row fills.
MINIMAL_ROW_WITH = (
    "INSERT INTO server_messages (account, folder_id, uidvalidity, uid, identity, size, "
    "unreadable_headers, gm_thrid, labels, flags, internal_date, subject, from_name, "
    "from_address, to_names, to_addresses, cc_names, cc_addresses, date, has_attachment, "
    "in_reply_to, refs, list_unsubscribe, precedence, auto_submitted) "
    "VALUES ('work', 1, 7, :uid, 'mid:5:<b@example.com>', 5, 1, :gm_thrid, :labels, :flags, "
    ":internal_date, :subject, :from_name, :from_address, :to_names, :to_addresses, :cc_names, "
    ":cc_addresses, :date, :has_attachment, :in_reply_to, :refs, :list_unsubscribe, "
    ":precedence, :auto_submitted)"
)


def test_a_minimal_row_holds_none_of_a_header_rows_columns(blank: sqlite3.Connection) -> None:
    """0002 refuses a minimal row with any column filled that only a header row fills.

    The migration says a minimal row leaves them NULL, and #6 and the TUI rely on that. Nor can
    unreadable_headers be anything but 0 or 1.
    """
    migrate(blank, load_migrations(CACHE), 2)
    blank.execute("INSERT INTO accounts (id) VALUES ('work')")
    blank.execute(FOLDER, (1, "INBOX", 7))
    names = {column[1] for column in blank.execute("PRAGMA table_info(server_messages)")}
    assert names - MINIMAL_COLUMNS == set(HEADER_ONLY)
    blank.execute(MINIMAL_ROW_WITH, {"uid": 1, **dict.fromkeys(HEADER_ONLY)})

    for uid, (column, value) in enumerate(HEADER_ONLY.items(), start=2):
        with pytest.raises(sqlite3.IntegrityError, match="unreadable_headers = 0 OR"):
            blank.execute(
                MINIMAL_ROW_WITH, {"uid": uid, **dict.fromkeys(HEADER_ONLY), column: value}
            )
    for flag in (-1, 2, 7):
        with pytest.raises(sqlite3.IntegrityError, match=r"unreadable_headers IN \(0, 1\)"):
            blank.execute(
                "INSERT INTO server_messages (account, folder_id, uidvalidity, uid, size, "
                "unreadable_headers) VALUES ('work', 1, 7, 99, 5, ?)",
                (flag,),
            )

    assert blank.execute("SELECT uid FROM server_messages").fetchall() == [(1,)]


def test_the_first_vault_migration_creates_the_custody_tables(blank: sqlite3.Connection) -> None:
    """Folders, provenance rows, retired accounts and the job journal, as strict tables."""
    migrate(blank, load_migrations(VAULT), 1)
    tables = {name for kind, name, _ in schema(blank) if kind == "table"}
    assert tables == {"folders", "messages", "retired_accounts", "jobs", "job_items"}
    columns = {row[1] for row in blank.execute("PRAGMA table_info(retired_accounts)")}
    assert columns == {"account", "host", "username", "retired_at"}
    columns = {row[1] for row in blank.execute("PRAGMA table_info(messages)")}
    assert {
        "account",
        "folder_id",
        "uidvalidity",
        "uid",
        "gm_msgid",
        "message_id",
        "identity",
        "rfc822_size",
        "size",
        "sha256",
        "file_name",
        "internal_date",
        "labels",
        "archived_at",
        "server_gone_at",
        "missing_since",
    } <= columns
    with pytest.raises(sqlite3.IntegrityError):  # STRICT: types are checked.
        blank.execute(
            "INSERT INTO jobs (kind, account, params, created_at, updated_at) "
            "VALUES ('archive', 'a', '{}', 'now', 1)"
        )


#: Vault migration 0002's Up as this pull request's first commit had it, before 0002 changed in
#: place (#6): what a vault.db that commit's build made holds at version 2.
FIRST_VAULT_0002 = """
ALTER TABLE messages ADD COLUMN backed_up_at INTEGER;
CREATE INDEX folders_by_name ON folders (account, name) WHERE name IS NOT NULL;
CREATE INDEX job_items_by_message ON job_items (folder, uidvalidity, uid) WHERE state = 'done';
CREATE INDEX job_items_by_copy ON job_items (message) WHERE state = 'done';
"""


@pytest.mark.parametrize(
    "earlier",
    [FIRST_VAULT_0002, "ALTER TABLE messages ADD COLUMN backed_up_at INTEGER;"],
    ids=["first-commit", "no-indexes"],
)
def test_a_vault_db_at_version_2_without_0002s_indexes_gets_them(
    blank: sqlite3.Connection, tmp_path: Path, earlier: str
) -> None:
    """Opening a vault.db at version 2 that lacks the indexes 0002 adds now, as an earlier
    commit of #6's pull request left one, gives it them through 0003, each as 0002 defines it,
    so it ends up as a new vault.db does."""
    migrate(blank, load_migrations(VAULT), 1)
    blank.executescript(earlier)
    blank.execute("PRAGMA user_version = 2")
    indexes = {name for kind, name, _ in schema(blank) if kind == "index"}
    assert not indexes & {
        "messages_without_identity",
        "messages_backed_up",
        "messages_by_date",
        "messages_undated",
    }

    connect(tmp_path / "blank.db", VAULT).close()

    assert schema_version(blank) == len(load_migrations(VAULT))
    with closing(connect(tmp_path / "new.db", VAULT)) as new:
        assert schema(blank) == schema(new)


def test_the_bytes_migration_indexes_an_existing_vault_db_and_keeps_every_row(
    blank: sqlite3.Connection,
) -> None:
    """0005 applies to a vault.db at version 4 with mail and a journal in it: it adds the index
    of each account's sha256 that the archive finds bytes in any folder by (#90), and keeps
    every row. Its Down section takes the index away again, and keeps every row too."""
    migrations = load_migrations(VAULT)
    migrate(blank, migrations, 4)
    blank.execute(
        "INSERT INTO folders (id, account, segments, name, path, path_key) "
        """VALUES (1, 'work', '["INBOX"]', 'INBOX', 'INBOX', 'inbox')"""
    )
    blank.execute(
        "INSERT INTO messages (id, account, folder_id, uidvalidity, uid, size, sha256, "
        "file_name, archived_at) VALUES (1, 'work', 1, 7, 1, 10, ?, '7-1:2,S.eml', 1)",
        ("ab" * 32,),
    )
    blank.execute(
        "INSERT INTO jobs (id, kind, account, params, created_at, updated_at) "
        "VALUES (1, 'archive', 'work', '{}', 1, 1)"
    )
    blank.execute(
        "INSERT INTO job_items (job_id, folder, uidvalidity, uid, size) "
        "VALUES (1, 'Archive', 9, 4, 10)"
    )
    blank.execute("UPDATE job_items SET state = 'done', message = 1")
    tables = ("folders", "messages", "jobs", "job_items")

    def contents() -> list[list[tuple]]:
        return [blank.execute(f"SELECT * FROM {table}").fetchall() for table in tables]  # noqa: S608

    def indexes() -> set[str]:
        return {name for kind, name, _ in schema(blank) if kind == "index"}

    before = contents()
    assert "messages_by_account_sha256" not in indexes()

    migrate(blank, migrations, 5)

    assert "messages_by_account_sha256" in indexes()
    assert contents() == before
    assert_consistent(blank)

    migrate(blank, migrations, 4)

    assert "messages_by_account_sha256" not in indexes()
    assert contents() == before
    assert_consistent(blank)


def test_the_removed_mail_migration_round_trips_on_a_vault_db_with_bin_entries(
    blank: sqlite3.Connection, tmp_path: Path
) -> None:
    """0008 applies to a vault.db at version 7 with mail, a journal and a bin entry in it, and
    adds the table of what the user has removed from the vault (#124). Its Down section drops
    that table, records and all, and keeps every other row; Up again leaves the schema as a new
    vault.db has it."""
    migrations = load_migrations(VAULT)
    migrate(blank, migrations, 7)
    blank.execute(
        "INSERT INTO folders (id, account, segments, name, path, path_key) "
        """VALUES (1, 'work', '["INBOX"]', 'INBOX', 'INBOX', 'inbox')"""
    )
    blank.execute(
        "INSERT INTO messages (id, account, folder_id, uidvalidity, uid, size, sha256, "
        "file_name, archived_at) VALUES (1, 'work', 1, 7, 1, 10, ?, '7-1:2,S.eml', 1)",
        ("ab" * 32,),
    )
    blank.execute(
        "INSERT INTO jobs (id, kind, account, params, created_at, updated_at) "
        "VALUES (1, 'archive', 'work', '{}', 1, 1)"
    )
    blank.execute(
        "INSERT INTO job_items (id, job_id, folder, uidvalidity, uid, size, state, message) "
        "VALUES (1, 1, 'Archive', 9, 4, 10, 'done', 1)"
    )
    blank.execute(
        "INSERT INTO bin (id, reason, state, account, path, size, sha256, removed_at, "
        "message_row, message, links) VALUES (1, 'removed', 'held', 'work', ?, 10, ?, 1, 2, ?, ?)",
        ("Maildir/work/INBOX/cur/7-2:2,S.eml", "cd" * 32, '{"id":2}', "[1]"),
    )
    tables = ("folders", "messages", "jobs", "job_items", "bin")

    def contents() -> list[list[tuple]]:
        return [blank.execute(f"SELECT * FROM {table}").fetchall() for table in tables]  # noqa: S608

    def named() -> set[str]:
        return {name for _, name, _ in schema(blank)}

    before = contents()
    assert "removed_mail" not in named()

    migrate(blank, migrations, 8)

    assert {"removed_mail", "removed_mail_by_account", "removed_mail_by_entry"} <= named()
    columns = {row[1] for row in blank.execute("PRAGMA table_info(removed_mail)")}
    assert columns == {
        "id",
        "entry",
        "account",
        "segments",
        "uidvalidity",
        "uid",
        "gm_msgid",
        "removed_at",
    }
    blank.execute(
        "INSERT INTO removed_mail (entry, account, segments, uidvalidity, uid, gm_msgid, "
        """removed_at) VALUES (1, 'work', '["INBOX"]', 7, 2, NULL, 1)"""
    )
    blank.execute(
        "INSERT INTO removed_mail (entry, account, segments, uidvalidity, uid, gm_msgid, "
        """removed_at) VALUES (1, 'work', '["Archive"]', 9, 4, 101, 1)"""
    )
    with pytest.raises(sqlite3.IntegrityError):  # STRICT: types are checked.
        blank.execute(
            "INSERT INTO removed_mail (entry, account, segments, uidvalidity, uid, removed_at) "
            """VALUES (1, 'work', '["INBOX"]', 7, 'two', 1)"""
        )
    assert contents() == before
    assert_consistent(blank)

    migrate(blank, migrations, 7)

    assert "removed_mail" not in named()
    assert contents() == before
    assert_consistent(blank)

    migrate(blank, migrations, 8)

    assert blank.execute("SELECT count(*) FROM removed_mail").fetchone() == (0,)
    assert contents() == before
    assert_consistent(blank)
    migrate(blank, migrations)
    with closing(connect(tmp_path / "new.db", VAULT)) as new:
        assert schema(blank) == schema(new)


def test_the_purge_cut_short_migration_round_trips_keeping_every_bin_row(
    blank: sqlite3.Connection, tmp_path: Path
) -> None:
    """The migration that marks a vault bin entry whose purge was cut short (#180) applies to a
    vault.db at the one before it, with an entry in each state in its bin and a deleted-mail row
    that links one: it keeps every row as it was, each entry unmarked, and the column takes 0
    or 1 alone, which purge's lookup finds by its index. Down drops the column and its index,
    marks and all, and keeps every row; Up again leaves the schema as a new vault.db has it."""
    migrations = load_migrations(VAULT)
    number = next(each.number for each in migrations if each.name == "bin_purge_cut_short")
    migrate(blank, migrations, number - 1)
    path = "Maildir/work/INBOX/cur/7-{}:2,S.eml"
    blank.executemany(
        "INSERT INTO bin (id, reason, state, account, path, size, sha256, removed_at, written, "
        "message_row, message, links, note) VALUES (?, ?, ?, 'work', ?, 10, ?, ?, ?, ?, ?, ?, ?)",
        [
            (1, "removed", "held", path.format(1), "ab" * 32, 1, 0, 9, '{"id":9}', "[1]", None),
            (2, "removed", "purging", path.format(2), "cd" * 32, 2, 0, None, None, None, None),
            (3, "draft", "moving", path.format(3), "ef" * 32, 3, 0, None, None, None, '{"r":2}'),
            (4, "deleted", "restoring", path.format(4), "01" * 32, 4, 1, None, None, None, None),
        ],
    )
    blank.execute(
        "INSERT INTO deleted_mail (account, folder, uidvalidity, uid, flags, deleted_at, "
        "bin_entry, in_vault) VALUES ('work', 'INBOX', 7, 4, '[]', 4, 4, 0)"
    )

    def bins() -> list[tuple]:
        return blank.execute("SELECT * FROM bin ORDER BY id").fetchall()

    def deleted() -> list[tuple]:
        return blank.execute("SELECT * FROM deleted_mail ORDER BY id").fetchall()

    def indexes() -> set[str]:
        return {name for kind, name, _ in schema(blank) if kind == "index"}

    kept, linked = bins(), deleted()
    assert "bin_purge_cut_short" not in indexes()

    migrate(blank, migrations, number)

    assert bins() == [(*row, 0) for row in kept]
    assert deleted() == linked
    assert "bin_purge_cut_short" in indexes()
    for wrong in (2, None, "yes"):  # CHECK, NOT NULL and STRICT: 0 or 1 alone.
        with pytest.raises(sqlite3.IntegrityError):
            blank.execute("UPDATE bin SET purge_cut_short = ? WHERE id = 1", (wrong,))
    blank.execute("UPDATE bin SET purge_cut_short = 1 WHERE id = 1")
    looked_up = blank.execute(
        "SELECT id FROM bin INDEXED BY bin_purge_cut_short "
        "WHERE purge_cut_short = 1 AND state = 'held' ORDER BY removed_at, id"
    )
    assert looked_up.fetchall() == [(1,)]
    assert_consistent(blank)

    migrate(blank, migrations, number - 1)

    assert bins() == kept
    assert deleted() == linked
    assert "bin_purge_cut_short" not in indexes()
    assert_consistent(blank)

    migrate(blank, migrations, number)

    assert bins() == [(*row, 0) for row in kept]
    migrate(blank, migrations)
    with closing(connect(tmp_path / "new.db", VAULT)) as new:
        assert schema(blank) == schema(new)


def test_the_vault_uses_a_rollback_journal_and_full_syncs(tmp_path: Path) -> None:
    """vault.db is safe on an external drive, and a commit reaches the disk itself (D8)."""
    vault = connect(tmp_path / "vault.db", VAULT)
    try:
        assert vault.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert vault.execute("PRAGMA synchronous").fetchone() == (2,)  # FULL
        assert vault.execute("PRAGMA fullfsync").fetchone() == (1,)
        assert vault.execute("PRAGMA foreign_keys").fetchone() == (1,)
        assert schema_version(vault) == len(load_migrations(VAULT))
    finally:
        vault.close()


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


@pytest.mark.parametrize("checkpoints", [True, False])
def test_a_commit_that_fills_the_log_checkpoints_it_unless_left_to_another_connection(
    tmp_path: Path, checkpoints: bool
) -> None:
    """A commit that takes the cache's log past 1,000 pages copies it into the database file
    before it returns, as SQLite does by default; on a connection opened with
    ``checkpoints=False``, as the TUI's data thread's is, it leaves the log as it is until
    another connection checkpoints it (#439)."""
    path = tmp_path / "cache.db"
    with closing(connect(path, CACHE, checkpoints=checkpoints)) as cache:
        assert cache.execute("PRAGMA wal_autocheckpoint").fetchone() == (
            (1000,) if checkpoints else (0,)
        )
        size = path.stat().st_size
        with transaction(cache):  # About 1,200 pages of 4 KiB.
            cache.execute("INSERT INTO ui_state (key, value) VALUES ('big', ?)", ("x" * 5_000_000,))
        assert (path.stat().st_size > size) is checkpoints
        with closing(connect(path, CACHE)) as other:
            other.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        assert path.stat().st_size > size


def test_the_header_retry_migration_adds_a_stamp_and_keeps_every_folder(
    blank: sqlite3.Connection,
) -> None:
    """0003 gives every folder an empty retry stamp, and its Down section takes it away again.

    Every folder keeps the rest of its state both ways, and so do the messages, minimal rows
    included. The database stays consistent both ways.
    """
    migrations = load_migrations(CACHE)
    migrate(blank, migrations, 2)
    blank.execute("INSERT INTO accounts (id, last_complete_sweep) VALUES ('work', 1)")
    blank.execute(FOLDER, (1, "INBOX", 7))
    blank.execute(FOLDER, (2, "Archive", 8))
    blank.execute(HEADER_ROW, (10, 1, 1))
    blank.execute(MINIMAL_ROW, (11, 1, 2))
    folders = blank.execute("SELECT * FROM folders ORDER BY id").fetchall()
    rows = blank.execute("SELECT * FROM server_messages ORDER BY id").fetchall()

    migrate(blank, migrations, 3)

    assert blank.execute("SELECT * FROM folders ORDER BY id").fetchall() == [
        (*folder, None) for folder in folders
    ]
    assert blank.execute("SELECT * FROM server_messages ORDER BY id").fetchall() == rows
    assert_consistent(blank)
    blank.execute("UPDATE folders SET last_header_retry = 1790000000 WHERE id = 1")

    migrate(blank, migrations, 2)

    assert blank.execute("SELECT * FROM folders ORDER BY id").fetchall() == folders
    assert blank.execute("SELECT * FROM server_messages ORDER BY id").fetchall() == rows
    assert_consistent(blank)


def test_the_link_migration_adds_what_is_known_of_bytes_and_keeps_every_row(
    blank: sqlite3.Connection,
) -> None:
    """0005 gives every row no sha256 and no renumbered mark, and its Down section takes both
    away again; every row keeps the rest both ways, a minimal row included (#78)."""
    migrations = load_migrations(CACHE)
    migrate(blank, migrations, 4)
    blank.execute("INSERT INTO accounts (id, last_complete_sweep) VALUES ('work', 1)")
    blank.execute(FOLDER, (1, "INBOX", 7))
    blank.execute(HEADER_ROW, (10, 1, 1))
    blank.execute(MINIMAL_ROW, (11, 1, 2))
    rows = blank.execute("SELECT * FROM server_messages ORDER BY id").fetchall()

    migrate(blank, migrations, 5)

    assert blank.execute("SELECT * FROM server_messages ORDER BY id").fetchall() == [
        (*row, None, 0) for row in rows
    ]
    assert_consistent(blank)
    blank.execute(
        "UPDATE server_messages SET sha256 = ?, renumbered = 1 WHERE id = 10", ("ab" * 32,)
    )

    migrate(blank, migrations, 4)

    assert blank.execute("SELECT * FROM server_messages ORDER BY id").fetchall() == rows
    assert_consistent(blank)


def test_the_ui_state_migration_makes_its_table_and_keeps_every_row(
    blank: sqlite3.Connection,
) -> None:
    """0006 makes ui_state, a strict table of one text value per key, for the TUI's state on
    this machine (#91, D19), and its Down section drops it; the cache's rows stay both ways."""
    migrations = load_migrations(CACHE)
    migrate(blank, migrations, 5)
    blank.execute("INSERT INTO accounts (id, last_complete_sweep) VALUES ('work', 1)")
    blank.execute(FOLDER, (1, "INBOX", 7))
    blank.execute(HEADER_ROW, (10, 1, 1))
    rows = blank.execute("SELECT * FROM server_messages ORDER BY id").fetchall()

    migrate(blank, migrations, 6)

    # Each column's name, type, NOT NULL and place in the primary key.
    columns = [(c[1], c[2], c[3], c[5]) for c in blank.execute("PRAGMA table_info(ui_state)")]
    assert columns == [("key", "TEXT", 1, 1), ("value", "TEXT", 1, 0)]
    blank.execute("INSERT INTO ui_state (key, value) VALUES ('scope', 'vault')")
    # A second value for a key, no key, no value, and a value that isn't text (STRICT).
    for key, value in (("scope", "server"), (None, "vault"), ("panes", None), ("panes", b"30")):
        with pytest.raises(sqlite3.IntegrityError):
            blank.execute("INSERT INTO ui_state (key, value) VALUES (?, ?)", (key, value))
    assert blank.execute("SELECT * FROM ui_state").fetchall() == [("scope", "vault")]
    assert blank.execute("SELECT * FROM server_messages ORDER BY id").fetchall() == rows
    assert_consistent(blank)

    migrate(blank, migrations, 5)

    assert "ui_state" not in {name for kind, name, _ in schema(blank) if kind == "table"}
    assert blank.execute("SELECT * FROM server_messages ORDER BY id").fetchall() == rows
    assert_consistent(blank)


#: A row of bodies, indexed from a message's bytes: id, identity, folder, UIDVALIDITY, UID and
#: sha256, one key of the three.
BODY_ROW = (
    "INSERT INTO bodies (id, account, identity, folder, uidvalidity, uid, sha256, source, "
    "subject, has_attachment, indexed_at) VALUES (?, 'work', ?, ?, ?, ?, ?, 2, 'Plans', 0, 1)"
)


def test_the_vault_threads_migration_drops_only_bodies_no_cache_row_is_a_copy_of(
    blank: sqlite3.Connection,
) -> None:
    """0008 gives bodies threading headers, a thread and a mark for the next update, all empty
    for the bodies it keeps: those of mail a header cache row is a copy of, by identity or by
    the folder, UIDVALIDITY and UID it came from. The others, of mail only in the vault, hold
    no threading headers, so it deletes them, their search index rows too, for the next indexing
    to read their files again (#103). Its Down section keeps every row it kept."""
    migrations = load_migrations(CACHE)
    migrate(blank, migrations, 7)
    blank.execute("INSERT INTO accounts (id, last_complete_sweep) VALUES ('work', 1)")
    blank.execute(FOLDER, (1, "INBOX", 7))
    blank.execute(HEADER_ROW, (10, 1, 1))
    blank.execute(BODY_ROW, (20, "mid:5:<a@example.com>", None, None, None, None))
    blank.execute(BODY_ROW, (21, None, "INBOX", 7, 1, None))
    blank.execute(BODY_ROW, (22, "mid:9:<gone@example.com>", None, None, None, None))
    blank.execute(BODY_ROW, (23, None, "INBOX", 7, 2, None))
    blank.execute(BODY_ROW, (24, None, None, None, None, "ab" * 32))
    for body_id in range(20, 25):
        blank.execute(
            "INSERT INTO body_index (rowid, subject, body) VALUES (?, 'Plans', 'Brisket')",
            (body_id,),
        )
    kept = blank.execute("SELECT * FROM bodies WHERE id IN (20, 21) ORDER BY id").fetchall()

    migrate(blank, migrations, 8)

    assert blank.execute("SELECT * FROM bodies ORDER BY id").fetchall() == [
        (*row, None, None, None, None, 0) for row in kept
    ]
    found = blank.execute("SELECT rowid FROM body_index WHERE body_index MATCH 'brisket'")
    assert [rowid for (rowid,) in found] == [20, 21]
    assert_consistent(blank)

    migrate(blank, migrations, 7)

    assert blank.execute("SELECT * FROM bodies ORDER BY id").fetchall() == kept
    assert_consistent(blank)


#: What 0010 lets a minimal row keep of its header for threading it (#136), by column.
THREADING = {
    "minimal_in_reply_to": "<a@example.com>",
    "minimal_refs": "<a@example.com>",
    "minimal_date": 1_790_000_000,
}


def test_the_minimal_row_threads_migration_keeps_them_to_minimal_rows(
    blank: sqlite3.Connection,
) -> None:
    """0010 keeps every row as it was, and adds columns that let a minimal row keep what its
    header says for threading it, each of which a header row must leave empty, its own columns
    saying it (#136). Its Down section drops them, and the rows that held any lose their
    threads, for the next update to thread them as 0009 does; every other row stays as it was."""
    migrations = load_migrations(CACHE)
    migrate(blank, migrations, 9)
    blank.execute("INSERT INTO accounts (id) VALUES ('work')")
    blank.execute(FOLDER, (1, "INBOX", 7))
    blank.execute("INSERT INTO threads (id, account) VALUES (3, 'work')")
    blank.execute(HEADER_ROW, (10, 1, 1))
    blank.execute(MINIMAL_ROW, (11, 1, 2))
    blank.execute("UPDATE server_messages SET thread = 3")
    kept = blank.execute("SELECT * FROM server_messages ORDER BY id").fetchall()

    migrate(blank, migrations, 10)

    assert blank.execute("SELECT * FROM server_messages ORDER BY id").fetchall() == [
        (*row, None, None, None) for row in kept
    ]
    blank.execute(MINIMAL_ROW, (12, 1, 3))
    blank.execute(
        "UPDATE server_messages SET thread = 3, minimal_in_reply_to = :minimal_in_reply_to, "
        "minimal_refs = :minimal_refs, minimal_date = :minimal_date WHERE id = 12",
        THREADING,
    )
    for column, value in THREADING.items():
        with pytest.raises(sqlite3.IntegrityError, match=f"unreadable_headers = 1 OR {column}"):
            blank.execute(f"UPDATE server_messages SET {column} = ? WHERE id = 10", (value,))  # noqa: S608
    assert_consistent(blank)

    migrate(blank, migrations, 9)

    assert blank.execute("SELECT * FROM server_messages WHERE id < 12 ORDER BY id").fetchall() == (
        kept
    )
    assert blank.execute("SELECT thread FROM server_messages WHERE id = 12").fetchone() == (None,)
    assert_consistent(blank)


#: What 0011 lets a minimal row keep (#242), by column: its X-GM-THRID, and which version of
#: the minimal fetch read it.
GMAIL_THREADING = {"minimal_gm_thrid": 1_800_000_000_000_000_002, "minimal_fetch": 1}


def test_the_minimal_row_gmail_threads_migration_keeps_them_to_minimal_rows(
    blank: sqlite3.Connection,
) -> None:
    """0011 keeps every row as it was, a minimal row as one cached before it, with no X-GM-THRID
    and no version of the minimal fetch, and adds the columns for both, each of which a header
    row must leave empty (#242). Its Down section drops them, and the rows that held an
    X-GM-THRID lose their threads, for the next update to thread them as 0010 does; every other
    row stays as it was, a version of the minimal fetch apart."""
    migrations = load_migrations(CACHE)
    migrate(blank, migrations, 10)
    blank.execute("INSERT INTO accounts (id) VALUES ('work')")
    blank.execute(FOLDER, (1, "[Gmail]/All Mail", 7))
    blank.execute("INSERT INTO threads (id, account) VALUES (3, 'work')")
    blank.execute(HEADER_ROW, (10, 1, 1))
    blank.execute(MINIMAL_ROW, (11, 1, 2))
    blank.execute("UPDATE server_messages SET thread = 3")
    blank.execute("UPDATE server_messages SET minimal_refs = '<a@example.com>' WHERE id = 11")
    kept = blank.execute("SELECT * FROM server_messages ORDER BY id").fetchall()

    migrate(blank, migrations, 11)

    assert blank.execute("SELECT * FROM server_messages ORDER BY id").fetchall() == [
        (*row, None, None) for row in kept
    ]
    blank.execute(MINIMAL_ROW, (12, 1, 3))
    blank.execute(
        "UPDATE server_messages SET thread = 3, minimal_gm_thrid = :minimal_gm_thrid, "
        "minimal_fetch = :minimal_fetch WHERE id = 12",
        GMAIL_THREADING,
    )
    blank.execute(MINIMAL_ROW, (13, 1, 4))
    blank.execute("UPDATE server_messages SET thread = 3, minimal_fetch = 1 WHERE id = 13")
    for column, value in GMAIL_THREADING.items():
        with pytest.raises(sqlite3.IntegrityError, match=f"unreadable_headers = 1 OR {column}"):
            blank.execute(f"UPDATE server_messages SET {column} = ? WHERE id = 10", (value,))  # noqa: S608
    assert_consistent(blank)

    migrate(blank, migrations, 10)

    assert blank.execute("SELECT * FROM server_messages WHERE id < 12 ORDER BY id").fetchall() == (
        kept
    )
    assert blank.execute(
        "SELECT id, thread FROM server_messages WHERE id >= 12 ORDER BY id"
    ).fetchall() == [(12, None), (13, 3)]
    assert_consistent(blank)


def numbered(kind: Schema, name: str) -> int:
    """A migration's number, by the description in its file name."""
    (number,) = [each.number for each in load_migrations(kind) if each.name == name]
    return number


def test_the_vault_gmail_thread_ids_migration_keeps_every_row_up_and_down(
    blank: sqlite3.Connection, tmp_path: Path
) -> None:
    """The vault migration that keeps Gmail's X-GM-THRID (#157) applies to a vault.db with
    Gmail mail and another account's, a journal and a bin entry: it adds messages.gm_thrid and
    job_items.gm_thrid, NULL on every row, each of which takes an id only beside an X-GM-MSGID,
    and keeps every row as it was. Its Down section drops them, keeping every row too, and Up
    again leaves the schema as a new vault.db has it."""
    migrations = load_migrations(VAULT)
    number = numbered(VAULT, "gmail_thread_ids")
    migrate(blank, migrations, number - 1)
    blank.execute(
        "INSERT INTO folders (id, account, segments, name, path, path_key) VALUES "
        """(1, 'gmail', '["[Gmail]","All Mail"]', '[Gmail]/All Mail', '[Gmail]/All Mail', 'a'), """
        """(2, 'work', '["INBOX"]', 'INBOX', 'INBOX', 'inbox')"""
    )
    blank.execute(
        "INSERT INTO messages (id, account, folder_id, uidvalidity, uid, gm_msgid, identity, "
        "size, sha256, file_name, labels, archived_at) VALUES "
        "(1, 'gmail', 1, 7, 1, 101, 'gm:101', 10, ?, '7-1:2,S.eml', '[]', 1), "
        "(2, 'work', 2, 9, 4, NULL, NULL, 10, ?, '9-4:2,.eml', NULL, 1)",
        ("ab" * 32, "cd" * 32),
    )
    blank.execute(
        "INSERT INTO jobs (id, kind, account, params, created_at, updated_at) VALUES "
        "(1, 'archive', 'gmail', '{}', 1, 1), (2, 'archive', 'work', '{}', 1, 1)"
    )
    blank.execute(
        "INSERT INTO job_items (id, job_id, folder, uidvalidity, uid, gm_msgid, size) VALUES "
        "(1, 1, '[Gmail]/All Mail', 7, 1, 101, 10), (2, 1, '[Gmail]/All Mail', 7, 2, 102, 10), "
        "(3, 2, 'INBOX', 9, 4, NULL, 10)"
    )
    blank.execute("UPDATE job_items SET state = 'done', message = 1 WHERE id = 1")
    blank.execute(
        "INSERT INTO bin (id, reason, state, account, path, size, sha256, removed_at, "
        "message_row, message, links) VALUES (1, 'removed', 'held', 'gmail', ?, 10, ?, 1, 3, ?, ?)",
        ("Maildir/gmail/[Gmail]/All Mail/cur/7-3:2,S.eml", "ef" * 32, '{"id":3}', "[]"),
    )
    tables = ("folders", "messages", "jobs", "job_items", "bin")
    columns = {
        table: [row[1] for row in blank.execute(f"PRAGMA table_info({table})")]  # noqa: S608
        for table in tables
    }

    def contents() -> list[list[tuple]]:
        return [
            blank.execute(
                f"SELECT {', '.join(columns[table])} FROM {table} ORDER BY rowid"  # noqa: S608
            ).fetchall()
            for table in tables
        ]

    before = contents()

    migrate(blank, migrations, number)

    assert contents() == before
    for table in ("messages", "job_items"):
        added = [row[1] for row in blank.execute(f"PRAGMA table_info({table})")]  # noqa: S608
        assert added == [*columns[table], "gm_thrid"]
        held = blank.execute(f"SELECT DISTINCT gm_thrid FROM {table}").fetchall()  # noqa: S608
        assert held == [(None,)]
        blank.execute(f"UPDATE {table} SET gm_thrid = 7 WHERE gm_msgid IS NOT NULL")  # noqa: S608
        with pytest.raises(sqlite3.IntegrityError, match="gm_msgid IS NOT NULL"):
            blank.execute(f"UPDATE {table} SET gm_thrid = 9 WHERE gm_msgid IS NULL")  # noqa: S608
    assert_consistent(blank)

    migrate(blank, migrations, number - 1)

    assert contents() == before
    assert {row[1] for row in blank.execute("PRAGMA table_info(messages)")} == set(
        columns["messages"]
    )
    assert_consistent(blank)
    migrate(blank, migrations)
    with closing(connect(tmp_path / "new.db", VAULT)) as new:
        assert schema(blank) == schema(new)


def test_the_vault_retired_addresses_migration_keeps_every_row_up_and_down(
    blank: sqlite3.Connection, tmp_path: Path
) -> None:
    """The vault migration that keeps a retired account's address (#223) applies to a vault.db
    with retired accounts: it adds retired_accounts.email, NULL on every row, as an account
    retired before it has no address, and keeps every row as it was. Its Down section drops it,
    keeping every row too, and Up again leaves the schema as a new vault.db has it."""
    migrations = load_migrations(VAULT)
    number = numbered(VAULT, "retired_addresses")
    migrate(blank, migrations, number - 1)
    blank.execute(
        "INSERT INTO retired_accounts (account, host, username, retired_at) VALUES "
        "('work', 'mail.work.example', 'jade', 1), ('home', 'imap.home.example', 'a@home.test', 2)"
    )
    columns = [row[1] for row in blank.execute("PRAGMA table_info(retired_accounts)")]
    before = blank.execute("SELECT * FROM retired_accounts ORDER BY account").fetchall()

    migrate(blank, migrations, number)

    added = [row[1] for row in blank.execute("PRAGMA table_info(retired_accounts)")]
    assert added == [*columns, "email"]
    kept = blank.execute("SELECT * FROM retired_accounts ORDER BY account").fetchall()
    assert kept == [(*row, None) for row in before]
    blank.execute("UPDATE retired_accounts SET email = 'Jade@Work.example' WHERE account = 'work'")
    assert_consistent(blank)

    migrate(blank, migrations, number - 1)

    assert blank.execute("SELECT * FROM retired_accounts ORDER BY account").fetchall() == before
    assert_consistent(blank)
    migrate(blank, migrations)
    with closing(connect(tmp_path / "new.db", VAULT)) as new:
        assert schema(blank) == schema(new)


def test_the_cache_vault_gmail_threads_migration_keeps_every_body_up_and_down(
    blank: sqlite3.Connection,
) -> None:
    """The cache migration that keeps a vault copy's X-GM-THRID in bodies (#157) keeps every
    body as it was, with none. Its Down section keeps every body too, and sends the ones that
    held one, threaded by it, to be threaded again by their own files' headers, as before it;
    the others stay as they were."""
    migrations = load_migrations(CACHE)
    number = numbered(CACHE, "vault_gmail_threads")
    migrate(blank, migrations, number - 1)
    blank.execute("INSERT INTO accounts (id, last_complete_sweep) VALUES ('work', 1)")
    blank.execute(
        "INSERT INTO threads (id, account, gm_thrid, started) VALUES "
        "(1, 'work', 7, 1), (2, 'work', NULL, 1)"
    )
    blank.execute(BODY_ROW, (20, "gm:101", None, None, None, None))
    blank.execute(BODY_ROW, (21, "gm:102", None, None, None, None))
    blank.execute(BODY_ROW, (22, "mid:5:<a@example.com>", None, None, None, None))
    blank.execute("UPDATE bodies SET thread = 2, to_thread = 0 WHERE id IN (20, 22)")
    kept = blank.execute("SELECT * FROM bodies ORDER BY id").fetchall()

    migrate(blank, migrations, number)

    assert blank.execute("SELECT * FROM bodies ORDER BY id").fetchall() == [
        (*row, None) for row in kept
    ]
    blank.execute("UPDATE bodies SET gm_thrid = 7, thread = 1 WHERE id = 20")  # By Gmail's id.
    blank.execute("UPDATE bodies SET gm_thrid = 7 WHERE id = 21")  # Not threaded yet.
    assert_consistent(blank)

    migrate(blank, migrations, number - 1)

    waiting = blank.execute("SELECT id, thread, to_thread FROM bodies ORDER BY id").fetchall()
    assert waiting == [(20, None, 1), (21, None, 1), (22, 2, 0)]
    assert blank.execute("SELECT * FROM bodies WHERE id > 20 ORDER BY id").fetchall() == kept[1:]
    assert_consistent(blank)


def test_the_owed_renames_migration_makes_a_table_whose_rows_go_with_their_messages(
    blank: sqlite3.Connection,
) -> None:
    """The cache migration for renames owed (#420) makes owed_renames: at most one row for each
    header cache row whose vault file owes a rename, which goes with that row. Its Down section
    drops it, and the cache's rows stay both ways."""
    migrations = load_migrations(CACHE)
    number = numbered(CACHE, "owed_renames")
    migrate(blank, migrations, number - 1)
    blank.execute("INSERT INTO accounts (id, last_complete_sweep) VALUES ('work', 1)")
    blank.execute(FOLDER, (1, "INBOX", 7))
    blank.execute(HEADER_ROW, (10, 1, 1))
    blank.execute(HEADER_ROW, (11, 1, 2))
    rows = blank.execute("SELECT * FROM server_messages ORDER BY id").fetchall()

    migrate(blank, migrations, number)

    blank.execute("INSERT INTO owed_renames (message) VALUES (10), (11)")
    for message in (10, 99):  # Owed already, and a row the cache doesn't have.
        with pytest.raises(sqlite3.IntegrityError):
            blank.execute("INSERT INTO owed_renames (message) VALUES (?)", (message,))
    blank.execute("DELETE FROM server_messages WHERE id = 10")
    assert blank.execute("SELECT message FROM owed_renames").fetchall() == [(11,)]
    assert blank.execute("SELECT * FROM server_messages ORDER BY id").fetchall() == rows[1:]
    assert_consistent(blank)

    migrate(blank, migrations, number - 1)

    assert "owed_renames" not in {name for kind, name, _ in schema(blank) if kind == "table"}
    assert blank.execute("SELECT * FROM server_messages ORDER BY id").fetchall() == rows[1:]
    assert_consistent(blank)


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


@pytest.fixture
def attached(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """A connection to a cache.db with a vault.db attached, as the TUI's data thread has one.

    Yields:
        Its connection.
    """
    connect(tmp_path / "vault.db", VAULT).close()
    connection = connect(tmp_path / "cache.db", CACHE)
    connection.execute("ATTACH DATABASE ? AS vault", (str(tmp_path / "vault.db"),))
    yield connection
    connection.close()


def lockable(path: Path) -> bool:
    """Say whether another connection could take a database's write lock at once."""
    with closing(sqlite3.connect(path, autocommit=True, timeout=0)) as other:
        try:
            other.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            return False
        other.execute("ROLLBACK")
        return True


def kept(path: Path) -> list[tuple[str, str]]:
    """Read a cache.db's ui_state rows, as another connection sees them."""
    with closing(connect(path, CACHE)) as other:
        return other.execute("SELECT key, value FROM ui_state ORDER BY key").fetchall()


def test_a_cache_transaction_locks_cache_db_alone(
    attached: sqlite3.Connection, tmp_path: Path
) -> None:
    """On a connection with vault.db attached, it holds cache.db's write lock from its start to
    its commit, and never vault.db's, which another connection can take meanwhile (#113)."""
    with cache_transaction(attached):
        assert not lockable(tmp_path / "cache.db")
        assert lockable(tmp_path / "vault.db")
        attached.execute("INSERT INTO ui_state (key, value) VALUES ('scope', 'vault')")
        assert lockable(tmp_path / "vault.db")
    assert not attached.in_transaction
    assert lockable(tmp_path / "cache.db")
    assert kept(tmp_path / "cache.db") == [("scope", "vault")]


def test_a_cache_transaction_never_waits_for_vault_db(
    attached: sqlite3.Connection, tmp_path: Path
) -> None:
    """While another connection holds vault.db's write lock, as an archive's planning does, it
    begins and commits at once, where BEGIN IMMEDIATE would wait out BUSY_TIMEOUT."""
    with closing(sqlite3.connect(tmp_path / "vault.db", autocommit=True)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            start = time.monotonic()
            with cache_transaction(attached):
                attached.execute("INSERT INTO ui_state (key, value) VALUES ('scope', 'vault')")
            assert time.monotonic() - start < BUSY_TIMEOUT / 10
        finally:
            writer.execute("ROLLBACK")
    assert kept(tmp_path / "cache.db") == [("scope", "vault")]


def test_a_cache_transaction_waits_for_another_writer_of_cache_db(
    attached: sqlite3.Connection, tmp_path: Path
) -> None:
    """While another connection writes cache.db, as a sync does, it waits for that commit, then
    runs, rather than failing at once as a transaction that began by reading would in WAL mode;
    so what it reads includes the other's write."""
    writing = threading.Event()

    def write() -> None:
        with closing(connect(tmp_path / "cache.db", CACHE)) as other, transaction(other):
            other.execute("INSERT INTO ui_state (key, value) VALUES ('other', 'first')")
            writing.set()
            time.sleep(0.3)

    writer = threading.Thread(target=write)
    writer.start()
    try:
        assert writing.wait(BUSY_TIMEOUT)
        with cache_transaction(attached):
            seen = attached.execute("SELECT key FROM ui_state").fetchall()
            attached.execute("INSERT INTO ui_state (key, value) VALUES ('scope', 'vault')")
    finally:
        writer.join()
    assert seen == [("other",)]
    assert kept(tmp_path / "cache.db") == [("other", "first"), ("scope", "vault")]


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_a_cache_transaction_rolls_back_on_any_exception(
    attached: sqlite3.Connection, tmp_path: Path, error: type[BaseException]
) -> None:
    """An exception, Ctrl-C included, undoes the block's writes, passes on, and leaves cache.db
    unlocked."""
    with pytest.raises(error):
        with cache_transaction(attached):
            attached.execute("INSERT INTO ui_state (key, value) VALUES ('scope', 'vault')")
            raise error
    assert not attached.in_transaction
    assert lockable(tmp_path / "cache.db")
    assert kept(tmp_path / "cache.db") == []


class InterruptedAfter(sqlite3.Connection):
    """A connection where Ctrl-C lands just as one of its statements returns.

    Attributes:
        statements: How many statements run before it lands.
    """

    statements = 1

    def execute(self, sql: str, *args: object) -> sqlite3.Cursor:
        """Run a statement, then raise KeyboardInterrupt if it was the last before Ctrl-C.

        Args:
            sql: The statement.
            *args: Its parameters.

        Returns:
            The cursor.

        Raises:
            KeyboardInterrupt: Just after the statement ``statements`` counts to.
        """
        cursor = super().execute(sql, *args)
        self.statements -= 1
        if self.statements == 0:
            raise KeyboardInterrupt
        return cursor


@pytest.mark.parametrize("statements", [1, 2], ids=["after BEGIN", "after the lock's write"])
def test_ctrl_c_as_a_cache_transaction_begins_leaves_no_transaction_open(
    tmp_path: Path, statements: int
) -> None:
    """A connection that lives on, as the TUI's data thread's does, isn't left holding
    cache.db's write lock, wherever Ctrl-C lands as the transaction begins."""
    connect(tmp_path / "cache.db", CACHE).close()
    connection = sqlite3.connect(tmp_path / "cache.db", autocommit=True, factory=InterruptedAfter)
    try:
        connection.statements = statements  # type: ignore[attr-defined]
        with pytest.raises(KeyboardInterrupt):
            with cache_transaction(connection):
                pytest.fail("the block never runs")
        assert not connection.in_transaction
        assert lockable(tmp_path / "cache.db")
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
