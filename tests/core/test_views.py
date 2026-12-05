"""Saved views (#12): named queries kept in vault.db, so they survive a restart and travel with
the vault, with the defaults a new vault.db starts with; their names unique ignoring letter case
in any script (#135), and holding no format character but the zero-width joiner and non-joiner,
which names compare without (#217)."""

import re
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from mail_archive.core.db import (
    CACHE,
    VAULT,
    connect,
    load_migrations,
    migrate,
    schema_version,
    transaction,
)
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


def test_a_new_vault_starts_with_the_default_views(cache: sqlite3.Connection, vault: Vault) -> None:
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
        # The bidirectional controls are format characters too, refused as before (#217).
        ("Work" + chr(0x202E), "is:starred", "one line of plain text"),
        ("Work" + chr(0x2066), "is:starred", "one line of plain text"),
        # Nothing but the joiners, which a name can hold, is no name (#217).
        (chr(0x200D), "is:starred", "Give the view a name"),
        (chr(0x200C) + " " + chr(0x200D), "is:starred", "Give the view a name"),
        ("Odd", "is:nonsense", "Can't read the query: is: can't be"),
        ("Empty", "  ", "Can't read the query: there's nothing to search for"),
        ("starred", "is:unread", 'There is a view called "starred" already'),
    ],
)
def test_a_view_that_cant_be_saved_says_why(
    vault: Vault, name: str, query: str, message: str
) -> None:
    """A name must be one short line, unique in any case, and something besides the joiners;
    and the query must read."""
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


def test_views_travel_with_the_vault(
    cache: sqlite3.Connection, vault: Vault, tmp_path: Path
) -> None:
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


# --- Names unique ignoring letter case in any script (#135) -------------------------------------

#: A capital and a small a with a diaeresis, each one code point.
CAPITAL_A_UMLAUT, SMALL_A_UMLAUT = chr(0x00C4), chr(0x00E4)
#: An e acute composed, one code point (U+00E9), and decomposed: an e, then a combining acute
#: accent (U+0301).
COMPOSED_E_ACUTE, DECOMPOSED_E_ACUTE = chr(0x00E9), "e" + chr(0x0301)
#: "Apfel" with a capital A umlaut, which the tests save first.
APFEL = CAPITAL_A_UMLAUT + "pfel"
#: The defaults' names.
DEFAULT_NAMES = [name for name, _ in DEFAULTS]


def spelled(*code_points: int) -> str:
    """Spell a word from its code points, so that no letter's script is in doubt."""
    return "".join(map(chr, code_points))


def names_in(vault_db: sqlite3.Connection) -> list[str]:
    """Read the views' names from vault.db, in their order."""
    return [row[0] for row in vault_db.execute("SELECT name FROM views ORDER BY id")]


def starred_in(vault_db: sqlite3.Connection) -> int:
    """Find the default view Starred."""
    return vault_db.execute("SELECT id FROM views WHERE name = 'Starred'").fetchone()[0]


def view_names_migration() -> int:
    """Find the number of the vault migration that leaves views' names to core/views.py."""
    return next(each.number for each in load_migrations(VAULT) if each.name == "view_names")


@pytest.mark.parametrize(
    ("saved", "again"),
    [
        (APFEL, SMALL_A_UMLAUT + "pfel"),
        (chr(0x00C9) + "mile", COMPOSED_E_ACUTE + "mile"),
        # Greek: "odos" in capitals, then in small letters, which end in a final sigma.
        (spelled(0x039F, 0x0394, 0x039F, 0x03A3), spelled(0x03BF, 0x03B4, 0x03BF, 0x03C2)),
        # Cyrillic: "pisma", then in capitals.
        (
            spelled(0x041F, 0x0438, 0x0441, 0x044C, 0x043C, 0x0430),
            spelled(0x041F, 0x0418, 0x0421, 0x042C, 0x041C, 0x0410),
        ),
        # German's sharp s, which casefold() folds to ss, as capitals spell it.
        ("Stra" + chr(0x00DF) + "e", "STRASSE"),
    ],
    ids=["umlaut", "acute", "greek", "cyrillic", "sharp-s"],
)
def test_a_name_another_view_has_in_another_case_is_refused_in_any_script(
    vault: Vault, saved: str, again: str
) -> None:
    """With a view named Äpfel, saving one named äpfel is refused, as starred is beside Starred;
    so in any script, a final sigma and the sharp s too. The view saved keeps its name as
    typed."""
    with closing(vault.open_db()) as vault_db:
        add_view(vault_db, saved, "from:me")
        clash = re.escape(f'There is a view called "{again}" already.')
        with pytest.raises(ViewError, match=clash):
            add_view(vault_db, again, "is:unread")
        assert names_in(vault_db) == [*DEFAULT_NAMES, saved]


@pytest.mark.parametrize(
    "renamed", [CAPITAL_A_UMLAUT + "PFEL", SMALL_A_UMLAUT + "PFEL"], ids=["capitals", "small-a"]
)
def test_renaming_another_view_to_a_name_in_another_case_is_refused(
    vault: Vault, renamed: str
) -> None:
    """With a view named Äpfel, renaming Starred to ÄPFEL is refused, and to äPFEL, which
    SQLite's NOCASE, folding ASCII letters alone, took for another name. Äpfel itself can take
    either."""
    with closing(vault.open_db()) as vault_db:
        apfel = add_view(vault_db, APFEL, "from:me")
        clash = re.escape(f'There is a view called "{renamed}" already.')
        with pytest.raises(ViewError, match=clash):
            change_view(vault_db, starred_in(vault_db), renamed, "is:starred")
        assert names_in(vault_db) == [*DEFAULT_NAMES, APFEL]
        assert change_view(vault_db, apfel.id, renamed, "from:me") == View(
            apfel.id, renamed, "from:me"
        )
        assert names_in(vault_db) == [*DEFAULT_NAMES, renamed]


@pytest.mark.parametrize(
    ("saved", "again"),
    [
        ("Caf" + COMPOSED_E_ACUTE, "Caf" + DECOMPOSED_E_ACUTE),
        ("Caf" + DECOMPOSED_E_ACUTE, "Caf" + COMPOSED_E_ACUTE),
        ("Caf" + COMPOSED_E_ACUTE, "CAFE" + chr(0x0301)),
    ],
    ids=["composed-first", "decomposed-first", "decomposed-capitals"],
)
def test_an_accent_composed_and_decomposed_is_one_name(
    vault: Vault, saved: str, again: str
) -> None:
    """A name with a composed é (U+00E9) and the same name with e and a combining acute accent
    (U+0301) clash, whichever is saved first, in capitals too, as a new view's name and as
    another view's new name. The view saved keeps its name as typed, composed or not."""
    with closing(vault.open_db()) as vault_db:
        add_view(vault_db, saved, "from:me")
        with pytest.raises(ViewError, match="already"):
            add_view(vault_db, again, "is:unread")
        with pytest.raises(ViewError, match="already"):
            change_view(vault_db, starred_in(vault_db), again, "is:starred")
        assert names_in(vault_db) == [*DEFAULT_NAMES, saved]


def test_views_that_clash_once_folded_are_kept_and_a_third_is_refused(
    cache: sqlite3.Connection, vault: Vault
) -> None:
    """A vault.db that an earlier release wrote can hold Äpfel and äpfel, which its index,
    folding ASCII letters alone, let by. It migrates, keeps both as they are, and refuses a
    third; each can still be changed under its own name, but not given another that clashes."""
    small = SMALL_A_UMLAUT + "pfel"
    clashing = [(APFEL, "from:obst"), (small, "from:markt")]
    with closing(sqlite3.connect(vault.db_path, autocommit=True)) as earlier:
        migrate(earlier, load_migrations(VAULT), view_names_migration() - 1)
        earlier.executemany("INSERT INTO views (name, query) VALUES (?, ?)", clashing)
    with closing(vault.open_db()) as vault_db:
        assert schema_version(vault_db) == len(load_migrations(VAULT))
        assert shown(cache, vault) == [*DEFAULTS, *clashing]
        first, second = (view.id for view in views_of(cache, vault)[-2:])
        with pytest.raises(ViewError, match="already"):
            add_view(vault_db, CAPITAL_A_UMLAUT + "PFEL", "is:unread")
        assert change_view(vault_db, second, small, "from:markt after:1y") == View(
            second, small, "from:markt after:1y"
        )
        with pytest.raises(ViewError, match="already"):
            change_view(vault_db, second, CAPITAL_A_UMLAUT + "PFEL", "from:markt")
        assert change_view(vault_db, first, "Birnen", "from:obst").name == "Birnen"
        assert shown(cache, vault) == [
            *DEFAULTS,
            ("Birnen", "from:obst"),
            (small, "from:markt after:1y"),
        ]


def test_the_view_names_migration_round_trips(tmp_path: Path) -> None:
    """Up keeps every view, clashing ones too, and drops views_by_name, whose NOCASE folds ASCII
    letters alone; Down keeps every view and puts the index back, so that a name in another
    ASCII case is refused again."""
    migrations = load_migrations(VAULT)
    number = view_names_migration()
    with closing(sqlite3.connect(tmp_path / "vault.db", autocommit=True)) as vault_db:

        def indexes() -> list[str]:
            """Name the views table's indexes."""
            return [
                row[0]
                for row in vault_db.execute(
                    "SELECT name FROM sqlite_schema WHERE type = 'index' AND tbl_name = 'views'"
                )
            ]

        def rows() -> list[tuple[int, str, str]]:
            """Read every view."""
            return vault_db.execute("SELECT id, name, query FROM views ORDER BY id").fetchall()

        migrate(vault_db, migrations, number - 1)
        vault_db.executemany(
            "INSERT INTO views (name, query) VALUES (?, ?)",
            [(APFEL, "from:obst"), (SMALL_A_UMLAUT + "pfel", "from:markt")],
        )
        kept = rows()
        assert indexes() == ["views_by_name"]
        migrate(vault_db, migrations, number)
        assert indexes() == []
        assert rows() == kept
        migrate(vault_db, migrations, number - 1)
        assert indexes() == ["views_by_name"]
        assert rows() == kept
        with pytest.raises(sqlite3.IntegrityError):
            vault_db.execute("INSERT INTO views (name, query) VALUES ('STARRED', 'is:starred')")
        migrate(vault_db, migrations, number)
        assert rows() == kept


# --- No format character but the joiners (#217) ------------------------------------------------

#: The zero-width non-joiner and joiner: the only format characters a new name can hold.
NON_JOINER, JOINER = chr(0x200C), chr(0x200D)
#: "Letters" in Persian: nameh, then the plural's ha, which is spelled after a non-joiner.
LETTERS_IN_PERSIAN = spelled(0x0646, 0x0627, 0x0645, 0x0647, 0x200C, 0x0647, 0x0627)
#: A family, a man, a woman and a girl, whom the joiner makes one emoji.
FAMILY = spelled(0x1F468, 0x200D, 0x1F469, 0x200D, 0x1F467)


def refused_for(code: int, called: str) -> str:
    """The message that refuses a name holding a format character, by its code point."""
    return f"A view's name can't hold U+{code:04X} ({called}), which may not show."


@pytest.mark.parametrize(
    ("code", "called"),
    [
        (0x200E, "LEFT-TO-RIGHT MARK"),
        (0x200B, "ZERO WIDTH SPACE"),
        (0x2060, "WORD JOINER"),
        (0xFEFF, "ZERO WIDTH NO-BREAK SPACE"),
        (0x200F, "RIGHT-TO-LEFT MARK"),
        (0x00AD, "SOFT HYPHEN"),
        (0x061C, "ARABIC LETTER MARK"),
        (0xE0001, "LANGUAGE TAG"),
    ],
    ids=["U+200E", "U+200B", "U+2060", "U+FEFF", "U+200F", "U+00AD", "U+061C", "U+E0001"],
)
def test_a_name_with_a_format_character_is_refused_by_its_code_point(
    vault: Vault, code: int, called: str
) -> None:
    """A name holding a format character, at its end, at its start or inside it, is refused, as
    a new view's and as another view's new name. The message names the character by its code
    point, and never holds it: most don't show."""
    character = chr(code)
    with closing(vault.open_db()) as vault_db:
        for name in (f"Work{character}", f"{character}Work", f"Wo{character}rk"):
            with pytest.raises(ViewError) as added:
                add_view(vault_db, name, "from:me")
            with pytest.raises(ViewError) as renamed:
                change_view(vault_db, starred_in(vault_db), name, "is:starred")
            for refused in (added, renamed):
                assert str(refused.value) == refused_for(code, called)
                assert character not in str(refused.value)
        assert names_in(vault_db) == DEFAULT_NAMES


@pytest.mark.parametrize(
    ("saved", "again"),
    [
        (LETTERS_IN_PERSIAN, LETTERS_IN_PERSIAN.replace(NON_JOINER, "")),
        (LETTERS_IN_PERSIAN.replace(NON_JOINER, ""), LETTERS_IN_PERSIAN),
        (FAMILY, FAMILY.replace(JOINER, "")),
        ("Work", f"{JOINER}Wo{NON_JOINER}rk{JOINER}"),
        # A joiner between two combining marks keeps normalizing from putting them in their
        # canonical order; left out first, it doesn't, so the marks compare in either order.
        ("x" + chr(0x0323) + chr(0x0301), "x" + chr(0x0301) + JOINER + chr(0x0323)),
    ],
    ids=["persian", "persian-without-first", "family", "latin", "combining-marks"],
)
def test_names_that_differ_only_by_a_joiner_are_one_name(
    vault: Vault, saved: str, again: str
) -> None:
    """A name can hold a zero-width non-joiner or joiner, as a Persian word or an emoji family
    does, and is saved as typed. Names compare without them, so with one saved, the other is
    refused as taken, as a new view's and as another view's new name, even where the two draw
    differently. The view saved can take it."""
    with closing(vault.open_db()) as vault_db:
        view = add_view(vault_db, saved, "from:me")
        assert view.name == saved
        with pytest.raises(ViewError) as added:
            add_view(vault_db, again, "is:unread")
        with pytest.raises(ViewError) as renamed:
            change_view(vault_db, starred_in(vault_db), again, "is:starred")
        clash = f'There is a view called "{again}" already.'
        assert str(added.value) == str(renamed.value) == clash
        assert names_in(vault_db) == [*DEFAULT_NAMES, saved]
        assert change_view(vault_db, view.id, again, "from:me") == View(view.id, again, "from:me")
        assert names_in(vault_db) == [*DEFAULT_NAMES, again]


@pytest.mark.parametrize(
    "kept",
    [
        f"Work{chr(0x200E)}",
        f"{chr(0xFEFF)}Work",
        f"Wo{chr(0x200B)}rk",
        f"Work{chr(0x2060)}",
        JOINER,
    ],
    ids=["U+200E", "U+FEFF", "U+200B", "U+2060", "a-joiner-alone"],
)
def test_a_view_saved_with_a_format_character_keeps_it_and_its_query_can_change(
    cache: sqlite3.Connection, vault: Vault, kept: str
) -> None:
    """A vault.db an earlier release wrote, or one made elsewhere, can hold a view whose name
    holds a format character, or is nothing but a joiner. The view keeps that name as it is
    while its query changes, as a view keeps a clash (#135); any other name it is given is
    checked as any. Once it has another, it can't have that one back."""
    with closing(vault.open_db()) as vault_db:
        with transaction(vault_db):
            vault_db.execute("INSERT INTO views (name, query) VALUES (?, ?)", (kept, "from:me"))
        view = views_of(cache, vault)[-1]
        assert view.name == kept
        assert change_view(vault_db, view.id, kept, "from:me after:1y") == View(
            view.id, kept, "from:me after:1y"
        )
        assert shown(cache, vault) == [*DEFAULTS, (kept, "from:me after:1y")]
        with pytest.raises(ViewError) as renamed:
            change_view(vault_db, view.id, f"Home{chr(0x200E)}", "from:me")
        assert str(renamed.value) == refused_for(0x200E, "LEFT-TO-RIGHT MARK")
        assert change_view(vault_db, view.id, "Home", "from:me").name == "Home"
        with pytest.raises(ViewError):
            change_view(vault_db, view.id, kept, "from:me")
        assert shown(cache, vault) == [*DEFAULTS, ("Home", "from:me")]
