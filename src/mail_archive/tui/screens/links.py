"""A message's links: the list (``L``), and the confirmation before one opens (docs/PLAN.md §6.1).

A link opens only once the user has seen its full target and confirmed it: ``1``-``9`` and the
list both lead to :class:`ConfirmLink`, which shows the URL that opens, from
:func:`~mail_archive.core.mime.link_target`: http or https, in ASCII, its host in punycode, so
it is the real target. Only then does :func:`open_in_browser` hand it to the system browser,
the one place in the app that may (D16: a link the user chooses is a network peer). The
confirmation ignores ``Enter`` for its first moments
(:data:`~mail_archive.tui.screens.CONFIRM_DELAY`), so a key typed ahead never opens a link
unseen. A link that isn't a web link, such as ``javascript:`` or ``mailto:``, is shown, and
doesn't open.

**For link safety (#21).** :func:`link_warnings` is where the warnings go that the confirmation
shows, such as for link text that names another domain than its target. It finds none yet.

Every string from mail is drawn through :func:`~mail_archive.tui.text.one_line` as Rich
``Text`` (D20).
"""

import time
import webbrowser
from collections.abc import Sequence
from typing import Any

from rich.cells import cell_len, set_cell_size
from rich.text import Text
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from mail_archive.core.mime import WEB_SCHEMES, Link, link_target
from mail_archive.tui import screens
from mail_archive.tui.text import one_line

#: The most cells of a link's text shown: one short line.
TEXT_CELLS = 60


def link_warnings(link: Link, target: str | None) -> tuple[str, ...]:
    """Say what is suspicious about a link, for its confirmation: none yet; #21 adds its checks.

    Args:
        link: The link.
        target: The URL it opens, or None when it doesn't open.

    Returns:
        A warning per problem, each one line.
    """
    return ()


def open_in_browser(url: str) -> bool:
    """Open a confirmed web link in the system browser. It runs on a thread worker, since the
    browser can take a moment to start.

    Args:
        url: The target, as :func:`~mail_archive.core.mime.link_target` gave it: nothing else
            is opened, so a URL it wouldn't give, such as a ``file:`` one, opens nothing.

    Returns:
        Whether the browser took it.
    """
    if link_target(url) != url:
        return False
    return webbrowser.open(url, new=2)


def short_text(text: str) -> str:
    """A link's text as the lists and the confirmation show it: on one short line, cut with an
    ellipsis past :data:`TEXT_CELLS`, so that no text, however padded, can show a target of
    its own below it.

    Args:
        text: The text. Untrusted, and it can run to megabytes.

    Returns:
        The text, safe to draw.
    """
    kept = text[: TEXT_CELLS * 8]  # Cut first: the rest is never drawn.
    shown = one_line(kept).strip()
    if len(kept) == len(text) and cell_len(shown) <= TEXT_CELLS:
        return shown
    return set_cell_size(shown, TEXT_CELLS - 1).rstrip() + "…"


def describe(link: Link) -> Text:
    """A link as the lists show it: ``[1] its text`` and, below, ``→ its target``; or, for an
    address in plain text, ``[1] its target`` alone."""
    text = Text()
    text.append(f"[{link.number}] ", style="bold")
    shown = short_text(link.texts[0]) if link.texts else ""
    if shown:
        text.append(shown)
        text.append("\n    → ")
    target = link_target(link.url)
    if target is not None:
        text.append(target)
    else:
        text.append(one_line(link.url), style="dim")
        text.append("  (not a web link: it doesn't open from here)", style="dim")
    return text


class LinkList(ModalScreen[Link | None]):
    """Every link of the message; ``Enter`` goes on to the chosen one's confirmation."""

    DEFAULT_CSS = """
    LinkList { align: center middle; }
    LinkList > VerticalScroll {
        width: 100; max-width: 100%; height: auto; max-height: 90%;
        border: round $accent; background: $surface; padding: 0 1;
    }
    LinkList OptionList { height: auto; max-height: 30; border: none; }
    """

    BINDINGS = [
        Binding("escape", "close", "Close", show=False),
        Binding("q", "close", "Close", show=False),
    ]

    def __init__(self, links: Sequence[Link], **options: Any) -> None:
        """Make the list.

        Args:
            links: The message's links.
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.links = tuple(links)

    def compose(self) -> Any:
        """Lay out the links, and a line on the keys.

        Yields:
            The scrolling list.
        """
        with VerticalScroll() as scroll:
            count = len(self.links)
            scroll.border_title = f"{count} link{'' if count == 1 else 's'}"
            yield OptionList(*(Option(describe(link), id=str(link.number)) for link in self.links))
            yield Static(Text("enter open · esc close", style="dim"))

    def on_mount(self) -> None:
        """Start on the first link."""
        links = self.query_one(OptionList)
        links.highlighted = 0
        links.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Go on with the chosen link."""
        event.stop()
        self.dismiss(self.links[event.option_index])

    def action_close(self) -> None:
        """Close the list, choosing nothing."""
        self.dismiss(None)


class ConfirmLink(ModalScreen[bool]):
    """A link's full target, before it opens: ``Enter`` opens it in the browser, ``Esc`` doesn't.

    The target comes first, under the question, in a box of its own that scrolls only when the
    target is too long to show at once; the link's text follows on one short line
    (:func:`short_text`). So no text, however long or padded, can push the target out of sight
    or show another as if it were the target.

    Attributes:
        link: The link.
        target: The URL that opens, or None when it doesn't open.
        warnings: What :func:`link_warnings` found.
    """

    DEFAULT_CSS = """
    ConfirmLink { align: center middle; }
    ConfirmLink > Vertical {
        width: 100; max-width: 100%; height: auto; max-height: 90%;
        border: round $accent; background: $surface; padding: 0 1;
    }
    ConfirmLink #link-question { margin-bottom: 1; }
    ConfirmLink #link-target { height: auto; max-height: 10; }
    ConfirmLink #link-text { margin-top: 1; }
    ConfirmLink #link-warnings { color: $error; margin-top: 1; }
    ConfirmLink #link-keys { margin-top: 1; }
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("q", "cancel", "Cancel", show=False),
        Binding("enter", "open", "Open", show=False),
    ]

    def __init__(self, link: Link, **options: Any) -> None:
        """Make the confirmation.

        Args:
            link: The link.
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.link = link
        self.target = link_target(link.url)
        self.warnings = link_warnings(link, self.target)
        self._armed_at: float | None = None

    def on_mount(self) -> None:
        """Start the moment in which Enter is ignored."""
        self._armed_at = time.monotonic() + screens.CONFIRM_DELAY

    def compose(self) -> Any:
        """Lay out the question, the link's target, its text, and any warnings.

        Yields:
            The box.
        """
        with Vertical() as box:
            box.border_title = f"Link {self.link.number}"
            yield Static(self._question(), id="link-question")
            with VerticalScroll(id="link-target"):
                yield Static(self._target())
            if self.link.texts:
                yield Static(self._text(), id="link-text")
            if self.warnings:
                yield Static(
                    Text("\n".join(one_line(w) for w in self.warnings)), id="link-warnings"
                )
            yield Static(self._keys(), id="link-keys")

    def _question(self) -> Text:
        """What the box asks."""
        if self.target is not None:
            return Text("Open this link in your browser?", style="bold")
        schemes = " or ".join(WEB_SCHEMES)
        return Text(
            f"This isn't a web link ({schemes}), so it doesn't open from here.", style="bold"
        )

    def _target(self) -> Text:
        """Where the link goes: the URL that opens, in full."""
        text = Text("It goes to: ")
        text.append(self.target if self.target is not None else one_line(self.link.url))
        return text

    def _text(self) -> Text:
        """The link's text, on one short line."""
        text = Text("Its text:   ")
        text.append(short_text(self.link.texts[0]))
        return text

    def _keys(self) -> Text:
        """The keys the box answers to."""
        if self.target is None:
            return Text("esc close", style="dim")
        return Text("enter open · esc cancel", style="dim")

    def action_open(self) -> None:
        """Say yes: open the link, if it is a web link; unless the box has only just appeared,
        when Enter was typed before its target could be read."""
        if self._armed_at is None or time.monotonic() < self._armed_at:
            self.app.bell()
            return
        self.dismiss(self.target is not None)

    def action_cancel(self) -> None:
        """Say no."""
        self.dismiss(False)
