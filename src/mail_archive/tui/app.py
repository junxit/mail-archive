"""The Textual app: an empty three-pane shell that Phase 1 fills in."""

from typing import ClassVar

from textual.app import App, ComposeResult
from textual.binding import BindingType
from textual.containers import Horizontal
from textual.widgets import Footer, Header, Static


class MailArchiveApp(App[None]):
    """The mail-archive terminal app.

    The layout follows MailVault's three panes: accounts and folders on the left, the message
    list in the middle and the reader on the right.
    """

    TITLE = "mail-archive"
    CSS = """
    #panes { height: 1fr; }
    #sidebar, #messages, #reader { height: 1fr; padding: 0 1; }
    #sidebar { width: 24; border-right: solid $panel; }
    #messages { width: 1fr; border-right: solid $panel; }
    #reader { width: 1fr; content-align: center middle; color: $text-muted; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [("q", "quit", "Quit")]

    def compose(self) -> ComposeResult:
        """Lay out the header, the three panes and the footer.

        Yields:
            The app's widgets, top to bottom.
        """
        yield Header()
        with Horizontal(id="panes"):
            yield Static("No accounts yet.", id="sidebar")
            yield Static("", id="messages")
            yield Static("Select an email to read.", id="reader")
        yield Footer()
