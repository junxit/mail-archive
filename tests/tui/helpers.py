"""What the TUI's tests share: the app on a demo mailbox, with a fixed clock, and ways to wait
for it and read its screen."""

import dataclasses
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from weakref import WeakKeyDictionary

from rich.text import Text
from textual.notifications import Notification, Notifications
from textual.pilot import Pilot
from textual.widget import Widget
from textual.widgets import Static

from mail_archive.backends import Backends
from mail_archive.config import Config, load_config
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.widgets.body import MessageBody
from mail_archive.tui.widgets.explorer import ExplorerTree
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.thread import MessageCard, ThreadView

#: The tests' clock: the day after the demo's newest mail, so dates read "Yesterday" and so on
#: the same way on every run.
NOW = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)

#: The size the tests draw the app at, as the snapshot does (docs/PLAN.md §6.4).
SIZE = (120, 40)

#: The narrow size the snapshots pin too, below the 100 columns that need three panes.
NARROW_SIZE = (80, 24)


def config_of(backends: Backends) -> Config:
    """Read a run's config as the command line does."""
    return load_config(
        backends.config_path,
        default_vault=backends.default_vault,
        required=backends.config_required,
    )


def app_on(
    demo: DemoMailbox,
    *,
    backends: Backends | None = None,
    live: bool = False,
    theme: str | None = None,
    index: bool = False,
    mark_read: bool = False,
    tz: tzinfo | None = UTC,
) -> MailArchiveApp:
    """Make the app on a demo mailbox, as ``mail-archive --demo`` does, with a fixed clock and
    UTC dates.

    Args:
        demo: The demo.
        backends: Other backends to use, such as the demo's without ``demo`` set.
        live: Run live updates (#13), which ``mail-archive --demo`` does. Off by default, so
            that what a test shows doesn't change under it, unless it changes the mail itself.
        theme: A theme to start in, as if the config file named it; None for the file's.
        index: Index the vault files not indexed yet at the start (#94), which ``mail-archive
            --demo`` does. Off by default, as the demo archives without indexing: so that the
            tests of indexing, searching and opening find the bodies as the demo left them.
        mark_read: Set ``\\Seen`` on the server for each message opened (#9, D21), which a run
            of your own does. Off by default: it would change the mail under a test that only
            moves the cursor, and the session's demo, whose servers most tests share, is for
            reading. ``tests/tui/test_writes.py`` turns it on, on a demo of its own.
        tz: The zone dates are shown in: UTC by default, so they read the same on any machine;
            None for the local one, as a run of your own shows them (D18).

    Returns:
        The app, not yet running.
    """
    chosen = backends if backends is not None else demo.backends
    config = config_of(chosen)
    if theme is not None:
        config = dataclasses.replace(config, theme=theme)
    config = dataclasses.replace(config, mark_read_on_open=mark_read)
    return MailArchiveApp(chosen, config, now=lambda: NOW, tz=tz, live=live, index=index)


def add_keys(demo: DemoMailbox, lines: str) -> None:
    """Add a ``[keys]`` table to a demo's config file.

    Args:
        demo: The demo, a copy that the test may change.
        lines: The table's lines, such as ``'next_message = "n"'``.
    """
    path: Path = demo.backends.config_path
    path.write_text(path.read_text() + f"\n[keys]\n{lines}\n")


async def settle(pilot: Pilot[None], *, seconds: float = 10.0, jobs: bool = True) -> None:
    """Wait until the app has read and drawn all it was asked to.

    Args:
        pilot: The app's pilot.
        seconds: How long to wait at most, so that a test that hangs fails.
        jobs: Wait for the jobs too, such as an archive; False waits only for what the screen
            reads and draws while a job works on, which can take longer than ``seconds``.

    Raises:
        AssertionError: If it hasn't within ``seconds``.
    """
    app = pilot.app
    assert isinstance(app, MailArchiveApp)
    done = (lambda: app.settled) if jobs else (lambda: drawn(app))
    steps = int(seconds / 0.01)
    for _ in range(steps):
        await pilot.pause(0.01)
        if done() and laid_out(app):
            await pilot.pause()
            if done() and laid_out(app):
                return
    raise AssertionError("the app never settled")


def drawn(app: MailArchiveApp) -> bool:
    """Whether the app has read and drawn all it was asked to, while its jobs may work on:
    :attr:`MailArchiveApp.settled` with the jobs' workers left out. Its conditions follow that
    property's, and must change with them."""
    if not app.data.idle or app.query_one(MessageList).busy:
        return False
    if app.query_one(ExplorerTree).busy or app.query_one(ReaderPane).placing:
        return False
    return not any(
        worker.is_running
        for worker in app.workers
        if worker.name != "mail-data" and not worker.name.startswith("job:")
    )


async def body_laid_out_late(pilot: Pilot[None], *, overtaken: bool = True) -> MessageCard:
    """Make the body of the card above the reader's current card 20 rows taller once the reader
    has put its place back, as a body whose widgets are laid out a refresh or more after it
    arrives is, and have Textual lay out what is in view alone, for a scroll, before the screen
    reads the body's request to be laid out: as Pilot's pause, or the screen's update timer, can
    come between the two. Then settle.

    Textual's full layout leaves no map of what is in view, so that layout of what is in view
    takes every widget in it as new, the reader too, and finds the body's new height first: it
    sets the reader's height without calling the reader's watcher of it (#411).

    Args:
        pilot: The app's pilot, the main screen showing a conversation.
        overtaken: Have that layout of what is in view come first; False to have the body laid
            out as it is with nothing between.

    Returns:
        The current card, which the reader is to go on holding.
    """
    view = pilot.app.query_one(ReaderPane).query_one(ThreadView)
    card = view.current_card
    assert card is not None and view.cards.index(card) > 0
    above = view.cards[view.cards.index(card) - 1]
    widget = above.query_one(MessageBody).query(Static).first()
    screen = widget.screen
    screen._refresh_layout()  # A full layout, which leaves no map of what is in view.
    widget.update(Text("\n".join(f"Laid out late, line {each}." for each in range(1, 21))))
    if overtaken:
        # The widget's idle: its containers' arrangements cleared, its request sent on.
        widget._check_refresh()
        screen._scroll_required = True  # A scroll anywhere on the screen.
        screen._on_timer_update()  # What is in view laid out before the screen reads it.
    await settle(pilot)
    return card


def laid_out(app: MailArchiveApp) -> bool:
    """Whether the screen has nothing left to lay out or draw, such as widgets that mounted
    since its last refresh, which the reader's thread view (#10) then scrolls to keep its place
    as they take theirs. Textual keeps this in the screen's own flags."""
    screen = app.screen
    return not (
        screen._layout_required
        or screen._scroll_required
        or screen._repaint_required
        or screen._recompose_required
        or screen._dirty_widgets
    )


#: Each notification every app has taken, oldest first, by the app's collection of them, as
#: tests/tui/conftest.py keeps them: Textual drops one from that collection once its timeout is
#: over, which a test's read of it can come after on a loaded machine (#245).
KEPT: WeakKeyDictionary[Notifications, list[Notification]] = WeakKeyDictionary()


def said(app: MailArchiveApp) -> list[str]:
    """What the app's notifications have said, oldest first, those whose time is over too."""
    return [notification.message for notification in KEPT.get(app._notifications, [])]


def screen_text(app: MailArchiveApp) -> list[str]:
    """Read what the screen shows, line by line, without styles."""
    strips = app.screen._compositor.render_strips()
    return ["".join(segment.text for segment in strip) for strip in strips]


def unwrapped(app: MailArchiveApp, widget: Widget) -> str:
    """Read what the screen shows of a widget, without styles, as one line: its rows in view,
    each cut to the widget's content, joined with a space, each run of blanks made one.

    So words the widget wraps read as they were written, wherever the wrap falls, as when a
    temporary path's length moves it (#313). A word too long for a row, such as a long path, is
    cut where the row ends, and reads with a space there.
    """
    screen = app.screen
    region = widget.content_region.intersection(screen.find_widget(widget).clip)
    strips = screen._compositor.render_strips()[region.y : region.bottom]
    rows = [
        "".join(segment.text for segment in strip.crop(region.x, region.right)) for strip in strips
    ]
    return " ".join(" ".join(rows).split())
