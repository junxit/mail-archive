"""The ``?`` screen: every key in effect, overrides from ``[keys]`` included (D11).

The table is one text of fixed columns rather than a Rich table: the screen opens on the UI
thread, and a Rich table of every action is laid out several times as it is drawn, which takes
most of the 50 ms a handler may (#29's test of the UI thread). It is laid out for the width it
is drawn at: when that is narrower than the table, as at 80 columns, the descriptions are cut
short, so that each key and each name in ``[keys]`` still shows whole.
"""

from typing import Any

from rich.text import Text
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static

from mail_archive.tui.keys import ACTIONS, CHORD_TIMEOUT, KeyTable, display
from mail_archive.tui.text import NARROW

#: The table's headings.
HEADINGS = ("Keys", "Does", "Where", "Name in [keys]")

#: The column that gives up room when the table is drawn narrower than it is: the descriptions.
SHRINKS = HEADINGS.index("Does")


class KeysTable(Static):
    """The table: a line each, in columns as wide as their widest cell, two spaces apart, the
    descriptions cut short when it is drawn narrower than that.

    Attributes:
        rows: The headings, then a row for each action.
    """

    def __init__(self, rows: list[tuple[Text, ...]], **options: Any) -> None:
        """Make the table.

        Args:
            rows: The headings, then a row for each action.
            **options: Textual's widget options.
        """
        super().__init__(**options)
        self.rows = rows

    def render(self) -> Text:
        """Lay the table out for its width, which Textual draws it at again as it changes.

        Returns:
            The table.
        """
        widths = [max(row[column].cell_len for row in self.rows) for column in range(len(HEADINGS))]
        over = 1 + sum(widths) + 2 * (len(widths) - 1) - self.size.width
        if self.size.width and over > 0:  # A width of 0 is before the first layout.
            widths[SHRINKS] = max(widths[SHRINKS] - over, 0)
        table = Text()
        for number, row in enumerate(self.rows):
            line = Text(" ")
            for column, cell in enumerate(row):
                shown = cell
                if cell.cell_len > widths[column]:
                    shown = cell.copy()
                    shown.truncate(widths[column], overflow="ellipsis")
                line.append_text(shown)
                if column < len(row) - 1:
                    line.append(" " * (widths[column] - shown.cell_len + 2))
            if number:
                table.append("\n")
            table.append_text(line)
        return table


class HelpScreen(ModalScreen[None]):
    """The keys, each action's with what it does and where; Esc, q or ? closes it."""

    # Wide enough for the table beside the scroll bar it needs at 40 rows, so that no action's
    # name in [keys] is cut short; the bar's place is kept, so it doesn't lay the table out again
    # as it shows.
    DEFAULT_CSS = """
    HelpScreen { align: center middle; }
    HelpScreen > VerticalScroll {
        width: 100; max-width: 100%; height: auto; max-height: 90%;
        border: round $accent; background: $surface; padding: 0 1;
        scrollbar-gutter: stable;
    }
    HelpScreen #keys { text-wrap: nowrap; text-overflow: ellipsis; }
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
            yield KeysTable(self.rows(), id="keys")
            yield Static(self.note(), id="keys-note")

    def rows(self) -> list[tuple[Text, ...]]:
        """The table's rows: the headings, then each action's keys, description, where they
        work and name.

        Returns:
            The rows.
        """
        rows: list[tuple[Text, ...]] = [tuple(Text(heading, style="bold") for heading in HEADINGS)]
        for action in ACTIONS:
            shown = self.keys.shown(action.name)
            rows.append(
                (
                    Text(shown or "(none)", style="bold" if shown else "bold dim"),
                    Text(action.description),
                    Text(action.where, style="dim"),
                    Text(action.name, style="dim"),
                )
            )
        rows.append(
            (
                Text("enter, space", style="bold"),
                Text("Open a folder; fold it"),
                Text("Sidebar", style="dim"),
                Text(""),
            )
        )
        return rows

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
