"""The ``?`` screen: every key in effect, overrides from ``[keys]`` included (D11)."""

from typing import Any

from rich.table import Table
from rich.text import Text
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static

from mail_archive.tui.keys import ACTIONS, CHORD_TIMEOUT, KeyTable


class HelpScreen(ModalScreen[None]):
    """The keys, each action's with what it does and where; Esc, q or ? closes it."""

    DEFAULT_CSS = """
    HelpScreen { align: center middle; }
    HelpScreen > VerticalScroll {
        width: 96; max-width: 100%; height: auto; max-height: 90%;
        border: round $accent; background: $surface; padding: 0 1;
    }
    """

    BINDINGS = [
        Binding("escape", "dismiss", "Close", show=False),
        Binding("q", "dismiss", "Close", show=False),
        Binding("question_mark", "dismiss", "Close", show=False),
    ]

    def __init__(self, keys: KeyTable, **options: Any) -> None:
        """Make the screen.

        Args:
            keys: The keys in effect.
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.keys = keys

    def compose(self) -> Any:
        """Lay out the table of keys.

        Yields:
            The scrolling table.
        """
        with VerticalScroll() as scroll:
            scroll.border_title = "Keys"
            yield Static(self.table(), id="keys")
            yield Static(self.note(), id="keys-note")

    def table(self) -> Table:
        """Build the table: each action's keys, name, description and where they work.

        Returns:
            The table.
        """
        table = Table(box=None, expand=True, padding=(0, 1), show_edge=False)
        table.add_column(Text("Keys"), style="bold", no_wrap=True)
        table.add_column(Text("Does"), no_wrap=True)
        table.add_column(Text("Where"), style="dim", no_wrap=True)
        table.add_column(Text("Name in [keys]"), style="dim", no_wrap=True)
        for action in ACTIONS:
            shown = self.keys.shown(action.name)
            table.add_row(
                Text(shown or "(none)", style="" if shown else "dim"),
                Text(action.description),
                Text(action.where),
                Text(action.name),
            )
        table.add_row(
            Text("enter, space", style="bold"),
            Text("Open a folder; fold it"),
            Text("Sidebar"),
            Text(""),
        )
        return table

    def note(self) -> Text:
        """Say how chords and overrides work.

        Returns:
            The note.
        """
        return Text(
            f"\nA chord such as g i is two keys, the second within {CHORD_TIMEOUT:g} second. "
            'Change any key under [keys] in config.toml: next_message = "n, down", say.',
            style="dim",
        )
