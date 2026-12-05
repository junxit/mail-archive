"""The TUI's state on this machine, in cache.db's ui_state table (#91, decisions D19)."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from mail_archive.core import ui_state
from mail_archive.core.db import CACHE, CACHE_FILE, connect, transaction
from mail_archive.core.explorer import Mode, Position
from mail_archive.core.listing import Scope


@pytest.fixture
def cache(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """A new cache.db, as the app opens one.

    Yields:
        Its connection.
    """
    with closing(connect(tmp_path / CACHE_FILE, CACHE)) as connection:
        yield connection


def test_a_kept_scope_is_the_one_read_back(cache: sqlite3.Connection) -> None:
    """Each scope kept is read back, and replaces the one kept before: one row, under its key."""
    for scope in (Scope.VAULT, Scope.SERVER, Scope.ALL, Scope.VAULT):
        ui_state.keep_scope(cache, scope)
        assert ui_state.saved_scope(cache) is scope
    assert cache.execute("SELECT key, value FROM ui_state").fetchall() == [("scope", "vault")]


@pytest.mark.parametrize("value", [None, "explorer", "", "Vault", " vault"])
def test_no_scope_kept_or_one_this_app_doesnt_know_reads_as_all(
    cache: sqlite3.Connection, value: str | None
) -> None:
    """A new cache.db, or a value that isn't a scope's own word, reads as All, with no error."""
    if value is not None:
        with transaction(cache):
            cache.execute("INSERT INTO ui_state (key, value) VALUES ('scope', ?)", (value,))
    assert ui_state.saved_scope(cache) is Scope.ALL


def test_each_entry_has_a_key_of_its_own(cache: sqlite3.Connection) -> None:
    """Other entries, such as #12's last folder for each account, sit beside the scope's and
    leave it alone."""
    ui_state.keep_scope(cache, Scope.SERVER)
    ui_state.put(cache, "last_folder:personal", "INBOX")
    ui_state.put(cache, "last_folder:work", "Receipts/2026")
    ui_state.put(cache, "last_folder:personal", "[Gmail]/Sent Mail")
    assert ui_state.saved_scope(cache) is Scope.SERVER
    assert ui_state.get(cache, "last_folder:personal") == "[Gmail]/Sent Mail"
    assert ui_state.get(cache, "last_folder:work") == "Receipts/2026"
    assert ui_state.get(cache, "last_folder:retired") is None


def test_each_accounts_last_folder_and_the_last_account_are_read_back(
    cache: sqlite3.Connection,
) -> None:
    """Keeping a folder keeps it as its account's last, and its account as the one last used;
    nothing kept reads as none (#12)."""
    assert ui_state.last_folders(cache) == (None, {})
    ui_state.keep_folder(cache, "work", "Receipts/2026")
    ui_state.keep_folder(cache, "personal", "[Gmail]/Sent Mail")
    ui_state.keep_folder(cache, "work", "INBOX")
    ui_state.keep_scope(cache, Scope.VAULT)
    assert ui_state.last_folders(cache) == (
        "work",
        {"work": "INBOX", "personal": "[Gmail]/Sent Mail"},
    )
    assert ui_state.saved_scope(cache) is Scope.VAULT


def test_all_inboxes_or_a_view_left_in_is_read_back_until_a_folder_takes_it_away(
    cache: sqlite3.Connection,
) -> None:
    """All Inboxes, or a view by its id, is kept as where the TUI was left (#132), in place of
    the one before, under a key of its own that leaves the last folders alone; None takes it
    away, as once a folder opens, and nothing kept reads as None, the last folder."""
    assert ui_state.left_in(cache) is None
    ui_state.keep_folder(cache, "work", "INBOX")
    ui_state.keep_left_in(cache, ui_state.ALL_INBOXES)
    assert ui_state.left_in(cache) == ui_state.ALL_INBOXES
    ui_state.keep_left_in(cache, 12)
    assert ui_state.left_in(cache) == 12
    assert ui_state.get(cache, "left_in") == "view:12"
    assert ui_state.last_folders(cache) == ("work", {"work": "INBOX"})
    ui_state.keep_left_in(cache, None)
    assert ui_state.left_in(cache) is None
    ui_state.keep_left_in(cache, None)  # With none kept, still none.
    assert cache.execute("SELECT key FROM ui_state ORDER BY key").fetchall() == [
        ("last_account",),
        ("last_folder:work",),
    ]
    assert not cache.in_transaction


def test_a_view_opened_over_all_inboxes_is_kept_with_them(cache: sqlite3.Connection) -> None:
    """A view opened over All Inboxes is kept with them (#225), under the same key, in place of
    what was kept before: read back as its id and All Inboxes, until a view opened over a folder,
    All Inboxes alone, or a folder takes its place."""
    ui_state.keep_left_in(cache, (12, ui_state.ALL_INBOXES))
    assert ui_state.left_in(cache) == (12, ui_state.ALL_INBOXES)
    assert ui_state.get(cache, "left_in") == "view:12 over all_inboxes"
    ui_state.keep_left_in(cache, 7)
    assert ui_state.left_in(cache) == 7
    ui_state.keep_left_in(cache, (7, ui_state.ALL_INBOXES))
    assert ui_state.left_in(cache) == (7, ui_state.ALL_INBOXES)
    ui_state.keep_left_in(cache, ui_state.ALL_INBOXES)
    assert ui_state.left_in(cache) == ui_state.ALL_INBOXES
    ui_state.keep_left_in(cache, (7, ui_state.ALL_INBOXES))
    ui_state.keep_left_in(cache, None)
    assert ui_state.left_in(cache) is None
    assert cache.execute("SELECT key FROM ui_state").fetchall() == []
    assert not cache.in_transaction


@pytest.mark.parametrize(
    ("value", "read"),
    [("all_inboxes", ui_state.ALL_INBOXES), ("view:12", 12), ("view:3", 3)],
)
def test_a_left_in_kept_by_132s_release_reads_as_it_did(
    cache: sqlite3.Connection, value: str, read: str | int
) -> None:
    """What #132's release kept reads as it did: All Inboxes, or a view's id alone, which has
    the last folder under it (#225)."""
    ui_state.put(cache, "left_in", value)
    assert ui_state.left_in(cache) == read


@pytest.mark.parametrize(
    "value",
    [
        "",
        "All Inboxes",
        "all-inboxes",
        "ALL_INBOXES",
        " all_inboxes",
        "folder",
        "view:",
        "view:starred",
        "view:0",
        "view:-3",
        "view:+3",
        "view:03",
        "view: 3",
        "view:3 ",
        "view:1_0",
        "view:3.0",
        "view:" + chr(0x0663),  # ARABIC-INDIC DIGIT THREE, which int() reads as 3.
        "view:" + "9" * 5000,  # Longer than int() reads.
        "View:3",
        "3",
        # A view opened over All Inboxes, as this app writes it, but for one thing (#225).
        "view:3 over",
        "view:3 over ",
        "view:3 over all_inboxes ",
        "view:3 over All Inboxes",
        "view:3 over INBOX",
        "view:3 over view:4",
        "view:3 over all_inboxes over all_inboxes",
        "view:3  over all_inboxes",
        "view:3 under all_inboxes",
        "view:3over all_inboxes",
        "view:03 over all_inboxes",
        "view:0 over all_inboxes",
        "view: over all_inboxes",
        " over all_inboxes",
        "all_inboxes over all_inboxes",
        "all_inboxes view:3",
    ],
)
def test_a_left_in_value_this_app_doesnt_know_reads_as_none(
    cache: sqlite3.Connection, value: str
) -> None:
    """A value this app doesn't write, as a later release might, or that only looks like a
    view's id, reads as no entry, with no error: the TUI opens in the last folder (D19)."""
    ui_state.put(cache, "left_in", value)
    assert ui_state.left_in(cache) is None


def test_a_table_that_cant_be_read_raises_for_the_caller(cache: sqlite3.Connection) -> None:
    """Reading or keeping fails with sqlite3's error, which the TUI logs and doesn't show."""
    cache.execute("DROP TABLE ui_state")
    with pytest.raises(sqlite3.OperationalError):
        ui_state.saved_scope(cache)
    with pytest.raises(sqlite3.OperationalError):
        ui_state.keep_scope(cache, Scope.VAULT)
    with pytest.raises(sqlite3.OperationalError):
        ui_state.last_folders(cache)
    with pytest.raises(sqlite3.OperationalError):
        ui_state.keep_folder(cache, "work", "INBOX")
    with pytest.raises(sqlite3.OperationalError):
        ui_state.left_in(cache)
    for left in (ui_state.ALL_INBOXES, 3, (3, ui_state.ALL_INBOXES), None):
        with pytest.raises(sqlite3.OperationalError):
            ui_state.keep_left_in(cache, left)
    with pytest.raises(sqlite3.OperationalError):
        ui_state.explorer_positions(cache)
    with pytest.raises(sqlite3.OperationalError):
        ui_state.keep_explorer(cache, "work", "INBOX", Position())
    with pytest.raises(sqlite3.OperationalError):
        ui_state.explorer_places(cache)
    for place in (ui_state.ALL_INBOXES, 3):
        with pytest.raises(sqlite3.OperationalError):
            ui_state.keep_explorer_in(cache, place, Position())
    assert not cache.in_transaction


def test_explorers_place_in_each_folder_is_read_back(cache: sqlite3.Connection) -> None:
    """Explorer's place is kept for each account and folder (#11): a folder's name may hold a
    colon or a slash, since only the account id comes before the first colon; one that can't be
    read reads as the List's; and other entries stay as they were."""
    inbox = Position(True, Mode.DATE, True, ("2026", "2026-10", "2026-10-18"), rows=True)
    odd = Position(True, Mode.SENDER, False, ("example.com",))
    ui_state.keep_folder(cache, "work", "INBOX")
    ui_state.keep_explorer(cache, "personal", "INBOX", Position(shown=True))
    ui_state.keep_explorer(cache, "personal", "INBOX", inbox)
    ui_state.keep_explorer(cache, "work", "Clients:Harbor/2026", odd)
    ui_state.put(cache, "explorer:work:Receipts", "not json")
    ui_state.put(cache, "explorer:nofolder", Position(shown=True).dumps())
    assert ui_state.explorer_positions(cache) == {
        ("personal", "INBOX"): inbox,
        ("work", "Clients:Harbor/2026"): odd,
        ("work", "Receipts"): Position(),
    }
    assert ui_state.last_folders(cache) == ("work", {"work": "INBOX"})


def test_explorers_place_in_all_inboxes_and_each_view_is_read_back(
    cache: sqlite3.Connection,
) -> None:
    """Explorer's place is kept in All Inboxes and in each view, by its id alone (#163), apart
    from each folder's: one that can't be read reads as the List's; a key this app doesn't
    write, such as a view's name or an id with a sign, is passed over; and a folder's place,
    and where the TUI is left, stay as they were."""
    inboxes = Position(True, Mode.CONVERSATION, False, ("t12",))
    view = Position(True, Mode.DATE, True, ("2026", "2026-10", "2026-10-18"), rows=True)
    ui_state.keep_explorer(cache, "work", "INBOX", Position(shown=True))
    ui_state.keep_left_in(cache, (3, ui_state.ALL_INBOXES))
    ui_state.keep_explorer_in(cache, ui_state.ALL_INBOXES, Position(shown=True))
    ui_state.keep_explorer_in(cache, ui_state.ALL_INBOXES, inboxes)
    ui_state.keep_explorer_in(cache, 3, view)
    ui_state.put(cache, "explorer_in:view:4", "not json")
    for odd in ("view:Starred", "view:+5", "view:05", "all inboxes", "view:"):
        ui_state.put(cache, f"explorer_in:{odd}", Position(shown=True).dumps())
    assert ui_state.explorer_places(cache) == {
        ui_state.ALL_INBOXES: inboxes,
        3: view,
        4: Position(),
    }
    assert ui_state.explorer_positions(cache) == {("work", "INBOX"): Position(shown=True)}
    assert ui_state.left_in(cache) == (3, ui_state.ALL_INBOXES)
    keys = [key for (key,) in cache.execute("SELECT key FROM ui_state WHERE key LIKE 'explorer%'")]
    assert {"explorer_in:all_inboxes", "explorer_in:view:3"} <= set(keys)
