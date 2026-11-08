"""The reader pane: for now, the chosen message's state banner and headers (docs/PLAN.md §6.1).

#8 adds the body, its links and its attachments below the headers, and the reader's own keys,
scoped to this pane (D11): folds on ``space`` and ``Enter``, links on ``1``-``9``. Every string
from mail is drawn as Rich ``Text`` from :func:`~mail_archive.tui.text.one_line` (D20).
"""

from datetime import tzinfo
from typing import Any

from rich.style import Style
from rich.text import Text
from textual.containers import VerticalScroll
from textual.widgets import Static

from mail_archive.core.listing import Details, Row
from mail_archive.tui.text import banner, full_date, mailbox, one_line, subject
from mail_archive.tui.theme import STATE_COLORS, UNICODE, Glyphs, color


class ReaderPane(VerticalScroll):
    """The chosen message: for now, its state banner and headers.

    Attributes:
        row: The message shown, or None.
    """

    DEFAULT_CSS = """
    ReaderPane { padding: 0 1; }
    ReaderPane > #reader-banner { margin-bottom: 1; }
    """

    #: What the pane says while no message is chosen.
    EMPTY = "Select an email to read."

    def __init__(self, *, tz: tzinfo | None = None, glyphs: Glyphs = UNICODE, **options: Any):
        """Make an empty pane.

        Args:
            tz: The zone dates are shown in; None for the local one.
            glyphs: The glyph set.
            **options: Textual's widget options.
        """
        super().__init__(**options)
        self._tz = tz
        self.glyphs = glyphs
        self.row: Row | None = None

    def compose(self) -> Any:
        """Lay out the banner and the headers.

        Yields:
            The two parts.
        """
        yield Static(Text(self.EMPTY, style="dim"), id="reader-banner")
        yield Static(Text(), id="reader-headers")

    def show(self, row: Row | None, details: Details | None, folder: str | None = None) -> None:
        """Show a message's banner and headers, or nothing.

        Args:
            row: The message's row in the list.
            details: Its headers, once read.
            folder: Where it is, such as ``INBOX · Personal``, already safe to draw.
        """
        self.row = row
        banner_part = self.query_one("#reader-banner", Static)
        headers_part = self.query_one("#reader-headers", Static)
        if row is None:
            self.border_title = None
            banner_part.update(Text(self.EMPTY, style="dim"))
            headers_part.update(Text())
            return
        state = row.state
        shade = color(self, STATE_COLORS[state.place])
        line = Text()
        line.append(f"{self.glyphs.places[state.place]} ", style=shade + Style(bold=True))
        line.append(banner(state), style=shade)
        if state.backup:
            line.append(f" {self.glyphs.backup}", style=color(self, "state-backup"))
        banner_part.update(line)
        title = subject(details.subject if details is not None else row.subject)
        self.border_title = Text(title)
        headers_part.update(_headers(row, details, folder, self._tz))
        self.scroll_home(animate=False)


def _headers(row: Row, details: Details | None, folder: str | None, tz: tzinfo | None) -> Text:
    """Lay out a message's headers: From, To, Cc, Date and Subject; the Date header is the
    sender's own claim (D18), and the time the server received it stands in for a missing one.
    """
    lines: list[tuple[str, str]] = []
    if details is None:
        lines.append(("From", mailbox(row.from_name, row.from_address)))
        lines.append(("Subject", subject(row.subject)))
    else:
        lines.append(("From", mailbox(details.from_name, details.from_address)))
        to = ", ".join(filter(None, (mailbox(name, address) for name, address in details.to)))
        cc = ", ".join(filter(None, (mailbox(name, address) for name, address in details.cc)))
        if to:
            lines.append(("To", to))
        if cc:
            lines.append(("Cc", cc))
        if not to and not cc and details.recipients:
            lines.append(("To, Cc", one_line(details.recipients)))
        if details.date is not None:
            lines.append(("Date", full_date(details.date, tz)))
        elif row.date is not None:
            lines.append(("Received", full_date(row.date, tz)))
        lines.append(("Subject", subject(details.subject)))
    if folder:
        lines.append(("Folder", folder))
    text = Text()
    for number, (name, value) in enumerate(lines):
        if number:
            text.append("\n")
        text.append(f"{name}: ", style="bold")
        text.append(value)
    return text
