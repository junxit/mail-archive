"""The ``?`` screen: every key in effect, overrides from ``[keys]`` included (D11)."""

from typing import Any

from rich.table import Table
from rich.text import Text
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static

from mail_archive.tui.keys import ACTIONS, CHORD_TIMEOUT, KeyTable, display
from mail_archive.tui.text import NARROW


class HelpScreen(ModalScreen[None]):
    """The keys, each action's with what it does and where; Esc, q or ? closes it."""

    # Wide enough for the table and the scroll bar it needs at 40 rows, so that no action's name
    # in [keys] is cut short.
    DEFAULT_CSS = """
    HelpScreen { align: center middle; }
    HelpScreen > VerticalScroll {
        width: 100; max-width: 100%; height: auto; max-height: 90%;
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
        """Say how chords and overrides work, and how a narrow terminal shows the panes.

        Returns:
            The note.
        """
        said = [
            f"{display(keys[0])} {does}"
            for name, does in (("open_message", "opens a message"), ("clear", "goes back"))
            if (keys := self.keys.keys_for(name))
        ]
        sidebar = self.keys.keys_for("toggle_sidebar")
        narrow = f"Below {NARROW} columns, the reader takes the list's place"
        narrow += f" ({', '.join(said)})" if said else ""
        narrow += f"; the sidebar hides, and {display(sidebar[0])} shows it." if sidebar else "."
        return Text(
            f"\nA chord such as g i is two keys, the second within {CHORD_TIMEOUT:g} second. "
            'Change any key under [keys] in config.toml: next_message = "n, down", say.\n'
            f"{narrow}",
            style="dim",
        )
