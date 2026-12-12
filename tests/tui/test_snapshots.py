"""Snapshots of the TUI (#7 and #30, docs/PLAN.md §6.4): the main screen, the settings and the
add-account screen at 80×24 and 120×40, in the dark and the light theme, and other screens at
120×40, on the demo mailbox with a fixed seed, a fixed clock and UTC dates, so the same screen
draws on every run. A conversation's cards are pinned in both themes too, on a mailbox made
for them (#164, #315).

pytest-textual-snapshot compares each with its SVG under ``__snapshots__/``; after a change to
the screen that is meant, ``uv run pytest tests/tui/test_snapshots.py --snapshot-update`` writes
them again, and the diff of the SVGs goes in the pull request.
"""

import dataclasses
from collections.abc import Callable
from pathlib import Path

import pytest
from textual.pilot import Pilot
from textual.widgets import Input, Select

from mail_archive.core.explorer import Mode
from mail_archive.core.listing import Row
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.screens.add_account import AddAccountScreen
from mail_archive.tui.screens.bulk import BulkScreen, ReviewScreen
from mail_archive.tui.screens.export import ExportScreen
from mail_archive.tui.screens.help import HelpScreen
from mail_archive.tui.screens.settings import SettingsScreen
from mail_archive.tui.widgets.explorer import ExplorerTree
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import Loaded, Problem, ReaderPane
from mail_archive.tui.widgets.sidebar import Sidebar
from tests.conftest import copy_demo
from tests.test_autodetect import ISPDB, FakeLookups, document
from tests.tui.helpers import NARROW_SIZE, SIZE, app_on, body_laid_out_late, settle
from tests.tui.test_actions import until
from tests.tui.test_bulk import count_line, pick
from tests.tui.test_conversations import app_of, made_backends
from tests.tui.test_export import to_folder
from tests.tui.test_long_conversations import scrolled_to
from tests.tui.test_thread_cards import cards_server

#: The sizes and themes the main screen, the settings and the add-account screen are pinned at.
LOOKS = pytest.mark.parametrize(
    ("size", "theme"),
    [(NARROW_SIZE, "dark"), (NARROW_SIZE, "light"), (SIZE, "dark"), (SIZE, "light")],
    ids=["80x24-dark", "80x24-light", "120x40-dark", "120x40-light"],
)

#: The subject of the demo's message whose link text names another domain.
BILLING = "Action needed: confirm your billing details"


@pytest.fixture
def home_above_the_demo(demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch) -> None:
    """Put the home directory just above the demo, so the settings show its paths under ``~``,
    the same on every machine."""
    monkeypatch.setenv("HOME", str(demo_mailbox.root.parent))


@LOOKS
def test_the_main_screen(
    demo_mailbox: DemoMailbox,
    snap_compare: Callable[..., bool],
    size: tuple[int, int],
    theme: str,
) -> None:
    """The main screen as it opens: the first INBOX, its newest message in the reader; at 80
    columns, the list alone."""
    app = app_on(demo_mailbox, theme=theme)
    assert snap_compare(app, terminal_size=size, run_before=settle)


@LOOKS
@pytest.mark.usefixtures("home_above_the_demo")
def test_the_settings_screen(
    demo_mailbox: DemoMailbox,
    snap_compare: Callable[..., bool],
    size: tuple[int, int],
    theme: str,
) -> None:
    """``,`` over the main screen: the look, the files and the accounts."""

    async def open_settings(pilot: Pilot[None]) -> None:
        await settle(pilot)
        await pilot.press("comma")
        await pilot.pause()
        assert isinstance(pilot.app.screen, SettingsScreen)

    app = app_on(demo_mailbox, theme=theme)
    assert snap_compare(app, terminal_size=size, run_before=open_settings)


@LOOKS
@pytest.mark.usefixtures("home_above_the_demo")
def test_the_add_account_screen(
    demo_mailbox: DemoMailbox,
    snap_compare: Callable[..., bool],
    size: tuple[int, int],
    theme: str,
) -> None:
    """The add-account screen, from the settings, with Gmail chosen and an address typed: the
    server filled in, and the defaults the empty fields take in their placeholders."""

    async def open_add_account(pilot: Pilot[None]) -> None:
        await settle(pilot)
        await pilot.press("comma")
        await pilot.pause()
        await pilot.click("#add-account")
        await pilot.pause()
        screen = pilot.app.screen
        assert isinstance(screen, AddAccountScreen)
        screen.query_one("#preset", Select).value = "gmail"
        await pilot.pause()
        await pilot.press(*"robin@example.com")
        for field in screen.query(Input):
            field.cursor_blink = False  # Else the cursor shows or not by the time.
        await pilot.pause()

    app = app_on(demo_mailbox, theme=theme)
    assert snap_compare(app, terminal_size=size, run_before=open_add_account)


@pytest.mark.parametrize(
    ("size", "theme"), [(NARROW_SIZE, "dark"), (SIZE, "light")], ids=["80x24-dark", "120x40-light"]
)
@pytest.mark.usefixtures("home_above_the_demo")
def test_the_add_account_screen_after_a_look_up(
    demo_mailbox: DemoMailbox,
    snap_compare: Callable[..., bool],
    size: tuple[int, int],
    theme: str,
) -> None:
    """The add-account screen on a run that looks servers up (#34): Look up beside the address,
    what it asks under it, and the server it found filled in, with the line that says so."""
    lookups = FakeLookups({ISPDB: document("mail.example.com", "143", "STARTTLS")})
    backends = dataclasses.replace(demo_mailbox.backends, lookups=lookups)

    async def look_up(pilot: Pilot[None]) -> None:
        await settle(pilot)
        await pilot.press("comma")
        await pilot.pause()
        await pilot.click("#add-account")
        await pilot.pause()
        await pilot.press(*"robin@example.com")
        # Enter moves on to Look up, and Enter presses it: no mouse over the button.
        await pilot.press("enter", "enter")
        button = pilot.app.screen.query_one("#look-up")
        await until(pilot, lambda: not pilot.app.jobs, "the look-up")
        # A pressed button shows it for a fifth of a second, which would show or not by the time.
        await until(pilot, lambda: not button.has_class("-active"), "the press to fade")
        for field in pilot.app.screen.query(Input):
            field.cursor_blink = False  # Else the cursor shows or not by the time.
        await pilot.pause()

    app = app_on(demo_mailbox, backends=backends, theme=theme)
    assert snap_compare(app, terminal_size=size, run_before=look_up)


def test_the_main_screen_with_a_selection_and_another_scope(
    demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]
) -> None:
    """The Vault scope, with the cursor moved down and two messages selected."""

    async def select_in_the_vault_scope(pilot: Pilot[None]) -> None:
        await settle(pilot)
        await pilot.press("z", "z")
        await settle(pilot)
        await pilot.press("x", "j", "j", "x", "j")
        await settle(pilot)

    run_before = select_in_the_vault_scope
    assert snap_compare(app_on(demo_mailbox), terminal_size=SIZE, run_before=run_before)


def test_a_search_in_the_list(
    demo_mailbox: DemoMailbox, tmp_path: Path, snap_compare: Callable[..., bool]
) -> None:
    """``/`` and a query: its hits in the list, the query above them, the reader on the first
    (#29). On a copy, since the first search indexes the archived mail."""

    async def search(pilot: Pilot[None]) -> None:
        await settle(pilot)
        await pilot.press("slash", *"is:starred", "enter")
        await settle(pilot)

    demo = copy_demo(demo_mailbox, tmp_path / "demo", servers=True)  # The reader fetches the hit.
    assert snap_compare(app_on(demo), terminal_size=SIZE, run_before=search)


def test_a_links_confirmation(demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]) -> None:
    """``3`` on a message whose link text names another domain: its real target, first (#8)."""

    async def confirm_a_link(pilot: Pilot[None]) -> None:
        await settle(pilot)
        messages = pilot.app.query_one(MessageList)
        while (row := messages.current) is None or row.subject != BILLING:
            await pilot.press("j")
            await settle(pilot)
        await pilot.press("3")
        await settle(pilot)

    assert snap_compare(app_on(demo_mailbox), terminal_size=SIZE, run_before=confirm_a_link)


def test_a_conversation_expanded_and_in_the_thread_view(
    demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]
) -> None:
    """``right`` on a conversation's row (#10): its messages below it in the list, and the
    thread view in the reader, at the message the row stands for."""

    async def expand(pilot: Pilot[None]) -> None:
        await settle(pilot)
        await pilot.press("right")
        await settle(pilot)

    assert snap_compare(app_on(demo_mailbox), terminal_size=SIZE, run_before=expand)


def cards_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, theme: str | None = None
) -> MailArchiveApp:
    """The app on the cards' mailbox (:func:`~tests.tui.test_thread_cards.cards_server`), which
    opens on the conversation whose messages have a link, an attachment and an HTML part alone,
    with the newest message's body held back, so that its card still says it is opening.

    Args:
        tmp_path: Where to make the mailbox.
        monkeypatch: What holds the newest message's body back.
        theme: A theme to start in; None for the config file's, the dark one.

    Returns:
        The app, not yet running.
    """
    show_message = ReaderPane.show_message

    def hold_the_newest(
        reader: ReaderPane, row: Row, member: Row, result: Loaded | Problem | None
    ) -> None:
        if member.date != max(each.date or 0 for each in reader.members):
            show_message(reader, row, member, result)

    monkeypatch.setattr(ReaderPane, "show_message", hold_the_newest)
    backends = made_backends(tmp_path / "cards", cards_server())
    return app_of(backends, theme=theme)


def test_a_conversations_cards_with_a_note_links_attachments_and_one_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, snap_compare: Callable[..., bool]
) -> None:
    """The thread view on a conversation whose messages have a link, an attachment and an HTML
    part alone (#164): each card's links or attachments under its body, the note the HTML part
    has above its body, and the newest message's card still opening, its body held back."""
    app = cards_app(tmp_path, monkeypatch)
    assert snap_compare(app, terminal_size=SIZE, run_before=settle)


def test_a_conversations_cards_in_the_light_theme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, snap_compare: Callable[..., bool]
) -> None:
    """The same cards in the light theme (#315): the notes in the muted color of their line's
    component class, found against the light background, and the marks, the folds and the
    lists in the light theme's colors."""
    app = cards_app(tmp_path, monkeypatch, theme="light")
    assert snap_compare(app, terminal_size=SIZE, run_before=settle)


@pytest.mark.parametrize(
    "shown",
    [
        "the main screen as it opens, under the settings and the keys screens",
        "a conversation expanded",
        "a conversation's cards in the light theme",
    ],
)
async def test_each_snapshots_reader_holds_its_card_when_a_body_is_laid_out_late(
    demo_mailbox: DemoMailbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shown: str
) -> None:
    """These snapshots' failures, made on demand (#411): each draws the reader's thread view,
    the current card held at the top of the view, as far as it goes; the settings and the keys
    screens draw it at the main screen's right, beside them. A body above the card laid out late,
    by Textual's layout of what is in view alone after a scroll, which sets the reader's height
    without its watcher, leaves the card held all the same; it left the view short of it for
    good, by the rows the body added, a screen no snapshot pins."""
    if shown.startswith("a conversation's cards"):
        app = cards_app(tmp_path, monkeypatch, theme="light")
    else:
        app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        if shown == "a conversation expanded":
            await pilot.press("right")
            await settle(pilot)
        card = await body_laid_out_late(pilot)
        assert scrolled_to(app, card)


def test_the_keys_screen(demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]) -> None:
    """``?`` over the main screen."""

    async def open_keys(pilot: Pilot[None]) -> None:
        await settle(pilot)
        await pilot.press("question_mark")
        # Settle, not pause: Pilot's pause gives up once the process's own CPU time stops
        # advancing, which on a loaded machine it does while the screen still has work
        # queued. Settling waits for the screen's own layout and the app's reads.
        await settle(pilot)
        assert isinstance(pilot.app.screen, HelpScreen)

    assert snap_compare(app_on(demo_mailbox), terminal_size=SIZE, run_before=open_keys)


def test_all_inboxes(demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]) -> None:
    """``g a`` (#12): every account's INBOX in one list, newest first, each row marked under its
    state in its account's color; the counts added up above it; All Inboxes under the
    sidebar's cursor, below the saved views."""

    async def open_all_inboxes(pilot: Pilot[None]) -> None:
        await settle(pilot)
        await pilot.press("g", "a")
        await settle(pilot)

    assert snap_compare(app_on(demo_mailbox), terminal_size=SIZE, run_before=open_all_inboxes)


def test_explorer(demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]) -> None:
    """``v`` then ``enter`` (#11): the first INBOX as a tree by date, its newest year opened
    into its months, each group with its emails, how many are in the vault and how many are
    unread; the bar above names the grouping, the breadcrumbs and the keys; no reader."""

    async def explore(pilot: Pilot[None]) -> None:
        await settle(pilot)
        await pilot.press("v")
        await settle(pilot)  # The years read, for enter to open the newest (#245).
        await pilot.press("enter")
        await settle(pilot)

    assert snap_compare(app_on(demo_mailbox), terminal_size=SIZE, run_before=explore)


def test_explorer_by_conversation(
    demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]
) -> None:
    """``v``, then ``b`` twice (#161): the first INBOX's conversations, newest first, as soon as
    the tree shows them, without waiting for the app to be idle: each with its emails, how many
    are in the vault and how many are unread, every count from the read that found it, so that
    none shows "…"."""

    async def explore(pilot: Pilot[None]) -> None:
        await settle(pilot)
        await pilot.press("v")
        await settle(pilot)
        await pilot.press("b", "b")
        tree = pilot.app.query_one(ExplorerTree)
        await until(
            pilot,
            lambda: tree.mode is Mode.CONVERSATION and tree.lines > 0,
            "the conversations",
        )

    assert snap_compare(app_on(demo_mailbox), terminal_size=SIZE, run_before=explore)


def test_explorer_on_a_view(demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]) -> None:
    """The sidebar's cursor moved from the first INBOX, in Explorer, to the Starred view, then
    ``v`` and ``b`` twice (#163): the view's conversations, newest first, each with its counts
    and, as a view spans the accounts, its account's name in the account's color; the title and
    the breadcrumbs name the view."""

    async def explore(pilot: Pilot[None]) -> None:
        await settle(pilot)
        await pilot.press("v")
        await settle(pilot)
        await pilot.press("h")
        sidebar = pilot.app.query_one(Sidebar)
        views = {node.data.name: node for node in sidebar._view_nodes.values() if node.data}
        sidebar.move_cursor(views["Starred"])
        await settle(pilot)
        for keys in (["v"], ["b"], ["b"]):  # Each once its level is read (#245).
            await pilot.press(*keys)
            await settle(pilot)

    assert snap_compare(app_on(demo_mailbox), terminal_size=SIZE, run_before=explore)


def test_saving_a_search_as_a_view(
    demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]
) -> None:
    """``N`` over a search (#12): the form that saves it as a view, with its query, and a name
    typed."""

    async def save_the_search(pilot: Pilot[None]) -> None:
        await settle(pilot)
        await pilot.press("slash", *"from:me", "enter")
        await settle(pilot)
        await pilot.press("N")
        await pilot.pause()
        await pilot.press(*"Mine")
        for field in pilot.app.screen.query(Input):
            field.cursor_blink = False  # Else the cursor shows or not by the time.
        await pilot.pause()

    assert snap_compare(app_on(demo_mailbox), terminal_size=SIZE, run_before=save_the_search)


@pytest.mark.usefixtures("home_above_the_demo")
def test_the_export_dialog(demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]) -> None:
    """``X`` on a folder in the sidebar (#17): the format to choose, and the path it suggests,
    under ``~``, the same on every machine."""

    async def export_a_folder(pilot: Pilot[None]) -> None:
        await settle(pilot)
        app = pilot.app
        assert isinstance(app, MailArchiveApp)
        await to_folder(pilot, app, "work", "INBOX")
        await pilot.press("X")
        await until(pilot, lambda: isinstance(app.screen, ExportScreen), "the export dialog")
        app.screen.query_one(Input).cursor_blink = False  # Else it shows or not by the time.
        await settle(pilot)

    assert snap_compare(app_on(demo_mailbox), terminal_size=SIZE, run_before=export_a_folder)


#: The sizes bulk operations' two steps are pinned at (#15).
BULK_SIZES = pytest.mark.parametrize("size", [NARROW_SIZE, SIZE], ids=["80x24", "120x40"])


async def open_bulk_operations(pilot: Pilot[None]) -> MailArchiveApp:
    """Press ``B`` on the folder the app opens on, a Gmail view, and wait for its count."""
    await settle(pilot)
    app = pilot.app
    assert isinstance(app, MailArchiveApp)
    await pilot.press("B")
    await until(pilot, lambda: isinstance(app.screen, BulkScreen), "the bulk dialog")
    await until(pilot, lambda: "selected" in count_line(app), "the count")
    for box in app.screen.query(Input):
        box.cursor_blink = False
    return app


@BULK_SIZES
def test_bulk_operations_first_step(
    demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool], size: tuple[int, int]
) -> None:
    """``B`` (#15): the folder's years with their counts, the newest picked, the presets, a
    custom range, the actions, and the count of what is picked."""

    async def open_it(pilot: Pilot[None]) -> None:
        await open_bulk_operations(pilot)
        await settle(pilot)

    assert snap_compare(app_on(demo_mailbox), terminal_size=size, run_before=open_it)


@BULK_SIZES
def test_bulk_operations_review(
    demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool], size: tuple[int, int]
) -> None:
    """Archive & delete's review of the newest year (#15): the dry run's counts, how many
    become only copy, where server copies go, the checks, and DELETE to type."""

    async def review_it(pilot: Pilot[None]) -> None:
        app = await open_bulk_operations(pilot)
        await pick(pilot, app, "actions", 2)
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, ReviewScreen), "the review")
        app.screen.query_one(Input).cursor_blink = False
        await settle(pilot, jobs=False)

    assert snap_compare(app_on(demo_mailbox), terminal_size=size, run_before=review_it)
