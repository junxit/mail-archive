"""The key table (#7, D11): reading keys, applying ``[keys]`` overrides, and chords."""

import pytest

from mail_archive.tui.keys import ACTIONS, BY_NAME, KeyTable, display, key_name, parse_keys


@pytest.mark.parametrize(
    ("typed", "named"),
    [
        ("j", "j"),
        ("D", "D"),
        ("?", "question_mark"),
        ("#", "number_sign"),
        ("/", "slash"),
        (",", "comma"),
        ("escape", "escape"),
        ("Escape", "escape"),
        ("pagedown", "pagedown"),
        ("f5", "f5"),
        ("space", "space"),
        ("ctrl+r", "ctrl+r"),
        ("Ctrl+R", "ctrl+R"),
        ("shift+tab", "shift+tab"),
        ("ctrl+question_mark", "ctrl+question_mark"),
        ("question_mark", "question_mark"),
    ],
)
def test_keys_are_named_as_textual_names_them(typed: str, named: str) -> None:
    """A key in [keys] is a character, or a name Textual gives a key, with modifiers or not."""
    assert key_name(typed) == named


@pytest.mark.parametrize("typed", ["", " ", "ctrl+", "nonsense", "ctrl+nonsense", "hyper-x", "a b"])
def test_keys_that_cant_be_read_are_refused(typed: str) -> None:
    """Something that names no key reads as None."""
    assert key_name(typed) is None


def test_overrides_list_keys_and_chords_with_commas_between() -> None:
    """An override gives one or more keys, each a key alone or a chord of two."""
    assert parse_keys("n") == (("n",),)
    assert parse_keys("n, down") == (("n",), ("down",))
    assert parse_keys("g i") == (("g", "i"),)
    assert parse_keys("g i, ctrl+i") == (("g", "i"), ("ctrl+i",))
    assert parse_keys("g i j") is None  # A chord is two keys at most.
    assert parse_keys("n,") is None
    assert parse_keys("n, nonsense") is None


def test_the_defaults_are_the_plans() -> None:
    """With no overrides, every action has its default keys (docs/PLAN.md §6.2)."""
    table = KeyTable.from_config({})
    assert table.warnings == ()
    assert table.keys_for("next_message") == (("j",), ("down",))
    assert table.keys_for("go_to_inbox") == (("g", "i"),)
    assert table.chords == {
        "g": {
            "b": "vault_bin",
            "i": "go_to_inbox",
            "s": "go_to_sent",
            "d": "go_to_drafts",
            "a": "all_inboxes",
        }
    }
    assert table.shown("next_message") == "j, ↓"
    assert table.shown("help") == "?"
    assert table.shown("clear") == "esc"
    assert {name for _, name in table.singles} == {
        action.name for action in ACTIONS if action.name not in table.chords["g"].values()
    }


def test_an_override_replaces_its_actions_keys() -> None:
    """The keys an override gives replace the action's defaults."""
    table = KeyTable.from_config({"next_message": "n", "go_to_sent": "g t"})
    assert table.keys_for("next_message") == (("n",),)
    assert table.chords["g"] == {
        "b": "vault_bin",
        "i": "go_to_inbox",
        "t": "go_to_sent",
        "d": "go_to_drafts",
        "a": "all_inboxes",
    }
    assert table.warnings == ()


def test_an_override_takes_its_key_from_another_actions_defaults() -> None:
    """A key an override names leaves the action whose default it was; a key alone that a
    chord starts with takes the chord's place, and a chord takes a key alone's."""
    table = KeyTable.from_config({"scope": "x"})
    assert table.keys_for("select") == (("space",),)
    table = KeyTable.from_config({"quit": "g"})
    assert table.keys_for("quit") == (("g",),)
    assert table.chords == {}
    assert table.keys_for("go_to_inbox") == ()
    table = KeyTable.from_config({"quit": "g q"})
    assert table.chords["g"] == {
        "b": "vault_bin",
        "i": "go_to_inbox",
        "s": "go_to_sent",
        "d": "go_to_drafts",
        "a": "all_inboxes",
        "q": "quit",
    }
    table = KeyTable.from_config({"go_to_inbox": "z i"})
    assert table.keys_for("scope") == ()  # Its z now starts a chord.
    assert table.chords == {
        "g": {"b": "vault_bin", "s": "go_to_sent", "d": "go_to_drafts", "a": "all_inboxes"},
        "z": {"i": "go_to_inbox"},
    }


def test_clashing_overrides_leave_the_key_to_the_first() -> None:
    """Two overrides that name the same key: the first in the file keeps it, and the other is
    warned about."""
    table = KeyTable.from_config({"quit": "e", "scope": "e, s"})
    assert table.keys_for("quit") == (("e",),)
    assert table.keys_for("scope") == (("s",),)
    assert table.warnings == ("keys.scope: e is keys.quit's already",)


def test_overrides_that_cant_apply_are_warned_about_and_left_out() -> None:
    """An action that isn't known, as from a later release, and keys that can't be read, are
    warned about; the defaults stand."""
    table = KeyTable.from_config({"compose": "c", "quit": "ctrl+nonsense"})
    assert table.keys_for("quit") == BY_NAME["quit"].keys
    assert table.warnings == (
        "keys.compose: no such action; `?` lists them",
        'keys.quit: can\'t read \'ctrl+nonsense\'; give keys such as "x", "ctrl+r" or '
        '"g i", with commas between them',
    )


def test_keys_show_as_the_help_screen_shows_them() -> None:
    """Keys show by their characters or Textual's short names."""
    assert display(("question_mark",)) == "?"
    assert display(("down",)) == "↓"
    assert display(("pagedown",)) == "pgdn"
    assert display(("ctrl+p",)) == "ctrl+p"
    assert display(("g", "i")) == "g i"
