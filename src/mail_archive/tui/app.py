"""The Textual app: an empty three-pane shell that Phase 1 fills in."""

from typing import ClassVar

from textual.app import App, ComposeResult
from textual.binding import BindingType
from textual.containers import Horizontal
from textual.widgets import Footer, Header, Static

from mail_archive.backends import Backends


class MailArchiveApp(App[None]):
    """The mail-archive terminal app.

    The layout follows MailVault's three panes: accounts and folders on the left, the message
    list in the middle and the reader on the right.

    Attributes:
        backends: What the app works on: the run's config file, app data dir and vault, its
            passwords and its sessions, which with ``--demo`` are the demo mailbox's. The app
            reaches them only through this.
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

    def __init__(self, backends: Backends) -> None:
        """Create the app.

        Args:
            backends: What the app works on, from the command line.
        """
        super().__init__()
        self.backends = backends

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
