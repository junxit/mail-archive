"""Long conversations in the thread view (#114), driven with Pilot: one of 300 messages opens
at a cost that grows with its length, not its square, since the view shows cards only for the
messages near what is in view; ``j`` and ``k`` reach every message of it, scrolling shows the
others, and the text in view stays where it is.

The mailbox is made for them: one account on the fake server, whose INBOX holds a note on its
own, newest, so that the app opens on it, and two conversations, of 100 and 300 messages, each
reply quoting the one before it and ending with a signature.
"""

import asyncio
import dataclasses
import gc
import statistics
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from textual.pilot import Pilot
from textual.widget import AwaitMount
from textual.widgets import Static

from mail_archive.backends import Backends
from mail_archive.core.listing import Row
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.widgets.body import FoldView
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.thread import BATCH, SHOWN_CARDS, MessageCard, ThreadView
from tests.messages import crlf
from tests.tui.helpers import SIZE, screen_text, settle
from tests.tui.test_conversations import ME, app_of, made_backends, single

#: How many messages the long conversation holds, and the shorter one.
LONG, SHORT = 300, 100

#: When the conversations' first messages arrived.
START = datetime(2026, 6, 1, 9, 0, tzinfo=UTC)

#: The longest a UI-thread callback may take (#29's bound).
SLOWEST = 0.050

#: The most the long conversation's opening may take of the UI thread's time, as a multiple of
#: the short one's: under the 9 times that a cost growing with the square of the length gives.
RATIO = 4.0


def reply(topic: str, number: int) -> bytes:
    """A conversation's message of a number: the first asks, and each after replies to the one
    before, quoting it; every one ends with a signature."""
    me = number % 2 == 1
    name, address = ("Tobias Klein", ME) if me else ("Dana Ortiz", "dana@example.com")
    lines = [
        f"Date: {(START + timedelta(hours=number)).strftime('%a, %d %b %Y %H:%M:%S +0000')}",
        f"From: {name} <{address}>",
        f"To: {'dana@example.com' if me else ME}",
        f"Subject: {'Re: ' if number else ''}The {topic} plans",
        f"Message-ID: <{topic}-{number}@example.com>",
    ]
    if number:
        lines.append(f"References: <{topic}-0@example.com> <{topic}-{number - 1}@example.com>")
        lines.append(f"In-Reply-To: <{topic}-{number - 1}@example.com>")
    lines += [
        "MIME-Version: 1.0",
        "Content-Type: text/plain; charset=utf-8",
        "",
        f"Message {number} of the {topic} plans.",
        "We should settle it before the end of the month.",
        "",
    ]
    if number:
        lines += ["Someone wrote:", f"> Message {number - 1} of the {topic} plans.", ""]
    lines += ["-- ", name, ""]
    return crlf("\n".join(lines))


def long_server() -> FakeImapServer:
    """The fake server with the made mailbox: the two conversations, and a note, newest."""
    server = FakeImapServer()
    for topic, length, minutes in (("harbor", LONG, 0), ("orchard", SHORT, 30)):
        for number in range(length):
            when = START + timedelta(hours=number, minutes=minutes)
            server.add_message("INBOX", reply(topic, number), internal_date=when)
    server.add_message("INBOX", single(0), internal_date=START + timedelta(days=30))
    return server


@pytest.fixture
def long_mailbox(tmp_path: Path) -> Iterator[Backends]:
    """The made mailbox's backends.

    Yields:
        The backends.
    """
    yield made_backends(tmp_path / "long", long_server())


@dataclass
class Timings:
    """What the UI thread spent in the app's callbacks while they were timed.

    Attributes:
        total: The time all of them took, in seconds of the thread's own CPU time.
        slowest: The callbacks over 10 ms: how long each took, and what it was.
    """

    total: float = 0.0
    slowest: list[tuple[float, str]] = field(default_factory=list)

    def worst(self) -> str:
        """Say which callbacks took longest."""
        worst = sorted(self.slowest, reverse=True)[:3]
        return "; ".join(f"{spent * 1000:.1f} ms in {what}" for spent, what in worst)


@contextmanager
def ui_thread_timed(monkeypatch: pytest.MonkeyPatch) -> Iterator[Timings]:
    """Time each callback the UI thread's event loop runs for the app, a handler or the drawing
    that follows, in the thread's own CPU time, as #29's test of the UI thread does
    (``tests/tui/test_actions.py``): with garbage collection held off, since a collection's
    pause isn't any handler's. The test's own task is left out: it is Pilot's, whose waits walk
    every widget on the screen.

    Yields:
        The timings so far.
    """
    timings = Timings()
    original = asyncio.events.Handle._run
    test = asyncio.current_task()

    def timed(handle: asyncio.Handle) -> None:
        task = getattr(getattr(handle, "_callback", None), "__self__", None)
        if threading.current_thread() is not threading.main_thread() or task is test:
            return original(handle)
        started = time.thread_time()
        try:
            return original(handle)
        finally:
            spent = time.thread_time() - started
            timings.total += spent
            if spent > 0.01:
                timings.slowest.append((spent, repr(handle)[:160]))

    monkeypatch.setattr(asyncio.events.Handle, "_run", timed)
    enabled = gc.isenabled()
    gc.collect()
    gc.disable()
    try:
        yield timings
    finally:
        monkeypatch.undo()
        if enabled:
            gc.enable()
        gc.collect()


def conversation_at(app: MailArchiveApp, length: int) -> int:
    """The list's row of the conversation of a length."""
    messages = app.query_one(MessageList)
    for index in range(messages.rows):
        row = messages.row_at(index)
        if row is not None and row.messages == length:
            return index
    raise AssertionError(f"no conversation of {length} messages")


def thread_view(app: MailArchiveApp) -> ThreadView:
    """The reader's thread view."""
    return app.query_one(ReaderPane).query_one(ThreadView)


def below_top(app: MailArchiveApp, widget: MessageCard | ThreadView) -> int:
    """How far a card's top, or the thread view's, is below the top of the reader's view:
    measured in the reader's layout, which scrolling doesn't move, so right after a scroll too.
    """
    view = thread_view(app)
    y = view.virtual_region.y + (widget.virtual_region.y if widget is not view else 0)
    return y - round(app.query_one(ReaderPane).scroll_y)


def lines(app: MailArchiveApp) -> tuple[str, str]:
    """What the thread view's lines above and below its cards say, or empty where hidden."""
    view = thread_view(app)
    said = []
    for name in (".thread-above", ".thread-below"):
        line = view.query_one(name, Static)
        said.append(str(line.content) if line.display else "")
    return said[0], said[1]


async def opened(pilot: Pilot[None], index: int) -> None:
    """Move the list's cursor to a row, and wait until all of it has arrived and is drawn: for
    a conversation, every message's body."""
    pilot.app.query_one(MessageList).move_to(index)
    await settle(pilot, seconds=60)


def scrolled_to(app: MailArchiveApp, card: MessageCard) -> bool:
    """Whether the reader is scrolled to a card, laid out: its top at the view's, or, as far as
    the view goes toward it, in view."""
    reader = app.query_one(ReaderPane)
    if not card.virtual_region.height:
        return False
    offset = below_top(app, card)
    if offset == 0:
        return True
    return reader.scroll_y == reader.max_scroll_y and 0 < offset < reader.content_region.height


async def stepped(app: MailArchiveApp, key: str, place: int) -> MessageCard:
    """Press j or k as a person holding it does: the next press comes once the message at a
    place is current, and scrolled to, whatever else the reader has yet to do. Keys go as the
    app's :meth:`~textual.app.App.simulate_key` sends them, since Pilot's press then waits for
    every widget on the screen, about 50 ms a key with a long conversation's cards.

    Returns:
        The current card, as :func:`current_card` checks it.
    """
    app.simulate_key(key)
    view = thread_view(app)
    for _ in range(5_000):
        await asyncio.sleep(0.001)
        card = view.current_card
        if view.current == place and card is not None and scrolled_to(app, card):
            return current_card(app, place)
    raise AssertionError(f"the message at {place} was never scrolled to")


def current_card(app: MailArchiveApp, place: int) -> MessageCard:
    """The current card, which is to be the conversation's message at a place: the only card
    marked, and filled with its body, its quote and signature folded."""
    view = thread_view(app)
    card = view.current_card
    assert view.current == place and card is not None, place
    assert card.row is view.rows[place] is app.query_one(ReaderPane).current
    assert [each for each in view.cards if each.current] == [card]
    assert card.filled and len(card.query(FoldView)) == (1 if place == 0 else 2), place
    return card


async def test_a_300_message_conversation_opens_in_linear_time_with_no_callback_over_50_ms(
    long_mailbox: Backends, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opening the conversation of 300 messages, and letting every body arrive, takes no
    callback of the UI thread's over 50 ms, with garbage collection held off as #29's test
    holds it; nor does going to the one of 100, or back to either.

    And opening it takes at most 4 times the UI thread's time that the one of 100 takes, not
    the 9 times of a cost that grows with the square of the length: each opened again, as the
    cursor comes back to its row, its bodies in the On Demand cache; the median of three."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        long, short = conversation_at(app, LONG), conversation_at(app, SHORT)
        reader = app.query_one(ReaderPane)
        spent: dict[int, list[float]] = {long: [], short: []}
        with ui_thread_timed(monkeypatch) as timings:
            await opened(pilot, long)
            row = reader.row
            assert row is not None and len(reader.members) == LONG
            assert not any(reader.wants(row, each) for each in reader.members)  # All arrived.
            for index in (0, short, 0):  # The one of 100 fetched, and indexed, once too.
                await opened(pilot, index)
            for _ in range(3):
                for index in (short, long):
                    before = timings.total
                    await opened(pilot, index)
                    spent[index].append(timings.total - before)
                    await opened(pilot, 0)
        assert not timings.slowest or max(timings.slowest)[0] < SLOWEST, timings.worst()
    times = {index: statistics.median(runs) for index, runs in spent.items()}
    said = f"{times[long] * 1000:.0f} ms for {LONG}, {times[short] * 1000:.0f} ms for {SHORT}"
    assert times[long] <= RATIO * times[short], said


async def test_j_and_k_reach_every_message_of_a_300_message_conversation(
    long_mailbox: Backends,
) -> None:
    """The list counts as many messages as the thread view has, and its lines say how many
    have no card shown. In the reader, k steps from the newest message, the one the row stands
    for, to the first, and j back, each current in turn, marked, scrolled to, and filled with
    its body, as fast as a key held down: the cards shown stay bounded, and once the keys stop,
    those far out of view are hidden. Past the last, j goes on to the next row."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        long = conversation_at(app, LONG)
        await opened(pilot, long)
        messages = app.query_one(MessageList)
        reader = app.query_one(ReaderPane)
        view = thread_view(app)
        row = messages.current
        assert row is not None and row.messages == len(view.rows) == len(reader.members) == LONG
        assert 0 < len(view.cards) < LONG and view.first + len(view.cards) == LONG
        assert lines(app) == (f"{view.first} more messages above", "")
        assert scrolled_to(app, current_card(app, LONG - 1))
        await pilot.press("l")
        assert app.focused is reader
        for key, places in (("k", reversed(range(LONG - 1))), ("j", range(1, LONG))):
            for place in places:
                await stepped(app, key, place)
                assert len(view.cards) <= SHOWN_CARDS + BATCH, place
            await settle(pilot)
            assert len(view.cards) <= SHOWN_CARDS
            if key == "k":
                below = LONG - len(view.cards)
                assert view.first == 0 and lines(app) == ("", f"{below} more messages below")
        await pilot.press("j")
        await settle(pilot, seconds=60)
        assert messages.cursor == long + 1 and reader.row is messages.current


async def test_a_refresh_keeps_the_cards_shown_and_their_folds(long_mailbox: Backends) -> None:
    """Read again, as after a sync, the long conversation keeps the cards it shows, where they
    are in view, and the folds opened: its messages are the same, so only their lines change.
    The reader is given the row and the messages as a refresh gives them, read anew."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        reader = app.query_one(ReaderPane)
        view = thread_view(app)
        await pilot.press("l", "k", "enter")
        await settle(pilot)
        card = current_card(app, LONG - 2)
        assert all(fold.opened for fold in card.query(FoldView))
        shown, first, scrolled = list(view.cards), view.first, reader.scroll_y
        assert reader.row is not None
        row = dataclasses.replace(reader.row)
        members = [dataclasses.replace(each) for each in reader.members]  # Oldest first.
        reader.show_conversation(row)
        await reader.show_thread(row, members)
        await settle(pilot)
        assert view.cards == shown and view.first == first and reader.scroll_y == scrolled
        assert current_card(app, LONG - 2) is card
        assert all(fold.opened for fold in card.query(FoldView))


def opened_folds(card: MessageCard) -> list[bool]:
    """Whether each of a card's folds is open."""
    return [fold.opened for fold in card.query(FoldView)]


async def test_folds_left_open_stay_open_through_the_card_hidden_and_shown_again(
    long_mailbox: Backends,
) -> None:
    """A card whose folds were opened, then hidden far out of view as k steps 60 messages
    away, has them open again once j steps back and shows it (#133); the cards around it have
    theirs closed. Opened afresh, after the list's cursor has been elsewhere, the conversation
    has them all closed, as before."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        long = conversation_at(app, LONG)
        await opened(pilot, long)
        view = thread_view(app)
        await pilot.press("l", "k", "enter")
        await settle(pilot)
        place = LONG - 2
        row = current_card(app, place).row
        assert opened_folds(current_card(app, place)) == [True, True]
        for step in reversed(range(place - 60, place)):
            await stepped(app, "k", step)
        await settle(pilot)
        assert view.card(row) is None, (view.first, len(view.cards))  # Hidden far out of view.
        for step in range(place - 59, place + 1):
            await stepped(app, "j", step)
        await settle(pilot)
        card = current_card(app, place)
        assert opened_folds(card) == [True, True]
        assert not any(any(opened_folds(each)) for each in view.cards if each is not card)
        await opened(pilot, 0)  # The note, on its own.
        await opened(pilot, long)
        card = view.card(row)
        assert card is not None and card.filled and opened_folds(card) == [False, False]


async def test_a_read_with_other_messages_keeps_the_folds_left_open(
    long_mailbox: Backends,
) -> None:
    """Read again with other messages, as after the oldest was deleted elsewhere, the long
    conversation lays its cards out again for them, and the folds opened in a message's card
    stay open (#133)."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        reader = app.query_one(ReaderPane)
        view = thread_view(app)
        await pilot.press("l", "k", "enter")
        await settle(pilot)
        row = current_card(app, LONG - 2).row
        assert reader.row is not None
        again = dataclasses.replace(reader.row, members=reader.row.members[1:])
        members = [dataclasses.replace(each) for each in reader.members[1:]]  # Oldest first.
        reader.show_conversation(again)
        await reader.show_thread(again, members)
        await settle(pilot)
        card = current_card(app, LONG - 3)
        assert card.row == row and opened_folds(card) == [True, True]
        assert not any(any(opened_folds(each)) for each in view.cards if each is not card)


async def test_a_read_of_the_mail_while_the_cards_mount_leaves_the_view_at_the_current_card(
    long_mailbox: Backends, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read of the mail that lands while a conversation's cards are mounting supersedes the
    open that is mounting them, and then shows the same messages again, which keeps the place
    it finds. The view is left at the current message all the same, with the cards around it,
    not at the conversation's far end (#165).

    The read is fired by hand, from inside the show that mounts the cards, rather than left to
    the poll: `test_actions.py`'s `test_writes_by_another_connection_refresh_the_rows_in_view`
    covers a poll's own link to a read of the mail, so going through it would only add timing.
    """
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        shows = ThreadView.show
        fired: list[bool] = []

        def show(view: ThreadView, rows: Sequence[Row], current: int, **options: Any) -> AwaitMount:
            mounted = shows(view, rows, current, **options)
            if len(rows) == SHORT and not fired:  # Once, as the cards are first laid out.
                fired.append(True)
                app.refresh_mail()
            return mounted

        monkeypatch.setattr(ThreadView, "show", show)
        await opened(pilot, conversation_at(app, SHORT))
        assert fired, "the read of the mail never landed while the cards mounted"
        reader, view = app.query_one(ReaderPane), thread_view(app)
        assert len(view.rows) == SHORT and reader.current is view.rows[SHORT - 1]
        where = (view.first, len(view.cards), reader.scroll_y)
        assert view.current_card is not None, where  # Not dropped as the view drifted away.
        assert scrolled_to(app, current_card(app, SHORT - 1)), where


async def test_scrolling_shows_the_cards_near_the_view_and_keeps_the_text_in_view(
    long_mailbox: Backends,
) -> None:
    """Scrolled up a screen at a time, the view shows the cards above as it nears them, the text
    in view staying where it is, and hides those far below, showing at most SHOWN_CARDS; and
    scrolled home, it shows the conversation's first message."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        reader = app.query_one(ReaderPane)
        view = thread_view(app)
        screen = reader.scrollable_content_region.height
        first = view.first
        for _ in range(20):
            reader.scroll_to(y=reader.scroll_y - screen, animate=False, immediate=True)
            card = next(card for card in view.cards if below_top(app, card) >= 0)
            offset = below_top(app, card)
            await settle(pilot)
            assert below_top(app, card) == offset  # Where it was in view.
            assert view.first == 0 or below_top(app, view) <= -screen  # A screen above shows.
            assert len(view.cards) <= SHOWN_CARDS
        assert view.first < first - 20  # It went past the cards it showed at first.
        reader.scroll_home(animate=False, immediate=True)
        await settle(pilot, seconds=30)
        assert view.first == 0 and reader.scroll_y == 0 and len(view.cards) <= SHOWN_CARDS
        assert "Message 0 of the harbor plans." in "\n".join(screen_text(app))
