"""The app's handlers of its panes' news, as its run starts and as it ends (#179).

A pane's message reaches the app through the app's own queue. As a run under a Pilot ends,
Textual takes the main screen's widgets down while the app still takes what it has queued, so
the list's news of a row can come once the reader has gone, as it did in CI under load. Textual
mounts every pane before the app takes its first message, so the start is safe already; the
start-up test makes the ordering the ticket names by hand, from ``compose()`` itself.
"""

import asyncio
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path
from typing import Any

import pytest
from textual import constants
from textual.app import ComposeResult
from textual.message import Message
from textual.pilot import Pilot
from textual.widgets import Input
from textual.worker import Worker, WorkerState

from mail_archive.core.explorer import Group
from mail_archive.core.listing import Folder, Scope
from mail_archive.core.opening import Skipped
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import app as app_module
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.widgets.explorer import ExplorerTree
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.search_box import SearchBox
from mail_archive.tui.widgets.sidebar import AllInboxes, ScopeSwitch, Sidebar
from mail_archive.tui.widgets.status_bar import StatusBar
from tests.tui.helpers import NOW, SIZE, app_on, settle
from tests.tui.test_actions import until


def _sidebar_folder(app: MailArchiveApp) -> Message:
    """The sidebar's news of a folder that isn't open: work's INBOX."""
    folder = app.query_one(Sidebar)._folder_nodes["work", "INBOX"].data
    assert isinstance(folder, Folder)
    return Sidebar.Opened(folder)


def _sidebar_inboxes(app: MailArchiveApp) -> Message:
    """The sidebar's news of All Inboxes."""
    node = app.query_one(Sidebar)._inboxes_node
    assert node is not None and isinstance(node.data, AllInboxes)
    return Sidebar.InboxesOpened(node.data)


def _tree_moved(app: MailArchiveApp) -> Message:
    """Explorer's news of the group its cursor is on."""
    return ExplorerTree.Moved(app.query_one(ExplorerTree).current)


def _tree_opened(app: MailArchiveApp) -> Message:
    """Explorer's news of a group of messages opened: a month."""
    leaf: Group = next(group for _, group in app.query_one(ExplorerTree)._lines if group.leaf)
    return ExplorerTree.Opened(leaf)


@dataclass(frozen=True)
class News:
    """A pane's news for one of the handlers the app keeps to while its panes are mounted.

    Attributes:
        handler: The app's handler that takes it.
        make: Make it, from the app as it stands.
        exploring: Whether the handler reaches a pane only while Explorer shows.
    """

    handler: str
    make: Callable[[MailArchiveApp], Message]
    exploring: bool = False


#: The app's handlers of its panes' news, each with news that reaches a pane.
NEWS = (
    News(
        "on_message_list_highlighted",
        lambda app: MessageList.Highlighted(app.query_one(MessageList).current),
    ),
    News("on_message_list_selection_changed", lambda app: MessageList.SelectionChanged(1)),
    News("on_sidebar_opened", _sidebar_folder),
    News("on_sidebar_inboxes_opened", _sidebar_inboxes),
    News("on_sidebar_view_opened", lambda app: Sidebar.ViewOpened(app._views[0])),
    News("on_sidebar_account_opened", lambda app: Sidebar.AccountOpened("work")),
    News("on_scope_switch_changed", lambda app: ScopeSwitch.Changed(Scope.VAULT)),
    News("on_input_submitted", lambda app: Input.Submitted(app.query_one(SearchBox), "from:a")),
    News("on_explorer_tree_moved", _tree_moved, exploring=True),
    News("on_explorer_tree_opened", _tree_opened, exploring=True),
    News(
        "on_explorer_tree_selection_changed",
        lambda app: ExplorerTree.SelectionChanged(1),
        exploring=True,
    ),
)


async def explore(pilot: Pilot[None]) -> None:
    """Show the open folder in Explorer, its first year's months below the year."""
    await pilot.press("v")
    await settle(pilot)
    await pilot.press("enter")
    await settle(pilot)


def test_each_handler_kept_to_the_panes_is_tested_here() -> None:
    """The handlers the app keeps to while its panes are mounted are those NEWS covers."""
    kept = {name for name, value in vars(MailArchiveApp).items() if hasattr(value, "__wrapped__")}
    assert kept == {news.handler for news in NEWS}


@pytest.mark.parametrize("news", NEWS, ids=lambda news: news.handler)
async def test_news_once_the_panes_have_gone_raises_nothing(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch, news: News
) -> None:
    """A pane's news that comes as the run ends, once Textual has taken the main screen's
    widgets down while the app still takes what it has queued, is dropped: nothing raises,
    where each handler raised ``NoMatches``, as the list's news of a row did in CI (#179)."""
    late: list[Message] = []
    taken = asyncio.Event()

    class EndingScreen(app_module.MainScreen):
        """The main screen, with the news coming once its widgets have all gone."""

        async def _message_loop_exit(self) -> None:
            await super()._message_loop_exit()
            if late and self.app.post_message(late[0]):  # While it is still the app's screen.
                await asyncio.wait_for(taken.wait(), timeout=10)

    def hook(message: Message) -> None:
        if late and message is late[0]:
            taken.set()

    monkeypatch.setattr(app_module, "MainScreen", EndingScreen)
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, message_hook=hook) as pilot:
        await settle(pilot)
        if news.exploring:
            await explore(pilot)
        late.append(news.make(app))
    assert taken.is_set()  # The app took it, with the screen's widgets gone.


async def test_news_before_compose_has_yielded_the_panes_raises_nothing(
    demo_mailbox: DemoMailbox,
) -> None:
    """Each pane's news handled while the app composes, before ``compose()`` has yielded the
    panes it queries, is dropped: nothing raises, and once they are mounted the reader shows
    the row the list's cursor is on, and the status bar the selection, as at any start (#179).

    Textual hands the app no message before its mount, so the news is handled from
    ``compose()`` itself, the only place the ordering the ticket names can come from."""
    first = app_on(demo_mailbox)
    early: list[tuple[str, Message]] = []
    async with first.run_test(size=SIZE) as pilot:
        await settle(pilot)
        row = first.query_one(MessageList).current
        early += [(news.handler, news.make(first)) for news in NEWS if not news.exploring]
        await explore(pilot)
        early += [(news.handler, news.make(first)) for news in NEWS if news.exploring]
        await pilot.press("v")  # Back to the list, where the next run starts.
        await settle(pilot)

    class Composing(MailArchiveApp):
        """The app, taking each news before ``compose()`` has yielded any pane."""

        def compose(self) -> ComposeResult:
            for handler, message in early:
                getattr(self, handler)(message)
            yield from super().compose()

    # As app_on() makes the app, on the first one's config.
    app = Composing(first.backends, first.config, now=lambda: NOW, tz=UTC, live=False, index=False)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)
        assert row is not None and app.query_one(ReaderPane).row == row == messages.current
        assert app.query_one(StatusBar).selected == len(messages.selected) == 0


def _single(messages: MessageList) -> int:
    """The index of the first row in the list's loaded pages that is one message."""
    return next(
        index
        for index in range(messages.rows)
        if (row := messages.row_at(index)) is not None and row.messages == 1
    )


async def test_a_quit_while_a_message_opens_logs_no_traceback(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``q`` while the reader waits for one message's read ends the run quietly: the open
    returns on ``WorkerCancelled``, as a conversation's does, so no worker is left in ERROR and
    Textual logs no traceback, where it logged one on the UI thread (#179)."""
    log = tmp_path / "textual.log"
    monkeypatch.setattr(constants, "LOG_FILE", str(log))  # TEXTUAL_LOG, as #175 diagnosed.
    holding, reading, release = threading.Event(), threading.Event(), threading.Event()
    real = app_module.open_message

    def held(*args: Any, **options: Any) -> Any:
        if not holding.is_set():
            return real(*args, **options)
        reading.set()
        release.wait(timeout=30)
        raise Skipped  # The run has ended: nothing wants it now.

    monkeypatch.setattr(app_module, "open_message", held)
    app = app_on(demo_mailbox)
    opening: list[Worker[Any]] = []
    try:
        async with app.run_test(size=SIZE) as pilot:
            await settle(pilot)
            messages = app.query_one(MessageList)
            holding.set()
            messages.move_to(_single(messages))
            await until(pilot, reading.is_set, "the message's read")
            opening = [worker for worker in app.workers if worker.name == "_open_message"]
            await pilot.press("q")
    finally:
        release.set()
    assert app.return_code == 0
    assert opening and all(worker.state is not WorkerState.ERROR for worker in opening)
    said = log.read_text()
    assert "<Worker ERROR" not in said and "rich.traceback.Traceback" not in said


async def test_a_read_that_fails_is_still_said_in_the_reader(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A message's read that raises what it didn't expect, a bug, is said in the reader, never
    as a traceback (#179 keeps it so)."""

    def broken(*args: Any, **options: Any) -> Any:
        raise RuntimeError("a bug")

    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)
        monkeypatch.setattr(app_module, "open_message", broken)
        messages.move_to(_single(messages))
        await settle(pilot)
        reader = app.query_one(ReaderPane)
        assert reader.row == messages.current
        assert reader.problem is not None
        assert reader.problem.message == "it couldn't be read (RuntimeError)"
