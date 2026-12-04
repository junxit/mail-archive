"""The app's handlers of its panes' news, as its run starts and as it ends (#179).

A pane's message reaches the app through the app's own queue. As a run under a Pilot ends,
Textual takes the main screen's widgets down while the app still takes what it has queued, so
the list's news of a row can come once the reader has gone, as it did in CI under load. Textual
mounts every pane before the app takes its first message, so the start is safe already; the
start-up test makes the ordering the ticket names by hand, from ``compose()`` itself.

As a run ends, Textual cancels its workers, so a handler waiting for a thread worker returns
quietly then: the reader's open of a message (#179), and the vault bin's read, an attachment's
save and a view's save or delete (#237). The worker's thread isn't stopped, and goes on to its
end.
"""

import asyncio
import threading
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path
from typing import Any

import pytest
from textual import constants
from textual.app import ComposeResult
from textual.message import Message
from textual.pilot import Pilot
from textual.widgets import Button, Input
from textual.worker import Worker, WorkerState

from mail_archive.core import mime
from mail_archive.core.explorer import Group
from mail_archive.core.listing import Folder, Scope
from mail_archive.core.opening import Skipped
from mail_archive.core.vault import open_vault
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import app as app_module
from mail_archive.tui import removing
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.screens import attachments as attachment_screen
from mail_archive.tui.screens import view as view_screen
from mail_archive.tui.screens.attachments import SaveAttachment
from mail_archive.tui.screens.view import ViewScreen
from mail_archive.tui.widgets.explorer import ExplorerTree
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.search_box import SearchBox
from mail_archive.tui.widgets.sidebar import AllInboxes, ScopeSwitch, Sidebar
from mail_archive.tui.widgets.status_bar import StatusBar
from tests.tui.helpers import NOW, SIZE, app_on, settle
from tests.tui.test_actions import until
from tests.tui.test_reader import ONE_ATTACHMENT, show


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


class Held:
    """A worker's function, held on its thread until the test lets it go, then called. As a run
    ends, Textual cancels the worker but not its thread, which goes on (#237).

    Attributes:
        reached: Set once the function has been called.
    """

    def __init__(self, real: Callable[..., Any]) -> None:
        """Hold a function.

        Args:
            real: The function, called once the test lets go.
        """
        self.real = real
        self.reached = threading.Event()
        self._released = threading.Event()
        self._ended = threading.Event()

    def __call__(self, *args: Any, **options: Any) -> Any:
        """Wait for the test to let go, then do what the function does.

        Raises:
            TimeoutError: If the test doesn't let go within 30 seconds.
        """
        self.reached.set()
        try:
            if not self._released.wait(timeout=30):
                raise TimeoutError("the test never let the held function go")
            return self.real(*args, **options)
        finally:
            self._ended.set()

    def let_go(self) -> None:
        """Let the function go and, if it was called, wait for it to end."""
        self._released.set()
        if self.reached.is_set():
            assert self._ended.wait(timeout=30), "the held function never ended"


def ended_quietly(app: MailArchiveApp, workers: list[Worker[Any]], log: Path) -> None:
    """Check that a run ended quietly: with return code 0, none of the workers in ERROR, and no
    traceback in Textual's log, as the quit test of a message's open checks (#179)."""
    assert app.return_code == 0
    assert workers and all(worker.state is not WorkerState.ERROR for worker in workers)
    said = log.read_text()
    assert "<Worker ERROR" not in said and "rich.traceback.Traceback" not in said


async def test_a_quit_while_the_vault_bin_is_read_logs_no_traceback(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``q`` while ``g b`` waits for the vault bin's read ends the run quietly: the read returns
    on ``WorkerCancelled``, as a message's open does, so the worker that opens the bin isn't left
    in ERROR and Textual logs no traceback (#237)."""
    log = tmp_path / "textual.log"
    monkeypatch.setattr(constants, "LOG_FILE", str(log))  # TEXTUAL_LOG, as #175 diagnosed.
    held = Held(removing.read_bin)
    monkeypatch.setattr(removing, "read_bin", held)
    app = app_on(demo_mailbox)
    reading: list[Worker[Any]] = []
    try:
        async with app.run_test(size=SIZE) as pilot:
            await settle(pilot)
            await pilot.press("g", "b")
            await until(pilot, held.reached.is_set, "the vault bin's read")
            reading = [w for w in app.workers if w.group in ("bin-read", "bin-reading")]
            await pilot.press("q")
    finally:
        held.let_go()
    ended_quietly(app, reading, log)


async def test_a_run_that_ends_while_an_attachment_saves_ends_quietly(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A run that ends while the attachment dialog waits for its save ends quietly: the dialog
    returns on ``WorkerCancelled``, which it raised out of its handler, so that the app ended
    with return code 1 and a traceback (#237). The save's thread goes on, so the file is saved
    in full all the same, and nothing says so.

    In the dialog ``q`` types into the path, so the run ends with ``exit()``, as SIGTERM, SIGHUP
    and the command palette's Quit end it."""
    log = tmp_path / "textual.log"
    monkeypatch.setattr(constants, "LOG_FILE", str(log))  # TEXTUAL_LOG, as #175 diagnosed.
    held = Held(attachment_screen.save_attachment)
    monkeypatch.setattr(attachment_screen, "save_attachment", held)
    attachment = mime.render(ONE_ATTACHMENT).attachments[0]
    downloads = Path.home() / "Downloads"
    downloads.mkdir()
    app = app_on(demo_mailbox)
    saving: list[Worker[Any]] = []
    try:
        async with app.run_test(size=SIZE) as pilot:
            await settle(pilot)
            await show(pilot, app, ONE_ATTACHMENT)
            await pilot.press("o")
            await settle(pilot)
            dialog = app.screen
            assert isinstance(dialog, SaveAttachment)
            # Enter, as its binding submits: Pilot's press would then wait for the dialog to
            # take all it has queued, which it can't while it waits for the save.
            await dialog.query_one("#save-path", Input).action_submit()
            await until(pilot, held.reached.is_set, "the attachment's save")
            saving = [worker for worker in app.workers if worker.group == "save-attachment"]
            app.exit()
    finally:
        held.let_go()
    ended_quietly(app, saving, log)
    assert dialog.saved is None
    saved = downloads / attachment.file_name
    assert saved.read_bytes() == mime.attachment_data(ONE_ATTACHMENT, attachment)


@pytest.mark.parametrize("deleting", [False, True], ids=["save", "delete"])
async def test_a_run_that_ends_while_a_view_is_written_ends_quietly(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, deleting: bool
) -> None:
    """A run that ends while the view form waits for its write, a view's save from the query's
    Enter or its delete from the button, ends quietly: the form returns on ``WorkerCancelled``,
    which it raised out of its handler, so that the app ended with return code 1, and still
    gives its buttons back (#237). The write's thread goes on, so the view is saved or deleted
    all the same, and nothing says so. The run ends with ``exit()``, as in the attachment's
    test."""
    log = tmp_path / "textual.log"
    monkeypatch.setattr(constants, "LOG_FILE", str(log))  # TEXTUAL_LOG, as #175 diagnosed.
    write = "remove_view" if deleting else "save_view"
    held = Held(getattr(view_screen, write))
    monkeypatch.setattr(view_screen, write, held)
    app = app_on(demo_mailbox)
    writing: list[Worker[Any]] = []
    try:
        async with app.run_test(size=SIZE) as pilot:
            await settle(pilot)
            if deleting:
                await pilot.press("h")
                sidebar = app.query_one(Sidebar)
                starred = next(view.id for view in app._views if view.name == "Starred")
                sidebar.move_cursor(sidebar._view_nodes[starred])
                await settle(pilot)
            await pilot.press("E" if deleting else "N")
            await settle(pilot)
            form = app.screen
            assert isinstance(form, ViewScreen)
            # Delete pressed, and Enter in the query, as a click and its binding do: Pilot's
            # click and press would then wait for the form to take all it has queued, which it
            # can't while it waits for the write.
            if deleting:
                delete = form.query_one("#view-delete", Button)
                delete.press()
                await settle(pilot)  # It asks again,
                delete.press()  # and this one deletes.
            else:
                form.query_one("#view-name", Input).value = "mine"
                query = form.query_one("#view-query", Input)
                query.value = "from:me"
                await query.action_submit()
            await until(pilot, held.reached.is_set, "the view's write")
            buttons = list(form.query(Button))
            assert buttons and all(button.disabled for button in buttons)
            writing = [worker for worker in app.workers if worker.group == "view"]
            app.exit()
    finally:
        held.let_go()
    ended_quietly(app, writing, log)
    assert not form._writing and not any(button.disabled for button in buttons)
    # The form never handed the app a result, which would list the view and say so.
    assert [view.name for view in app._views] == ["Needs reply", "Starred", "Attachments"]
    with closing(open_vault(demo_mailbox.vault_root).open_db()) as vault_db:
        names = [name for (name,) in vault_db.execute("SELECT name FROM views ORDER BY id")]
    if deleting:
        assert names == ["Needs reply", "Attachments"]
    else:
        assert names == ["Needs reply", "Starred", "Attachments", "mine"]
