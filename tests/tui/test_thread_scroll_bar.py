"""The thread view's scroll bar (#134), driven with Pilot: the reader's bar stands for every
message of a long conversation, though the view shows cards only for those near what is in view
(#114). Its thumb's size is the share of the messages in view, and its place is where they are
among them; dragged, or clicked, it takes the view to the messages at that place in one move,
with no more cards shown than #114 allows. ``Home`` and ``End`` in the reader go to the
conversation's ends in one move too (#222), and make the message there current (#281).

The mailbox is #114's (:mod:`tests.tui.test_long_conversations`): a note on its own, newest, and
conversations of 300 and 100 messages, whose cards are all as tall. #287's test of ``j`` steps
past a card taller than the view has a mailbox of its own (:func:`tall_server`), and so has
#315's of text in view that its card hides, whose messages each have a link
(:func:`linked_server`).
"""

import asyncio
import dataclasses
import math
import random
from collections.abc import Iterator
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from textual._compositor import Compositor
from textual.pilot import Pilot
from textual.screen import Screen
from textual.widgets import Static

from mail_archive.backends import Backends
from mail_archive.core.listing import Row
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import Loaded, Problem, ReaderPane
from mail_archive.tui.widgets.thread import (
    SHOWN_CARDS,
    CardLine,
    ConversationBar,
    MessageCard,
    ThreadView,
)
from tests.messages import crlf
from tests.tui.helpers import SIZE, body_laid_out_late, screen_text, settle
from tests.tui.test_conversations import app_of, made_backends, single
from tests.tui.test_long_conversations import (
    LONG,
    SLOWEST,
    START,
    below_top,
    conversation_at,
    current_card,
    long_server,
    opened,
    reply,
    scrolled_to,
    stepped,
    thread_view,
    ui_thread_timed,
)

#: The 150th message's place among the 300.
MIDDLE = 149

#: A terminal tall enough that the thumb is several rows: about 9 messages in view.
TALL = (120, 100)

#: How many messages the conversation of :func:`tall_server` holds: the cards of the first half
#: fit in the view, and those of the second half are each taller than it.
MIXED = 80

#: How many lines of text each message of that second half has above its own: enough that its
#: card takes more rows than the view at :data:`SIZE` (#287).
DETAILS = 50

#: How many messages the conversation of :func:`linked_server` holds: enough that the cards
#: shown around its middle message and those around its newest share none (#315).
LINKED = 80


@pytest.fixture
def long_mailbox(tmp_path: Path) -> Iterator[Backends]:
    """#114's mailbox, with the conversation of 300 messages.

    Yields:
        Its backends.
    """
    yield made_backends(tmp_path / "long", long_server())


def tall_server() -> FakeImapServer:
    """The fake server with #287's mailbox: a note on its own, newest, and a conversation of
    :data:`MIXED` messages made as #114's are (:func:`~tests.tui.test_long_conversations.reply`),
    each message of its second half with :data:`DETAILS` more lines of text above its own, so
    that its card is taller than the view."""
    server = FakeImapServer()
    details = crlf("".join(f"Detail {each} of the ferry plans.\n" for each in range(DETAILS)))
    for number in range(MIXED):
        message = reply("ferry", number)
        if number >= MIXED // 2:
            head, body = message.split(b"\r\n\r\n", 1)
            message = head + b"\r\n\r\n" + details + body
        server.add_message("INBOX", message, internal_date=START + timedelta(hours=number))
    server.add_message("INBOX", single(0), internal_date=START + timedelta(days=30))
    return server


@pytest.fixture
def tall_mailbox(tmp_path: Path) -> Iterator[Backends]:
    """#287's mailbox (:func:`tall_server`).

    Yields:
        Its backends.
    """
    yield made_backends(tmp_path / "tall", tall_server())


def linked_server() -> FakeImapServer:
    """The fake server with #315's mailbox: a note on its own, newest, and a conversation of
    :data:`LINKED` messages made as #114's are (:func:`~tests.tui.test_long_conversations.reply`),
    each with a link above its text, so that each card lists it, in its links' widget."""
    server = FakeImapServer()
    for number in range(LINKED):
        head, body = reply("pier", number).split(b"\r\n\r\n", 1)
        link = crlf(f"The plans are at https://pier.example.com/plans/{number}\n")
        message = head + b"\r\n\r\n" + link + body
        server.add_message("INBOX", message, internal_date=START + timedelta(hours=number))
    server.add_message("INBOX", single(0), internal_date=START + timedelta(days=30))
    return server


@pytest.fixture
def linked_mailbox(tmp_path: Path) -> Iterator[Backends]:
    """#315's mailbox (:func:`linked_server`).

    Yields:
        Its backends.
    """
    yield made_backends(tmp_path / "linked", linked_server())


def bar_of(app: MailArchiveApp) -> ConversationBar:
    """The reader's vertical scroll bar."""
    bar = app.query_one(ReaderPane).vertical_scrollbar
    assert isinstance(bar, ConversationBar)
    return bar


def thumb(app: MailArchiveApp) -> list[int]:
    """The rows of the reader's scroll bar that its thumb is drawn in, from the bar's top: those
    whose cells grab the thumb when pressed, as Textual draws them."""
    bar = bar_of(app)
    return [
        row
        for row in range(bar.size.height)
        if app.screen.get_style_at(bar.region.x, bar.region.y + row).meta.get("@mouse.down")
        == "grab"
    ]


def in_view(app: MailArchiveApp) -> float:
    """How many messages are in view, counted in the cards' layout: the share of each card in
    view, the space below it counted in it."""
    reader, view = app.query_one(ReaderPane), thread_view(app)
    height = reader.scrollable_content_region.height
    tops = [below_top(app, card) for card in view.cards]
    ends = [*tops[1:], tops[-1] + view.cards[-1].outer_size.height + 1]
    shares = (
        max(0, min(height, end) - max(0, top)) / (end - top)
        for top, end in zip(tops, ends, strict=True)
    )
    return sum(shares)


def counted(monkeypatch: pytest.MonkeyPatch, name: str) -> list[int]:
    """Count the calls of one of the thread view's methods, such as ``show``.

    Returns:
        The count, in a list, which the calls update.
    """
    calls = [0]
    method = getattr(ThreadView, name)

    def call(view: ThreadView, *args: Any, **options: Any) -> Any:
        calls[0] += 1
        return method(view, *args, **options)

    monkeypatch.setattr(ThreadView, name, call)
    return calls


def frames(monkeypatch: pytest.MonkeyPatch, app: MailArchiveApp) -> list[tuple[int, int, int]]:
    """Record each frame the screen draws from now on: where the reader is scrolled to, and the
    thread view's first card and how many it shows, as drawn.

    Returns:
        The frames, in a list that each frame drawn adds to.
    """
    drawn: list[tuple[int, int, int]] = []
    draw = Screen._compositor_refresh
    reader, view = app.query_one(ReaderPane), thread_view(app)

    def record(screen: Screen) -> None:
        drawn.append((round(reader.scroll_y), view.first, len(view.cards)))
        draw(screen)

    monkeypatch.setattr(Screen, "_compositor_refresh", record)
    return drawn


def full_layouts(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count the times from now on that Textual lays out the whole screen again to find a
    widget: after a scroll, it keeps only what is in view laid out, and finding a widget out of
    view, such as a card, has it lay out the rest too (its compositor's ``full_map``).

    Returns:
        The count, in a list, which each such layout updates.
    """
    count = [0]
    full_map = Compositor.full_map.fget
    assert full_map is not None

    def counted(compositor: Compositor) -> Any:
        if compositor.root is not None and compositor._full_map_invalidated:
            count[0] += 1
        return full_map(compositor)

    monkeypatch.setattr(Compositor, "full_map", property(counted))
    return count


async def drag(pilot: Pilot[None], start: int, end: int) -> None:
    """Drag the reader's scroll bar from one of its rows to another, and wait until the app is
    done with what that set off."""
    bar = bar_of(pilot.app)
    await pilot.mouse_down(bar, offset=(0, start))
    await pilot.hover(bar, offset=(0, end))
    await pilot.mouse_up(bar, offset=(0, end))
    await settle(pilot)


@pytest.mark.parametrize("size", [SIZE, TALL], ids=["40 rows", "100 rows"])
async def test_at_its_150th_message_the_thumb_sits_mid_bar_its_size_the_share_in_view(
    long_mailbox: Backends, size: tuple[int, int]
) -> None:
    """Opened at its 150th message of 300, the conversation's thumb sits near the middle of the
    bar, where the 150th of 300 is, and its size is the share of the messages in view, one row
    at least, as Textual draws a thumb: about a third of a row's share on a terminal of 40
    rows, so one row, and about three rows on one of 100."""
    app = app_of(long_mailbox)
    async with app.run_test(size=size) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        reader = app.query_one(ReaderPane)
        assert reader.step(MIDDLE - (LONG - 1))
        await settle(pilot)
        assert below_top(app, current_card(app, MIDDLE)) == 0  # The 150th at the top.
        height = bar_of(app).size.height
        shown = in_view(app)
        size_in_rows = max(1.0, shown / LONG * height)
        top = (height - size_in_rows) * MIDDLE / (LONG - shown)
        rows = thumb(app)
        said = f"thumb {rows}, {shown:.1f} in view, a bar of {height}"
        assert rows == list(range(rows[0], rows[-1] + 1)), said
        assert abs(rows[0] - top) <= 1, said
        assert math.ceil(size_in_rows) <= len(rows) <= math.ceil(size_in_rows) + 1, said
        assert abs(rows[0] + len(rows) / 2 - height / 2) <= 2, said  # Near the middle.


async def test_dragging_the_thumb_to_the_top_shows_the_first_message_and_to_the_bottom_the_last(
    long_mailbox: Backends, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dragged from the bottom of the bar, where the newest message puts it, to the top, the
    thumb takes the view to the top of the conversation, its first message's card in view, in
    one move: the cards around it shown at once in place of those before, none a few at a time,
    and every frame drawn since at the top. Dragged back to the bottom, it shows the last
    message's card, as far down as the view goes, in one move too: every frame since with the
    last cards, the first of them as far down as the cards before them went, which is up to
    3 rows short, since the cards at the top had no line above them."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        reader, view = app.query_one(ReaderPane), thread_view(app)
        last = bar_of(app).size.height - 1
        assert thumb(app) == [last]
        shows, extends = counted(monkeypatch, "show"), counted(monkeypatch, "extend")
        drawn = frames(monkeypatch, app)
        newest = (round(reader.scroll_y), view.first, len(view.cards))
        await drag(pilot, last, 0)
        assert view.first == 0 and reader.scroll_y == 0 and len(view.cards) == SHOWN_CARDS
        assert 0 <= below_top(app, view.cards[0]) < reader.scrollable_content_region.height
        assert "Message 0 of the harbor plans." in "\n".join(screen_text(app))
        assert thumb(app) == [0]
        assert shows == [1] and extends == [0]
        assert {frame for frame in drawn if frame != newest} == {(0, 0, SHOWN_CARDS)}, drawn
        drawn.clear()
        await drag(pilot, 0, last)
        assert view.first + len(view.cards) == LONG and len(view.cards) == SHOWN_CARDS
        assert reader.scroll_y == reader.max_scroll_y
        assert "Message 299 of the harbor plans." in "\n".join(screen_text(app))
        assert thumb(app) == [last]
        assert shows == [2] and extends == [0]
        end = round(reader.scroll_y)
        since = [frame for frame in drawn if frame[1] != 0]
        assert since[-1] == newest == (end, LONG - SHOWN_CARDS, SHOWN_CARDS), drawn
        assert all(frame[1:] == newest[1:] and end - 3 <= frame[0] for frame in since), drawn


async def test_however_far_the_thumb_is_dragged_it_follows_the_mouse_with_few_cards_shown(
    long_mailbox: Backends, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dragged a row at a time from the bottom of the bar to its top and back, the thumb
    follows the mouse, the view at the messages it stands for, and the view shows no more cards
    than #114 allows, SHOWN_CARDS; no callback of the UI thread's takes over 50 ms (#29's
    bound), with garbage collection held off as #29's test holds it."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        view = thread_view(app)
        bar = bar_of(app)
        last = bar.size.height - 1
        await pilot.mouse_down(bar, offset=(0, last))
        with ui_thread_timed(monkeypatch) as timings:
            for row in [*range(last - 1, -1, -1), *range(1, last + 1)]:
                await pilot.hover(bar, offset=(0, row))
                await settle(pilot)
                assert row in thumb(app), (row, thumb(app))
                assert len(view.cards) <= SHOWN_CARDS, row
        await pilot.mouse_up(bar, offset=(0, last))
        await settle(pilot)
        assert not timings.slowest or max(timings.slowest)[0] < SLOWEST, timings.worst()


async def test_a_short_move_keeps_the_cards_of_the_messages_still_shown(
    long_mailbox: Backends, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dragged from the bottom of the bar to its middle, the thumb shows cards around the
    messages there in place of all those shown; dragged on two rows, some 16 messages on, it
    keeps the cards of the messages it still shows as they were, filled, and hides and shows
    only those at either end, so that only theirs are laid out again (ThreadView.around)."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        view, bar = thread_view(app), bar_of(app)
        middle = bar.size.height // 2
        shows = counted(monkeypatch, "show")
        await drag(pilot, bar.size.height - 1, middle)
        assert shows == [1]
        before = {(card.row.kind, card.row.id): card for card in view.cards}
        first = view.first
        await drag(pilot, middle, middle + 2)
        assert shows == [1] and view.first > first, (shows, first, view.first)
        kept = [card for card in view.cards if (card.row.kind, card.row.id) in before]
        assert kept and len(kept) < len(view.cards) <= SHOWN_CARDS
        assert all(card is before[card.row.kind, card.row.id] for card in kept)
        assert all(card.filled for card in view.cards)


async def test_a_click_on_the_bar_takes_the_view_there_in_one_move(
    long_mailbox: Backends, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clicked, the bar takes the view to the messages at the place clicked, the thumb's middle
    there, in one move, as dragging the thumb there does; clicked at its top, to the top. For a
    message on its own, the bar is Textual's own, which stands for what the pane holds."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        long = conversation_at(app, LONG)
        await opened(pilot, long)
        reader, view, bar = app.query_one(ReaderPane), thread_view(app), bar_of(app)
        room = bar.size.height - 1  # The rows the thumb travels: it is a row.
        middle = bar.size.height // 2
        shows, extends = counted(monkeypatch, "show"), counted(monkeypatch, "extend")
        await pilot.click(bar, offset=(0, middle))
        await settle(pilot)
        assert middle in thumb(app) and shows == [1] and extends == [0]
        span = bar.drawn
        assert span is not None
        assert abs(span.start - middle / room * (LONG - span.size)) < 1, span
        top = next(card for card in view.cards if below_top(app, card) >= 0)
        assert view.rows.index(top.row) == math.ceil(span.start)  # Its card in view.
        await pilot.click(bar, offset=(0, 0))
        await settle(pilot)
        assert view.first == 0 and reader.scroll_y == 0 and thumb(app) == [0]
        await opened(pilot, 0)  # The note, on its own.
        assert bar.drawn is None


async def test_a_read_of_the_mail_after_a_drag_keeps_the_messages_in_view(
    long_mailbox: Backends,
) -> None:
    """Dragged to the middle, the view isn't held at a card, as a step holds the current one:
    read again with the same messages, as after a sync, it stays where it is; read with one
    fewer, as after the oldest was deleted elsewhere, it keeps the card in view where it was,
    rather than going back to the current message, the newest (#165)."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        reader, view = app.query_one(ReaderPane), thread_view(app)
        bar = bar_of(app)
        await drag(pilot, bar.size.height - 1, bar.size.height // 2)
        card = next(card for card in view.cards if below_top(app, card) >= 0)
        offset, scrolled = below_top(app, card), reader.scroll_y
        assert reader.row is not None
        row = dataclasses.replace(reader.row)
        members = [dataclasses.replace(each) for each in reader.members]  # Oldest first.
        reader.show_conversation(row)
        await reader.show_thread(row, members)
        await settle(pilot)
        assert reader.scroll_y == scrolled
        again = dataclasses.replace(row, members=row.members[1:])
        reader.show_conversation(again)
        await reader.show_thread(again, members[1:])
        await settle(pilot)
        kept = view.card(card.row)
        assert kept is not None and below_top(app, kept) == offset
        assert view.current == LONG - 2 and view.current_card is None  # The newest, not shown.


async def test_each_click_draws_the_thumb_where_it_took_the_view(long_mailbox: Backends) -> None:
    """Clicked at 80 rows in a seeded order, the bar draws its thumb at the row clicked each
    time, for where the click took the view: a move whose cards lay out to the scroll and the
    height the last ones did changes nothing Textual draws the bar again for, so the thread view
    has it drawn again whenever its cards change (6 of these 80 clicks left the thumb behind)."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        reader, bar = app.query_one(ReaderPane), bar_of(app)
        last = bar.size.height - 1
        order = random.Random(134)  # noqa: S311 - test data, not secrets
        behind = []
        for _ in range(80):
            row = order.randrange(0, last + 1)
            await pilot.click(bar, offset=(0, row))
            await settle(pilot)
            if row not in thumb(app) or bar.drawn != reader._span():
                behind.append((row, thumb(app), bar.drawn, reader._span()))
        assert not behind, behind


async def test_a_read_of_the_mail_with_other_messages_draws_the_bar_for_them(
    long_mailbox: Backends,
) -> None:
    """Dragged to the middle, then read again with the 100 oldest messages gone, and again with
    one more than at first, as a sync could find them, the bar is drawn for the messages the
    view then shows, 200 and then 301, though the view keeps the card in view where it was
    (#165), so that it doesn't scroll."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        reader, bar = app.query_one(ReaderPane), bar_of(app)
        await drag(pilot, bar.size.height - 1, bar.size.height // 2)
        assert reader.row is not None
        row = reader.row
        members = [dataclasses.replace(each) for each in reader.members]  # Oldest first.
        newest = members[-1]
        one_more = dataclasses.replace(newest, id=newest.id + 100_000)
        for shown, edges in (
            (members[100:], row.members[100:]),
            ([*members, one_more], (*row.members, row.members[-1])),
        ):
            again = dataclasses.replace(row, members=edges)
            reader.show_conversation(again)
            await reader.show_thread(again, shown)
            await settle(pilot)
            assert bar.drawn is not None and bar.drawn == reader._span(), bar.drawn
            assert bar.drawn.total == len(shown)


async def test_a_read_of_the_mail_right_after_a_jump_ahead_keeps_the_text_in_view(
    long_mailbox: Backends,
) -> None:
    """Scrolled up to where the view shows cards above, which jumps ahead to where the text in
    view will be before they are laid out, then read again with one message fewer in the frame
    that follows, the view keeps that text where it was: what is in view is the place still to
    be put back, not the new scroll against the cards' old layout."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        reader, view, bar = app.query_one(ReaderPane), thread_view(app), bar_of(app)
        await drag(pilot, bar.size.height - 1, bar.size.height // 2)
        screen = reader.scrollable_content_region.height
        top = round(reader.scroll_y) - screen
        for _ in range(40):  # Up a screen at a time till the next one shows cards above.
            y = reader._content_y(view)
            assert y is not None
            if view.first > 0 and y > top - screen:
                break
            reader.scroll_to(y=top, animate=False, immediate=True)
            await settle(pilot)
            top = round(reader.scroll_y) - screen
        reader.scroll_to(y=top, animate=False, immediate=True)
        seen = next(card for card in view.cards if below_top(app, card) >= 0)
        message, offset = seen.row, below_top(app, seen)  # Its card can take another message.
        first = view.first
        reader._cover()  # As its callback after this frame runs: cards above, the jump ahead.
        assert view.first < first
        assert reader.row is not None
        again = dataclasses.replace(reader.row, members=reader.row.members[:-1])
        members = [dataclasses.replace(each) for each in reader.members][:-1]  # Newest gone.
        reader.show_conversation(again)
        await reader.show_thread(again, members)
        await settle(pilot)
        kept = view.card(message)
        assert kept is not None, message
        assert below_top(app, kept) == offset, (offset, below_top(app, kept))


async def test_a_drag_back_to_the_bars_end_row_reaches_that_end(long_mailbox: Backends) -> None:
    """Grabbed on the bar's first row a little way down the conversation, where the thumb is
    still drawn there, dragged down and back up to that row, the thumb takes the view to the top,
    as a drag from lower down does; and grabbed on the last row a little way up, dragged up and
    back down to it, to the end."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        reader, view, bar = app.query_one(ReaderPane), thread_view(app), bar_of(app)
        last = bar.size.height - 1
        for end, back, rows in ((0, 3, 30), (last, last - 3, -6)):
            await pilot.click(bar, offset=(0, end))
            await settle(pilot)
            reader.scroll_to(y=reader.scroll_y + rows, animate=False, immediate=True)
            await settle(pilot)
            assert end in thumb(app) and 0 < reader.scroll_y < reader.max_scroll_y, thumb(app)
            await pilot.mouse_down(bar, offset=(0, end))
            await pilot.hover(bar, offset=(0, back))
            await settle(pilot)
            await pilot.hover(bar, offset=(0, end))
            await settle(pilot)
            await pilot.mouse_up(bar, offset=(0, end))
            await settle(pilot)
            if end == 0:
                assert view.first == 0 and reader.scroll_y == 0
            else:
                assert view.first + len(view.cards) == LONG
                assert reader.scroll_y == reader.max_scroll_y


async def test_a_step_that_shows_cards_above_draws_its_first_frame_in_place(
    long_mailbox: Backends, monkeypatch: pytest.MonkeyPatch
) -> None:
    """k steps from the newest of the 300 messages show cards above the view every fifth step
    or so; each step draws every frame with the view where the step leaves it, rather than a
    first one at the scroll from before the cards showed, put right a frame later (#114's and
    #133's known limit): the view scrolls at once to where the card is to be."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        reader, view = app.query_one(ReaderPane), thread_view(app)
        await pilot.press("l")
        await settle(pilot)
        drawn = frames(monkeypatch, app)
        shown_above = 0
        for place in reversed(range(LONG - 41, LONG - 1)):
            drawn.clear()
            first = view.first
            await stepped(app, "k", place)
            await settle(pilot)
            shown_above += view.first < first
            here = (round(reader.scroll_y), view.first, len(view.cards))
            assert set(drawn) <= {here}, (place, drawn, here)
        assert shown_above >= 5


async def test_a_scroll_that_shows_cards_above_draws_every_frame_with_the_text_in_place(
    long_mailbox: Backends, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scrolled up a screen at a time from the newest of the 300 messages, then back down, the
    view shows cards above what is in view every few screens, and hides those far above it;
    every frame drawn after each scroll has the card at the top of the view where the scroll
    left it, rather than a first one at the scroll from before the cards changed, put right a
    frame later (#114's known limit)."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        reader, view = app.query_one(ReaderPane), thread_view(app)
        screen = reader.scrollable_content_region.height
        kept: list[MessageCard] = []
        drawn: list[int] = []  # Where the kept card's top is below the view's, in each frame.
        draw = Screen._compositor_refresh

        def record(each: Screen) -> None:
            if kept:
                drawn.append(below_top(app, kept[0]))
            draw(each)

        monkeypatch.setattr(Screen, "_compositor_refresh", record)
        shown, hidden = 0, 0
        for move in [-screen] * 20 + [screen] * 20:
            first = view.first
            reader.scroll_to(y=reader.scroll_y + move, animate=False, immediate=True)
            kept[:] = [next(card for card in view.cards if below_top(app, card) >= 0)]
            offset = below_top(app, kept[0])
            drawn.clear()
            await settle(pilot)
            shown += view.first < first
            hidden += view.first > first
            assert set(drawn) <= {offset}, (move, drawn, offset)
        assert shown >= 3 and hidden >= 3, (shown, hidden)


async def test_j_steps_and_scrolls_draw_the_bar_from_the_cards_in_view(
    long_mailbox: Backends, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stepped down with j, then scrolled up 3 rows at a time, as by the mouse wheel, the reader
    draws its scroll bar from the cards in view, and measures the cards only for a step that
    shows or hides some: Textual lays the whole screen out again, to find a card out of view,
    a few times in 20 frames, as the cards shown change, rather than every frame, as looking at
    every card for each draw of the bar, or each step, had it do."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        reader = app.query_one(ReaderPane)
        await pilot.press("l")
        await settle(pilot)
        for place in reversed(range(LONG - 21, LONG - 1)):  # So that 20 j steps follow.
            await stepped(app, "k", place)
        await settle(pilot)
        count = full_layouts(monkeypatch)
        for place in range(LONG - 20, LONG):
            await stepped(app, "j", place)
            await settle(pilot)
        steps, count[0] = count[0], 0
        for _ in range(20):
            reader.scroll_to(y=reader.scroll_y - 3, animate=False, immediate=True)
            await pilot.pause()
            await pilot.pause()
        await settle(pilot)
        assert steps <= 6 and count[0] <= 6, (steps, count[0])


def keys_on(app: MailArchiveApp, place: int) -> None:
    """Check that the reader's keys act on the conversation's message at a place: it is current,
    its card the only one marked (:func:`current_card`), and its body is the one the links,
    attachments and source keys read, the harbor conversation's message of that number."""
    current_card(app, place)
    loaded = app.query_one(ReaderPane).loaded
    assert loaded is not None and f"<harbor-{place}@example.com>".encode() in loaded.opened.raw


async def test_home_and_end_in_the_reader_go_to_the_first_and_last_message_in_one_move(
    long_mailbox: Backends, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the reader focused on the conversation of 300 messages, opened at its newest, Home
    takes the view to its first message's card in one move, as dragging the thumb to the top
    does: the cards around it shown at once in place of those before, none a few at a time, and
    every frame drawn since at the top. It makes the first message current too, as a step to it
    would (#281): its card the one marked, and the keys on it; so j then steps to the second,
    rather than past the newest to the list's next row. End takes the view back to the last
    message's card, as far down as the view goes, in one move too, and makes it current, so that
    k steps to the one before it. Neither shows more cards than #114 allows, nor takes a
    callback of the UI thread's over 50 ms (#29's bound). With the list focused, they still move
    its cursor to its first row and its last (#222)."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        long = conversation_at(app, LONG)
        await opened(pilot, long)
        reader, view = app.query_one(ReaderPane), thread_view(app)
        messages = app.query_one(MessageList)
        await pilot.press("l")
        await settle(pilot)
        assert app.focused is reader
        shows, extends = counted(monkeypatch, "show"), counted(monkeypatch, "extend")
        drawn = frames(monkeypatch, app)
        newest = (round(reader.scroll_y), view.first, len(view.cards))
        with pytest.MonkeyPatch.context() as patch, ui_thread_timed(patch) as timings:
            await pilot.press("home")
            await settle(pilot)
            assert view.first == 0 and reader.scroll_y == 0 and len(view.cards) == SHOWN_CARDS
            assert "Message 0 of the harbor plans." in "\n".join(screen_text(app))
            assert shows == [1] and extends == [0]
            assert {frame for frame in drawn if frame != newest} == {(0, 0, SHOWN_CARDS)}, drawn
            keys_on(app, 0)
            await stepped(app, "j", 1)
            await settle(pilot)
            keys_on(app, 1)
            assert messages.cursor == long
            drawn.clear()
            await pilot.press("end")
            await settle(pilot)
        assert not timings.slowest or max(timings.slowest)[0] < SLOWEST, timings.worst()
        assert view.first + len(view.cards) == LONG and len(view.cards) == SHOWN_CARDS
        assert reader.scroll_y == reader.max_scroll_y
        assert "Message 299 of the harbor plans." in "\n".join(screen_text(app))
        assert shows == [2] and extends == [0]
        end = round(reader.scroll_y)
        since = [frame for frame in drawn if frame[1] != 0]
        assert since[-1] == newest == (end, LONG - SHOWN_CARDS, SHOWN_CARDS), drawn
        assert all(frame[1:] == newest[1:] and end - 3 <= frame[0] for frame in since), drawn
        keys_on(app, LONG - 1)
        await stepped(app, "k", LONG - 2)
        await settle(pilot)
        keys_on(app, LONG - 2)
        assert messages.cursor == long
        await pilot.press("h", "end")
        await settle(pilot)
        assert app.focused is messages and messages.cursor == messages.rows - 1
        await pilot.press("home")
        await settle(pilot)
        assert messages.cursor == 0


async def test_a_body_laid_out_late_leaves_the_view_at_the_end_that_end_goes_to(
    long_mailbox: Backends,
) -> None:
    """The Home and End test's failure, made on demand (#411): opened at its newest, the
    conversation of 300 messages holds the newest card at the end of the view, and goes on
    holding it there once a body above it is laid out late, by Textual's layout of what is in view
    alone after a scroll, which sets the reader's height without its watcher. So the view sampled
    there is the end that End goes to; it was left short of it for good, by the rows the body
    added, as CI's failed run sampled it 7 rows short."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        reader = app.query_one(ReaderPane)
        card = await body_laid_out_late(pilot)
        assert scrolled_to(app, card)
        newest = round(reader.scroll_y)
        await pilot.press("l", "end")
        await settle(pilot)
        assert round(reader.scroll_y) == round(reader.max_scroll_y) == newest


async def test_k_steps_find_their_cards_without_laying_out_the_whole_screen(
    long_mailbox: Backends, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stepped up with k from the 150th of the 300 messages, then down with j, the reader finds
    the card each step goes to, and draws its mark, with Textual laying the whole screen out
    again no more often for k than for j, in the 20 steps of each that show and hide no cards,
    about four in five: a k step's card is out of view, above the current card at the top of the
    view, and Textual finds a widget out of view only by laying out the rest too (#222). Each key
    goes as the app's simulate_key sends it, and the count is read once the app has settled,
    before the test looks at the card: its own look at a card still out of view would lay the
    screen out too."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        reader, view = app.query_one(ReaderPane), thread_view(app)
        await pilot.press("l")
        assert reader.step(MIDDLE - (LONG - 1))  # Room for the steps either way.
        await settle(pilot)
        count = full_layouts(monkeypatch)
        layouts: dict[str, list[int]] = {"k": [], "j": []}  # Of the steps that change no cards.
        place = MIDDLE
        for key, delta in (("k", -1), ("j", 1)):
            for _ in range(40):
                shown, count[0] = (view.first, len(view.cards)), 0
                place += delta
                app.simulate_key(key)
                await settle(pilot)
                laid = count[0]
                assert scrolled_to(app, current_card(app, place)), place
                if (view.first, len(view.cards)) == shown:
                    layouts[key].append(laid)
                if len(layouts[key]) == 20:
                    break
        assert len(layouts["k"]) == len(layouts["j"]) == 20, layouts
        assert sum(layouts["k"]) <= sum(layouts["j"]), layouts


async def test_j_steps_past_a_tall_card_find_their_cards_without_laying_out_the_whole_screen(
    tall_mailbox: Backends, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stepped down with j through #287's conversation from its 11th message, the reader finds
    the card each step goes to, and draws its mark, with Textual laying the whole screen out
    again no more often in 20 steps from a card taller than the view than in 20 between cards
    that fit in it, of the steps that show and hide no cards: the current card's top is held at
    the top of the view, so the card a step from a tall one goes to is out of view below it, as
    a k step's is above the current card (#222). Each such card ends with its top at the top of
    the view, as when the step looked for it, and in every frame drawn since the key, as no
    card's rows changed with the step. Keys go, and the count is read, as in the k test."""
    app = app_of(tall_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, MIXED))
        reader, view = app.query_one(ReaderPane), thread_view(app)
        await pilot.press("l")
        assert reader.step(10 - (MIXED - 1))  # Room for 20 steps of each kind after it.
        await settle(pilot)
        screen = reader.scrollable_content_region.height
        count, drawn = full_layouts(monkeypatch), frames(monkeypatch, app)
        layouts: dict[str, list[int]] = {"fit": [], "tall": []}  # Of the steps that change none.
        for place in range(11, MIXED):
            before = view.current_card
            index = place - view.first
            ahead = view.cards[index] if index < len(view.cards) else None
            assert before is not None
            kind = None
            if before.outer_size.height > screen:
                kind = "tall"
                assert ahead is None or not reader.can_view_partial(ahead), place
            elif ahead is not None and ahead.outer_size.height <= screen:
                kind = "fit"
            shown, count[0] = (view.first, len(view.cards)), 0
            drawn.clear()
            app.simulate_key("j")
            await settle(pilot)
            laid = count[0]
            card = current_card(app, place)
            assert scrolled_to(app, card), place
            if kind is None or (view.first, len(view.cards)) != shown:
                continue
            if kind == "tall":
                here = (round(reader.scroll_y), view.first, len(view.cards))
                assert below_top(app, card) == 0 and set(drawn) <= {here}, (place, drawn, here)
            if len(layouts[kind]) < 20:
                layouts[kind].append(laid)
            if all(len(each) == 20 for each in layouts.values()):
                break
        assert len(layouts["fit"]) == len(layouts["tall"]) == 20, layouts
        assert sum(layouts["tall"]) <= sum(layouts["fit"]), layouts


async def test_a_read_of_the_mail_as_a_body_arrives_keeps_its_card_where_it_was(
    long_mailbox: Backends, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opened with its bodies held back, and dragged to its middle, the conversation's cards
    each say below their line that their message is opening, in the line's widget (#164). With
    the top of the view on one card's note, that card's body arrives, which takes the note from
    its line, and once the frame that lays the body out has laid the line out without it, while
    the view is still to be put back in place, the conversation is read again with one message
    fewer: the view keeps the card where it was, rather than show the cards around the current
    message, the newest, at the scroll from before (#195's known limit)."""
    held: dict[tuple[int, int], Loaded | Problem | None] = {}
    show_message = ReaderPane.show_message

    def hold(reader: ReaderPane, row: Row, member: Row, result: Loaded | Problem | None) -> None:
        held[member.kind, member.id] = result

    monkeypatch.setattr(ReaderPane, "show_message", hold)
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        reader, view, bar = app.query_one(ReaderPane), thread_view(app), bar_of(app)
        await drag(pilot, bar.size.height - 1, bar.size.height // 2)
        card = next(card for card in view.cards if below_top(app, card) > 0)
        line = card.query_one(CardLine)
        y, rows = reader._content_y(line), line.outer_size.height
        assert not card.filled and y is not None and rows > 1
        note = 1 - rows  # How far the line's top is above its last row, the note's.
        reader.scroll_to(y=y - note, animate=False, immediate=True)  # The note at the top.
        await settle(pilot)
        assert reader._in_view() == (line, note)
        offset, message, row = below_top(app, card), card.row, reader.row
        assert offset == note and row is not None
        show_message(reader, row, message, held[message.kind, message.id])  # Its body arrives.
        assert card.filled
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10
        while line.outer_size.height == rows and loop.time() < deadline:
            await asyncio.sleep(0)  # A turn between each of the app's callbacks.
        assert line.outer_size.height == rows - 1 and reader._anchor == (line, note)
        again = dataclasses.replace(row, members=row.members[1:])
        members = [dataclasses.replace(each) for each in reader.members][1:]  # The oldest gone.
        reader.show_conversation(again)
        await reader.show_thread(again, members)
        await settle(pilot)
        kept = view.card(message)
        assert kept is not None, (view.first, len(view.cards))
        assert below_top(app, kept) == offset, (offset, below_top(app, kept))


async def test_a_read_of_the_mail_after_a_card_hides_the_text_in_view_keeps_the_first_card_in_view(
    linked_mailbox: Backends,
) -> None:
    """Dragged to the middle of a conversation whose messages each have a link, with the top of
    the view on one card's links, that card is given another message, as the thread view gives
    its cards, through keep_place(), which holds the links in view: the card hides their widget
    (#164). Once the frame after it has laid the card out without them, while the view is still
    to be put back in place, the conversation is read again with one message fewer. The text to
    put back isn't laid out, so says nothing of where its card is: the first card in view stands
    for it (#222), and the view keeps that card where it was, rather than show the cards around
    the current message, the newest, at the scroll from before (#315)."""
    app = app_of(linked_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LINKED))
        reader, view, bar = app.query_one(ReaderPane), thread_view(app), bar_of(app)
        await drag(pilot, bar.size.height - 1, bar.size.height // 2)
        card = next(card for card in view.cards if below_top(app, card) > 0)
        links = card.query_one(".card-links", Static)
        y = reader._content_y(links)
        assert links.display and y is not None
        reader.scroll_to(y=y, animate=False, immediate=True)  # Its links at the top of the view.
        await settle(pilot)
        assert reader._in_view() == (links, 0) and reader._held is None
        newest = view.rows[-1]
        assert view.card(newest) is None  # No card shown has its message.
        reader.keep_place(partial(card.reset, newest, current=False))
        assert not links.display
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10
        while reader._content_y(links) is not None and loop.time() < deadline:
            await asyncio.sleep(0)  # A turn between each of the app's callbacks.
        assert links.is_attached and reader._content_y(links) is None
        assert reader._anchor == (links, 0) and reader._held is None  # Still to be put back.
        found = reader._in_view()
        first = view.cards[view.cards.index(card) + 1]  # The card's own rows are above the view.
        assert found is not None and found[0] in first.walk_children()
        offset, message, row = below_top(app, first), first.row, reader.row
        assert reader._card_in_view() == ((message.kind, message.id), offset)
        assert row is not None
        again = dataclasses.replace(row, members=row.members[1:])
        members = [dataclasses.replace(each) for each in reader.members][1:]  # The oldest gone.
        reader.show_conversation(again)
        await reader.show_thread(again, members)
        await settle(pilot)
        kept = view.card(message)
        assert kept is not None, (view.first, len(view.cards))
        assert below_top(app, kept) == offset, (offset, below_top(app, kept))
