"""The list's header: a folder's counts, "in your vault 790/812" with its bar, and how old its
states are when they may be stale, "as of 9:14 AM" (docs/PLAN.md §6.1 and §5.4); or, during a
search, what it found (#29)."""

from collections.abc import Callable
from datetime import datetime, tzinfo
from typing import Any

from rich.text import Text
from textual.widget import Widget

from mail_archive.core.listing import Header
from mail_archive.core.state import Place
from mail_archive.tui.text import as_of
from mail_archive.tui.theme import UNICODE, Glyphs, color


class ListHeader(Widget):
    """The counts above the list, and the bar of how much of the folder is in the vault."""

    DEFAULT_CSS = """
    ListHeader { height: 3; padding: 0 1; }
    """

    def __init__(
        self,
        *,
        now: Callable[[], datetime],
        tz: tzinfo | None = None,
        glyphs: Glyphs = UNICODE,
        **options: Any,
    ) -> None:
        """Make an empty header.

        Args:
            now: The clock, for "as of".
            tz: The zone times are shown in; None for the local one.
            glyphs: The glyph set.
            **options: Textual's widget options.
        """
        super().__init__(**options)
        self._now = now
        self._tz = tz
        self.glyphs = glyphs
        self.header: Header | None = None
        self.note: Text | None = None

    def show(self, header: Header | None) -> None:
        """Show a folder's counts, or none while they are read.

        Args:
            header: The counts.
        """
        self.header = header
        self.note = None
        self.refresh()

    def show_note(self, note: Text) -> None:
        """Show lines of their own in place of a folder's counts, such as what a search found.

        Args:
            note: Up to three lines, safe to draw.
        """
        self.header = None
        self.note = note
        self.refresh()

    def render(self) -> Text:
        """Draw three lines: the counts; the bar; then the vault's copies the server has none
        of, and how old the states are when they may be stale. Or the note in their place.

        Returns:
            The header.
        """
        if self.note is not None:
            return self.note
        if self.header is None:
            return Text("…", style="dim")
        counts = self.header.counts
        width = max(1, self.size.width)
        text = Text(no_wrap=True, overflow="ellipsis")
        text.append(f"{counts.messages:,} {'email' if counts.messages == 1 else 'emails'}")
        text.append(" · in your vault ", style="dim")
        text.append(f"{counts.in_vault:,}/{counts.messages:,}", style=color(self, "state-vault"))
        filled = round(width * counts.in_vault / counts.messages) if counts.messages else 0
        if counts.in_vault and not filled:
            filled = 1  # Some is in the vault: show a sliver.
        if counts.in_vault < counts.messages and filled == width:
            filled = width - 1  # Some isn't: leave a gap.
        text.append("\n")
        text.append(self.glyphs.bar_full * filled, style=color(self, "state-vault"))
        text.append(self.glyphs.bar_empty * (width - filled), style=color(self, "state-server"))
        details = Text()
        if counts.only_copy:
            details.append(
                f"{self.glyphs.places[Place.ONLY_COPY]} {counts.only_copy:,} only copy",
                style=color(self, "state-only"),
            )
        if counts.unconfirmed:
            if details:
                details.append(" · ", style="dim")
            details.append(f"{counts.unconfirmed:,} server copy unknown", style="dim")
        if self.header.stale:
            if details:
                details.append(" · ", style="dim")
            details.append(as_of(counts.as_of, self._now(), self._tz), style="italic")
        text.append("\n")
        text.append(details)
        return text
