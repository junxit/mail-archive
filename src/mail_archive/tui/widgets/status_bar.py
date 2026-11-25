"""The status bar: the state legend, a pending chord's first key, the selection, and the key
hints (docs/PLAN.md §6.1). Progress shows here, never as a modal: the app shows the running
jobs' progress, with the key that stops them, through :meth:`StatusBar.set_progress` (#29), and
whether mail is live, through :meth:`StatusBar.set_live` (#13)."""

from typing import Any

from rich.text import Text
from textual.widget import Widget

from mail_archive.core.state import NAMES, Place
from mail_archive.tui.theme import STATE_COLORS, UNICODE, Glyphs, color


class StatusBar(Widget):
    """The bottom line.

    Attributes:
        pending: A chord's first key while its second is awaited, as shown, or None.
        progress: A job's progress, or None.
        live: What live updates say, such as ``live``, or None.
        live_warning: Whether that is a warning, such as an account offline.
        selected: How many messages are selected, or Explorer's groups (#11).
        groups: Whether those are Explorer's groups.
        hints: The key hints, each a key as shown and what it does.
    """

    DEFAULT_CSS = """
    StatusBar { height: 1; padding: 0 1; background: $panel; color: $text; }
    """

    def __init__(self, *, glyphs: Glyphs = UNICODE, **options: Any) -> None:
        """Make the bar.

        Args:
            glyphs: The glyph set.
            **options: Textual's widget options.
        """
        super().__init__(**options)
        self.glyphs = glyphs
        self.pending: str | None = None
        self.progress: Text | None = None
        self.live: str | None = None
        self.live_warning = False
        self.selected = 0
        self.groups = False
        self.hints: list[tuple[str, str]] = []

    def set_pending(self, keys: str | None) -> None:
        """Show a chord's first key while its second is awaited, or clear it.

        Args:
            keys: The key, as shown, such as ``g``; None to clear.
        """
        self.pending = keys
        self.refresh()

    def set_progress(self, progress: Text | None) -> None:
        """Show a job's progress, as #29's archiving does, or clear it.

        Args:
            progress: What to show; None to clear.
        """
        self.progress = progress
        self.refresh()

    def set_live(self, text: str | None, *, warning: bool = False) -> None:
        """Show what live updates say, or clear it.

        Args:
            text: What they say, safe to draw, such as ``live``; None to clear.
            warning: Show it as a warning, as for an account offline.
        """
        self.live = text
        self.live_warning = warning
        self.refresh()

    def set_selected(self, count: int, *, groups: bool = False) -> None:
        """Show how many messages are selected, or how many of Explorer's groups (#11)."""
        self.selected = count
        self.groups = groups
        self.refresh()

    def set_hints(self, hints: list[tuple[str, str]]) -> None:
        """Show key hints, each a key as shown and what it does."""
        self.hints = hints
        self.refresh()

    def render(self) -> Text:
        """Draw the bar: the legend on the left, the hints on the right while there's room.

        Returns:
            The bar.
        """
        text = Text(no_wrap=True, overflow="ellipsis")
        for place in (Place.SERVER_ONLY, Place.IN_VAULT, Place.ONLY_COPY):
            text.append(self.glyphs.places[place], style=color(self, STATE_COLORS[place]))
            text.append(f" {NAMES[place]}  ")
        text.append(self.glyphs.backup, style=color(self, "state-backup"))
        text.append(" on backup drive")
        if self.pending is not None:
            text.append("   ")
            text.append(f" {self.pending} … ", style="reverse bold")
        if self.selected:
            what = (" group" if self.selected == 1 else " groups") if self.groups else ""
            text.append(f"   {self.selected:,}{what} selected", style="bold")
        if self.progress is not None:
            text.append("   ")
            text.append(self.progress)
        if self.live is not None:
            text.append("   ")
            text.append(self.live, style=color(self, "warning") if self.live_warning else "dim")
        hints = Text()
        for key, what in self.hints:
            hints.append(f"  {key}", style="bold")
            hints.append(f" {what}")
        room = self.size.width - text.cell_len - hints.cell_len
        if room > 0:
            text.append(" " * room)
            text.append(hints)
        return text
