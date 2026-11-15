"""A message's raw source (``V``): its bytes as the server sent them, made safe to draw (D20).

:func:`source_lines` turns the bytes into lines, on a thread worker, since a message can run to
many megabytes: read as UTF-8, with U+FFFD for what isn't, through
:func:`~mail_archive.core.text.safe_text`, so an escape sequence or a control character prints
inert. At most :data:`MAX_SOURCE` characters are shown. The bytes themselves are never changed:
the vault file, or the cached one, holds them all.
"""

from typing import Any

from rich.text import Text
from textual.binding import Binding
from textual.screen import ModalScreen
from textual.widgets import Log

from mail_archive.core.text import safe_text
from mail_archive.tui.text import one_line

#: The most characters of a message's source shown: a 10 MB attachment, as base64, runs past
#: 13 million, which no one reads on a screen.
MAX_SOURCE = 4 * 1024 * 1024


def source_lines(raw: bytes) -> list[str]:
    """Turn a message's bytes into lines safe to draw.

    Args:
        raw: The bytes, CRLF line endings and all.

    Returns:
        The lines; the last says how much more there is when the source is cut.
    """
    text = raw.decode("utf-8", "replace")
    rest = len(text) - MAX_SOURCE
    lines = safe_text(text[:MAX_SOURCE]).expandtabs(8).split("\n")
    if rest > 0:
        lines.append(f"[and {rest:,} more characters, not shown here]")
    return lines


class SourceScreen(ModalScreen[None]):
    """A message's source, scrolled with the arrows and page keys; ``Esc`` or ``q`` closes it."""

    DEFAULT_CSS = """
    SourceScreen { align: center middle; }
    SourceScreen > Log {
        width: 100%; height: 100%; border: round $accent; background: $surface;
    }
    """

    BINDINGS = [
        Binding("escape", "close", "Close", show=False),
        Binding("q", "close", "Close", show=False),
        Binding("V", "close", "Close", show=False),
    ]

    def __init__(self, lines: list[str], subject: str | None, **options: Any) -> None:
        """Make the screen.

        Args:
            lines: The source, from :func:`source_lines`.
            subject: The message's subject, for the title. Untrusted text.
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.lines = lines
        self.subject = subject

    def compose(self) -> Any:
        """Lay out the source.

        Yields:
            The log of its lines.
        """
        log = Log(auto_scroll=False, id="source")
        title = one_line(self.subject).strip()
        # Rich Text, as a str title would be read as markup: "[/]" in a subject crashes the app,
        # and "[@click=…]" runs an action on a click (D20).
        log.border_title = Text(f"Source · {title}") if title else "Source"
        yield log

    def on_mount(self) -> None:
        """Fill in the lines, from the top."""
        log = self.query_one(Log)
        log.write_lines(self.lines, scroll_end=False)
        log.focus()

    def action_close(self) -> None:
        """Close the source."""
        self.dismiss(None)
