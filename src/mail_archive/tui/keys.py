"""The TUI's keys: every action, its default keys, and the overrides from ``[keys]`` (D11).

Every key the TUI answers to is in :data:`ACTIONS`, so the help screen (``?``), the command
palette and the status bar's hints all read one table. ``[keys]`` in ``config.toml`` maps an
action's name to the keys that replace its defaults, separated by commas, such as
``next_message = "n, down"``. A key is a character (``"?"``), a name Textual gives a key
(``"escape"``, ``"pagedown"``, ``"f5"``), either with modifiers (``"ctrl+r"``,
``"shift+tab"``), or a chord of two keys with a space between, such as ``"g i"``: the second
must follow the first within :data:`CHORD_TIMEOUT` seconds.

**How overrides combine.** An override replaces its action's default keys. A key it names is
also taken from any other action's defaults: the same key or chord, and a key alone that a
chord starts with, either way round, since that chord would never get its second key. So
overriding ``quit = "g"`` drops the default chords ``g i``, ``g s`` and ``g d``, while
``quit = "g q"`` leaves them be. Two overrides that clash leave the key to the first, and the
other is warned about. An action that isn't known, as one from a later release, and a key that
can't be read are warned about and left out; the defaults stand.

Typical usage example:

    table = KeyTable.from_config(config.keys)
    for warning in table.warnings:
        app.notify(warning, severity="warning")
    keys = table.keys_for("next_message")  # (("j",), ("down",))
"""

import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field

from textual.keys import Keys, format_key

#: How long a chord's second key may take, in seconds (docs/PLAN.md §6.2).
CHORD_TIMEOUT = 1.0

#: A key spec: one key, or a chord of two.
type KeySpec = tuple[str, ...]

#: The modifiers Textual puts before a key's name.
MODIFIERS = ("ctrl", "shift", "alt", "meta", "super", "hyper")


@dataclass(frozen=True, slots=True)
class Action:
    """One thing a key can do.

    Attributes:
        name: What ``[keys]`` calls it, and the App's action method: ``action_<name>``.
        keys: Its default keys.
        description: What it does, for the help screen and the command palette.
        where: Where its keys work, for the help screen (D11: keys are scoped to the pane).
        priority: Whether its keys come before the focused pane's own, as the command
            palette's must.
    """

    name: str
    keys: tuple[KeySpec, ...]
    description: str
    where: str = "Anywhere"
    priority: bool = False


#: Every action, in the order the help screen lists them (docs/PLAN.md §6.2, Phase 1).
#: ``open_link``'s keys open link 1, 2 and so on, in their order: overriding it with
#: ``"f1, f2"`` makes f1 open the first link.
ACTIONS: tuple[Action, ...] = (
    Action("next_message", (("j",), ("down",)), "Next message or folder", "List, sidebar"),
    Action("previous_message", (("k",), ("up",)), "Previous message or folder", "List, sidebar"),
    Action("page_down", (("pagedown",),), "A page down", "List"),
    Action("page_up", (("pageup",),), "A page up", "List"),
    Action("first_message", (("home",),), "First message", "List"),
    Action("last_message", (("end",),), "Last message", "List"),
    # In the list's pane: Explorer's groups (#11) show there too.
    Action("select", (("x",), ("space",)), "Select or deselect a message or a group", "List"),
    Action("open_message", (("enter",),), "Read the message, or open the group", "List"),
    Action("expand_thread", (("right",),), "Show a conversation's messages, or groups", "List"),
    Action("collapse_thread", (("left",),), "Hide a conversation's messages, or groups", "List"),
    Action(
        "toggle_folds",
        (("enter",), ("space",)),
        "Show or hide quoted text and signatures",
        "Reader",
    ),
    Action(
        "open_link",
        tuple((str(number),) for number in range(1, 10)),
        "Open link 1 to 9, once its target is shown",
        "Reader, list",
    ),
    Action("list_links", (("L",),), "List the links", "Reader, list"),
    Action("save_attachment", (("o",),), "Save an attachment", "Reader, list"),
    Action("view_source", (("V",),), "Show the raw source", "Reader, list"),
    Action("clear", (("escape",),), "Clear the selection, or close the search"),
    Action("archive", (("e",),), "Archive the message, selection or folder"),
    Action("mark_read", (("U",),), "Mark read or unread, on the server", "Reader, list"),
    Action("star", (("s",),), "Star or unstar, on the server", "Reader, list"),
    Action("move", (("m",),), "Move to another folder, on the server", "Reader, list"),
    Action("delete", (("number_sign",),), "Delete: to the server's Trash", "Reader, list"),
    Action("undo", (("u",),), "Undo the last change to the server"),
    Action("remove_from_vault", (("R",),), "Remove from vault, to the vault bin", "Reader, list"),
    Action("export", (("X",),), "Export as MBOX or .eml files"),
    Action("vault_bin", (("g", "b"),), "The vault bin: put back, or purge"),
    Action("search", (("slash",),), "Search all mail; in Explorer, the group"),
    Action("search_folder", (("S",),), "Search the whole folder"),
    Action("new_view", (("N",),), "Save a view: the search, or a new query"),
    Action("edit_view", (("E",),), "Edit or delete a saved view"),
    Action("sync", (("ctrl+r",),), "Sync every account now"),
    Action("cancel", (("ctrl+x",),), "Stop the archive or sync that is running"),
    Action("go_to_inbox", (("g", "i"),), "Go to Inbox"),
    Action("go_to_sent", (("g", "s"),), "Go to Sent"),
    Action("go_to_drafts", (("g", "d"),), "Go to Drafts"),
    Action("all_inboxes", (("g", "a"),), "Go to All Inboxes"),
    Action("scope", (("z",),), "Scope: All, Server, Vault"),
    Action("explorer", (("v",),), "Explorer: the folder as a tree, or the List"),
    Action("explorer_up", (("backspace",),), "Up a level", "Explorer"),
    Action("browse_by", (("b",),), "Browse by date, sender or conversation", "Explorer"),
    Action("date_detail", (("d",),), "Date groups down to months or to days", "Explorer"),
    # Phase 3 (#15): uppercase B and D, as b and d are Explorer's.
    Action("bulk", (("B",),), "Bulk operations: a folder's mail by date"),
    Action(
        "archive_delete", (("D",),), "Archive & delete: archive, verify, delete", "Reader, list"
    ),
    Action("next_pane", (("tab",),), "Next pane"),
    Action("previous_pane", (("shift+tab",),), "Previous pane"),
    Action("left_pane", (("h",),), "The pane to the left"),
    Action("right_pane", (("l",),), "The pane to the right"),
    Action("toggle_sidebar", (("backslash",),), "Show or hide the sidebar"),
    Action("settings", (("comma",),), "Settings: look, files, accounts"),
    Action("help", (("question_mark",),), "Show the keys"),
    Action("command_palette", (("ctrl+p",),), "Every action, by name", priority=True),
    Action("quit", (("q",),), "Quit"),
)

#: The actions by name.
BY_NAME: Mapping[str, Action] = {action.name: action for action in ACTIONS}

#: Key names Textual gives keys that aren't characters, such as ``escape`` and ``f5``.
_NAMED = frozenset(key.value for key in Keys) | {"space"}


def key_name(text: str) -> str | None:
    """Read a key as typed in ``[keys]``, and name it as Textual does.

    Args:
        text: The key, such as ``"?"``, ``"ctrl+r"`` or ``"escape"``.

    Returns:
        Textual's name for it, such as ``"question_mark"``; or None when it can't be read.
    """
    text = text.strip()
    if not text or any(character.isspace() for character in text):
        return None
    *modifiers, base = text.split("+") if len(text) > 1 else [text]
    if any(modifier.lower() not in MODIFIERS for modifier in modifiers) or not base:
        return None
    if len(base) == 1:
        base = _character_name(base)
        if base is None:
            return None
    elif base.lower() in _NAMED:
        base = base.lower()
    elif not _names_a_character(base):
        return None
    return "+".join([*(modifier.lower() for modifier in modifiers), base])


def _character_name(character: str) -> str | None:
    """Name a printable character as Textual names its key: ``?`` is ``question_mark``."""
    if not character.isprintable():
        return None
    if character.isalnum():
        return character
    try:
        name = unicodedata.name(character).lower().replace("-", "_").replace(" ", "_")
    except ValueError:
        return None
    replacements = {
        "solidus": "slash",
        "reverse_solidus": "backslash",
        "commercial_at": "at",
        "hyphen_minus": "minus",
        "plus_sign": "plus",
        "low_line": "underscore",
    }
    return replacements.get(name, name)


def _names_a_character(name: str) -> bool:
    """Say whether a name is Textual's for a character's key, such as ``question_mark``."""
    for each in (name, name.lower()):
        try:
            unicodedata.lookup(each.replace("_", " "))
        except KeyError:
            continue
        return True
    return name.lower() in {"slash", "backslash", "at", "minus", "plus", "underscore"}


def parse_keys(text: str) -> tuple[KeySpec, ...] | None:
    """Read the keys an override gives: one or more, separated by commas.

    Args:
        text: The override's value, such as ``"n, down"`` or ``"g i"``.

    Returns:
        The keys, each one key or a chord of two; or None when any can't be read.
    """
    specs = []
    for part in text.split(","):
        names = [key_name(key) for key in part.split()]
        if not 1 <= len(names) <= 2 or None in names:
            return None
        specs.append(tuple(name for name in names if name is not None))
    return tuple(specs)


def _clash(one: KeySpec, other: KeySpec) -> bool:
    """Say whether two keys can't both be bound: the same key or chord, or a key alone and a
    chord that starts with it, which would never get its second key."""
    if len(one) == len(other):
        return one == other
    return one[0] == other[0]


def display(spec: KeySpec) -> str:
    """Show a key or a chord as the help screen and the status bar do, such as ``g i``."""
    return " ".join(_display_key(key) for key in spec)


def _display_key(key: str) -> str:
    """Show one key: ``question_mark`` is ``?``, ``down`` is ``↓``, ``ctrl+p`` stays."""
    *modifiers, base = key.split("+") if len(key) > 1 else [key]
    return "+".join([*modifiers, format_key(base)])


@dataclass(frozen=True)
class KeyTable:
    """The keys in effect: the defaults, with the config's overrides applied.

    Attributes:
        keys: Each action's keys, by its name. An action can be left with none.
        warnings: What couldn't be applied, one line each, for the user.
    """

    keys: Mapping[str, tuple[KeySpec, ...]]
    warnings: tuple[str, ...] = field(default=())

    @classmethod
    def from_config(cls, overrides: Mapping[str, str]) -> KeyTable:
        """Apply ``[keys]`` to the defaults, as the module docstring says.

        Args:
            overrides: Action name to keys, from :attr:`mail_archive.config.Config.keys`.

        Returns:
            The table.
        """
        warnings: list[str] = []
        chosen: dict[str, tuple[KeySpec, ...]] = {}
        claimed: dict[KeySpec, str] = {}  # Each key or chord an override names, to its action.
        for name, text in overrides.items():
            if name not in BY_NAME:
                warnings.append(f"keys.{name}: no such action; `?` lists them")
                continue
            specs = parse_keys(text)
            if specs is None:
                warnings.append(
                    f'keys.{name}: can\'t read {text!r}; give keys such as "x", "ctrl+r" or '
                    '"g i", with commas between them'
                )
                continue
            kept = []
            for spec in specs:
                other = next((claimed[each] for each in claimed if _clash(spec, each)), None)
                if other is not None and other != name:
                    warnings.append(f"keys.{name}: {display(spec)} is keys.{other}'s already")
                    continue
                claimed[spec] = name
                kept.append(spec)
            chosen[name] = tuple(kept)
        keys: dict[str, tuple[KeySpec, ...]] = {}
        for action in ACTIONS:
            if action.name in chosen:
                keys[action.name] = chosen[action.name]
            else:
                keys[action.name] = tuple(
                    spec for spec in action.keys if not any(_clash(spec, each) for each in claimed)
                )
        return cls(keys, tuple(warnings))

    def keys_for(self, name: str) -> tuple[KeySpec, ...]:
        """The keys an action has, by its name."""
        return self.keys.get(name, ())

    def shown(self, name: str) -> str:
        """An action's keys as the help screen shows them, such as ``j, ↓``, or ``1–9`` for a
        run of digits; empty for none."""
        specs = self.keys_for(name)
        digits = [spec[0] for spec in specs if len(spec) == 1 and spec[0].isdigit()]
        if len(specs) > 2 and len(digits) == len(specs):
            numbers = [int(digit) for digit in digits]
            if numbers == list(range(numbers[0], numbers[0] + len(numbers))):
                return f"{digits[0]}–{digits[-1]}"
        return ", ".join(display(spec) for spec in specs)

    def link_number(self, key: str) -> int | None:
        """Which link a key of ``open_link`` opens: the first of its keys opens link 1.

        Args:
            key: The key, as Textual names it.

        Returns:
            The link's number, or None when the key isn't one of ``open_link``'s.
        """
        for number, spec in enumerate(self.keys_for("open_link"), 1):
            if spec == (key,):
                return number
        return None

    @property
    def chords(self) -> dict[str, dict[str, str]]:
        """The chords: each first key, to each second key's action name."""
        chords: dict[str, dict[str, str]] = {}
        for name, specs in self.keys.items():
            for spec in specs:
                if len(spec) == 2:
                    chords.setdefault(spec[0], {})[spec[1]] = name
        return chords

    @property
    def singles(self) -> list[tuple[str, str]]:
        """The keys that stand alone, each with its action's name, in the table's order."""
        return [
            (spec[0], action.name)
            for action in ACTIONS
            for spec in self.keys_for(action.name)
            if len(spec) == 1
        ]
