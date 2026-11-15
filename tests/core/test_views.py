"""Saved views (#12): named queries kept in vault.db, so they survive a restart and travel with
the vault, with the defaults a new vault.db starts with."""

import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from mail_archive.core.db import CACHE, VAULT, connect, load_migrations, migrate
from mail_archive.core.state import attach_vault
from mail_archive.core.vault import Vault, open_vault
from mail_archive.core.views import (
    MAX_NAME,
    View,
    ViewError,
    add_view,
    change_view,
    delete_view,
    views,
)

#: What a new vault.db starts with (vault migration 0006).
DEFAULTS = [
    ("Needs reply", "is:needs-reply after:30d"),
    ("Starred", "is:starred"),
    ("Attachments", "has:attachment"),
]


def shown(cache: sqlite3.Connection, vault: Vault | None) -> list[tuple[str, str]]:
    """Read the views as the TUI's data thread does, through the cache with vault.db attached."""
    with attach_vault(cache, vault):
        return [(view.name, view.query) for view in views(cache)]


@pytest.fixture
def cache(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """A header cache, which the views are read through."""
    with closing(connect(tmp_path / "cache.db", CACHE)) as connection:
        yield connection


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    """A new vault."""
    return open_vault(tmp_path / "vault", create=True)


def test_a_new_vault_starts_with_the_default_views(
    cache: sqlite3.Connection, vault: Vault
) -> None:
    """Needs reply, Starred and Attachments, in that order; and so does the stand-in the TUI
    reads before there is a vault."""
    assert shown(cache, vault) == DEFAULTS
    assert shown(cache, None) == DEFAULTS


def test_views_are_added_changed_and_deleted(cache: sqlite3.Connection, vault: Vault) -> None:
    """A view added comes after the others; a change keeps its place; a delete takes it out,
    once."""
    with closing(vault.open_db()) as vault_db:
        added = add_view(vault_db, "  From Ines  ", " from:ines after:6m ")
        assert added == View(added.id, "From Ines", "from:ines after:6m")
        assert shown(cache, vault) == [*DEFAULTS, ("From Ines", "from:ines after:6m")]
        starred = next(view for view in views_of(cache, vault) if view.name == "Starred")
        changed = change_view(vault_db, starred.id, "Flagged", "is:starred -in:trash")
        assert changed == View(starred.id, "Flagged", "is:starred -in:trash")
        assert [name for name, _ in shown(cache, vault)] == [
            "Needs reply",
            "Flagged",
            "Attachments",
            "From Ines",
        ]
        assert delete_view(vault_db, added.id)
        assert not delete_view(vault_db, added.id)
        assert [name for name, _ in shown(cache, vault)] == [
            "Needs reply",
            "Flagged",
            "Attachments",
        ]
        with pytest.raises(ViewError, match="gone"):
            change_view(vault_db, added.id, "Again", "x")


def views_of(cache: sqlite3.Connection, vault: Vault) -> list[View]:
    """Read the views themselves."""
    with attach_vault(cache, vault):
        return views(cache)


@pytest.mark.parametrize(
    ("name", "query", "message"),
    [
        ("", "is:starred", "Give the view a name"),
        ("   ", "is:starred", "Give the view a name"),
        ("x" * (MAX_NAME + 1), "is:starred", f"{MAX_NAME} characters at most"),
        ("Two\nlines", "is:starred", "one line of plain text"),
        ("Bell" + chr(7), "is:starred", "one line of plain text"),
        ("Odd", "is:nonsense", "Can't read the query: is: can't be"),
        ("Empty", "  ", "Can't read the query: there's nothing to search for"),
        ("starred", "is:unread", 'There is a view called "starred" already'),
    ],
)
def test_a_view_that_cant_be_saved_says_why(
    vault: Vault, name: str, query: str, message: str
) -> None:
    """A name must be one short line, unique in any case, and the query must read."""
    with closing(vault.open_db()) as vault_db:
        with pytest.raises(ViewError, match=message):
            add_view(vault_db, name, query)
        first = vault_db.execute("SELECT id FROM views ORDER BY id LIMIT 1").fetchone()[0]
        if not message.startswith("There is"):
            with pytest.raises(ViewError, match=message):
                change_view(vault_db, first, name, query)
        assert [row[0] for row in vault_db.execute("SELECT name FROM views ORDER BY id")] == [
            name for name, _ in DEFAULTS
        ]


def test_a_view_can_keep_its_own_name_in_another_case(vault: Vault) -> None:
    """Renaming a view to its own name in another case isn't a clash."""
    with closing(vault.open_db()) as vault_db:
        first = vault_db.execute("SELECT id FROM views ORDER BY id LIMIT 1").fetchone()[0]
        assert change_view(vault_db, first, "NEEDS REPLY", "is:needs-reply").name == "NEEDS REPLY"


def test_views_travel_with_the_vault(cache: sqlite3.Connection, vault: Vault, tmp_path: Path) -> None:
    """A copy of the vault, as on another machine, has the same views; a deleted default stays
    deleted there, and in the vault opened again."""
    with closing(vault.open_db()) as vault_db:
        add_view(vault_db, "Receipts", "in:receipts after:1y")
        delete_view(vault_db, views_of(cache, vault)[0].id)
    wanted = [*DEFAULTS[1:], ("Receipts", "in:receipts after:1y")]
    copy = tmp_path / "elsewhere" / "vault"
    shutil.copytree(vault.root, copy)
    with closing(connect(tmp_path / "other-cache.db", CACHE)) as other:
        assert shown(other, open_vault(copy)) == wanted
    assert shown(cache, open_vault(vault.root)) == wanted


def test_the_views_migration_adds_the_defaults_to_an_existing_vault_db(tmp_path: Path) -> None:
    """A vault.db an earlier release made gains the table and the defaults, keeping its own
    rows; Down takes the table away again."""
    with closing(sqlite3.connect(tmp_path / "vault.db", autocommit=True)) as vault_db:
        migrations = load_migrations(VAULT)
        migrate(vault_db, migrations, 5)
        vault_db.execute(
            "INSERT INTO retired_accounts (account, host, username, retired_at) "
            "VALUES ('old', 'imap.example.com', 'robin', 1)"
        )
        migrate(vault_db, migrations, 6)
        assert vault_db.execute("SELECT name, query FROM views ORDER BY id").fetchall() == DEFAULTS
        assert vault_db.execute("SELECT account FROM retired_accounts").fetchall() == [("old",)]
        # A taken id or name, no name or query, and a query that isn't text (STRICT).
        taken = (None, "STARRED", "y")
        for row in ((1, "x", "y"), taken, (None, None, "y"), (None, "x", None), (None, "x", b"y")):
            with pytest.raises(sqlite3.IntegrityError):
                vault_db.execute("INSERT INTO views (id, name, query) VALUES (?, ?, ?)", row)
        migrate(vault_db, migrations, 5)
        tables = {row[0] for row in vault_db.execute("SELECT name FROM sqlite_schema")}
        assert "views" not in tables
        assert vault_db.execute("SELECT account FROM retired_accounts").fetchall() == [("old",)]
