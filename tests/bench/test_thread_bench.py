"""Benchmarks for moving through a long conversation in the thread view: on a runner as fast as
CI's typical one, every ``j`` and ``k`` step through 300 messages (#133) takes under 40 ms of the
UI thread's time in at least two of the bench's three passes, all that the step sets off
counted, and the median step under 7.5 ms; and every move of the scroll bar's thumb dragged
through the 300 messages (#134) takes under 50 ms in at least two of its three passes, #29's
bound on one callback, and the median move under 29 ms (#273).

A spike of the runner's own can make any one step or move slow: a bound on the slowest move
failed a bench job that one move took past it (#273), and a bound on the second slowest failed
three that two spikes took past it, where the app's slowest steps and moves never fall (#439).
A spike falls on one pass, and a slowness the app makes at a step or a move comes every pass,
so what is bounded is each one's middle time over the three passes, at the slowest of them.

On another runner the bounds are scaled by how long a reference takes there, timed after each
step and each move (#202): Textual laying out a made message's text, with none of the app's
code in it (:class:`tests.bench.tooling.Reference`). A loaded runner slows the reference as it
slows the steps, and a regression in the app slows the steps far more than the reference. A
release of Textual or Rich can move the reference too, so a run with releases other than those
it was timed with says so beside it (#273).

The mailbox is #114's (:mod:`tests.tui.test_long_conversations`): on the fake server, a note on
its own, newest, and conversations of 300 and 100 messages, each reply quoting the one before
it and ending with a signature. The reader opens the conversation of 300, every body arrives,
and ``k`` steps from its newest message to its first, then ``j`` back, one step at a time,
three times.

A step's time is the UI thread's own CPU time in the app's callbacks from the key until the app
has done all the step set off: the key's handler, the frame's layout and drawing, scrolling to
the card, and the cards shown and hidden around it. Garbage collection is held off while it is
timed, as #29's test holds it; #115's benchmark times the collector's pauses. The wait between
steps is the test's own, with no Pilot in it: Pilot's waits post to every widget on the screen,
whose callbacks would count as the app's.

A move of the thumb is timed the same way, from the mouse's move, sent as Pilot sends it but
with none of Pilot's waits, until the app has done all it set off: most moves take the view
further than the cards shown, so they lay out a window of cards afresh. A move is a row of the
bar and the way it is reached, up from the row below or down from the row above, each made once
a pass.

CI's bench job runs them (``uv run pytest -m bench``).
"""

import asyncio
import statistics
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path

import pytest
from textual import events
from textual.geometry import Offset

from mail_archive.backends import Backends
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.thread import SHOWN_CARDS
from tests.bench.tooling import Reference, versions
from tests.tui.helpers import SIZE, laid_out, settle
from tests.tui.test_conversations import app_of, made_backends
from tests.tui.test_long_conversations import (
    LONG,
    SLOWEST,
    conversation_at,
    long_server,
    opened,
    scrolled_to,
    thread_view,
    ui_thread_timed,
)

pytestmark = pytest.mark.bench

#: The longest a step may take of the UI thread's time by its middle time over the three passes,
#: at the slowest step, on a runner as fast as CI's typical one. On another it is scaled by how
#: long the reference takes there beside the steps (:meth:`~tests.bench.tooling.Reference.scaled`,
#: #202).
#:
#: It was 50 ms on the slowest step, #29's bound on one callback (#202), then, as #164 made the
#: steps cheaper, 40 on the second slowest of one pass (#273): at 50 a regression that doubles
#: every callback's time passed. The second slowest read 23.5 to 34.7 ms in 231 of 232 bench
#: jobs, and 40.4 in one, on two spikes of the runner's own where no other job's five slowest
#: steps fell, ``k`` to message 137 and ``j`` to 94 (#439). By the middle time the slowest step
#: is the app's own, ``k`` to message 7, at 29.0 to 33.2 ms, where a busy wait of 60 ms at two
#: steps of each pass reads 62.5 to 71.1 ms and doubled callbacks 59.8 to 65.9 (#439's probes,
#: on four runners): about 1.2 times room, and the regressions 1.5 times over or more.
TARGET = 0.040

#: The longest the median step may take on such a runner, scaled the same way (#202).
#:
#: The slowest steps already lay out every card shown, so a step that lays all of them out, as
#: each did before #133, leaves the slowest as they were: the bound on them can't see it. It
#: about doubles the median, which reads as 9.7 to 11.4 ms, the least on a slow runner (#273's
#: probes). Unchanged, the median has read as 4.2 to 5.7 ms since #164 made the cards' widgets
#: fewer. At 7.5 ms each has about 1.3 times room. It was 8 ms, set before #164 (#202).
MEDIAN_TARGET = 0.0075

#: The longest the median move of the thumb may take on such a runner, scaled the same way
#: (#273). A move past the cards shown that lays out all 21 cards afresh, as each did before
#: ``ThreadView.around()`` kept those it shares (af55353), reads as 33.5 to 34.5 ms by the
#: median (#273's probes). Unchanged, the median has read as 20.2 to 24.9 ms since #164, and as
#: 25.6 ms on #200's failed attempt, before it. At 29 ms each has about 1.15 times room.
MOVE_MEDIAN_TARGET = 0.029

#: The longest a move of the thumb may take of the UI thread's time by its middle time over the
#: three passes, at the slowest move, on such a runner, scaled the same way: #29's bound on one
#: callback.
#:
#: It bounded the second slowest move (#273), which read 27.9 to 42.8 ms in 230 of 232 bench
#: jobs, and failed two, 50.6 and 52.7 ms, on spikes of the runner's own, each on a row of its
#: own, where the app's slowest moves, to rows 1 and 33, didn't fall; the third slowest would
#: have failed one of them, 52.3 (#439). By the middle time, the slowest move of those jobs read
#: at most 49.1 ms, as far as their five slowest tell, and is the app's own, up to row 1, at 29.1
#: to 32.8 ms in #439's probes, where a busy wait of 60 ms at two moves of each pass reads 77.0 to
#: 88.3 ms and doubled callbacks 58.9 to 65.2: about 1.5 times room, and the regressions 1.15
#: times over or more.
MOVE_TARGET = SLOWEST

#: How many times each bench makes its walk, each step or move once a pass: what is bounded is
#: each one's middle time over the passes, as a spike of the runner's own falls on one pass and a
#: slowness the app makes comes every pass (#439).
PASSES = 3


def middles(timed: dict[str, list[float]]) -> list[tuple[float, str]]:
    """Each step's or move's middle time over the passes, the slowest first: of three passes,
    the time it took in two of them at most.

    Args:
        timed: Each step or move, by what it was, and how long it took in each pass.

    Returns:
        Each one's middle time, in seconds, and what it was.
    """
    return sorted(((statistics.median(each), what) for what, each in timed.items()), reverse=True)


def said(timed: dict[str, list[float]], top: int = 5) -> str:
    """Say which steps or moves took longest by their middle time, and their times in each pass.

    Args:
        timed: As :func:`middles` takes it.
        top: How many to say.

    Returns:
        Such as ``"31.2 ms (k to message 7: 30.1, 31.2, 33.0)"``.
    """
    return ", ".join(
        f"{middle * 1000:.1f} ms ({what}: {', '.join(f'{one * 1000:.1f}' for one in timed[what])})"
        for middle, what in middles(timed)[:top]
    )


@pytest.fixture
def long_mailbox(tmp_path: Path) -> Iterator[Backends]:
    """#114's mailbox, with the conversation of 300 messages.

    Yields:
        Its backends.
    """
    yield made_backends(tmp_path / "long", long_server())


async def step(app: MailArchiveApp, key: str, place: int) -> None:
    """Press ``j`` or ``k``, then wait until the message at a place is current and scrolled to,
    and the app has nothing left to do: nothing to read, lay out, draw or put in place.

    Raises:
        AssertionError: If it never gets there.
    """
    app.simulate_key(key)
    view = thread_view(app)
    calm = 0
    for _ in range(10_000):
        await asyncio.sleep(0.002)
        card = view.current_card
        done = (
            app.settled
            and laid_out(app)
            and view.current == place
            and card is not None
            and scrolled_to(app, card)
        )
        calm = calm + 1 if done else 0
        if calm == 3:  # Still so after two more looks: no event of the step's is still queued.
            return
    raise AssertionError(f"the step to the message at {place} never settled")


async def test_each_j_and_k_step_through_300_messages_takes_under_40_ms_in_two_of_three_passes(
    long_mailbox: Backends, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``k`` from the newest of the 300 messages to the first, then ``j`` back, three times: on a
    runner as fast as CI's typical one, every step takes under 40 ms of the UI thread's time by
    its middle time over the three passes (#439), and the median step under 7.5 ms (#273), both
    bounds scaled to the runner the bench runs on by the reference timed after each step (#202).
    The median, the 95th percentile, the slowest steps and the slowest by their middle time are
    printed, with the reference, and what each bound reads."""
    app = app_of(long_mailbox)
    steps: dict[str, list[float]] = defaultdict(list)
    reference = Reference()
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        await pilot.press("l")
        await settle(pilot)
        with ui_thread_timed(monkeypatch) as timings:
            for _ in range(PASSES):
                for key, places in (("k", reversed(range(LONG - 1))), ("j", range(1, LONG))):
                    for place in places:
                        before = timings.total
                        await step(app, key, place)
                        steps[f"{key} to message {place}"].append(timings.total - before)
                        reference.run()  # Between steps: a load that comes and goes meets both.
    every = [(each, what) for what, times in steps.items() for each in times]
    spent = sorted(each for each, _ in every)
    median = statistics.median(spent)
    worst = sorted(every, reverse=True)[:5]
    slowest = ", ".join(f"{each * 1000:.1f} ms ({what})" for each, what in worst)
    middle, where = middles(steps)[0]
    pace = reference.pace
    read = (
        f"{reference.said()}, so the slowest step by its middle time reads as"
        f" {middle / pace * 1000:.1f} ms against {TARGET * 1000:g} and the median as"
        f" {median / pace * 1000:.1f} ms against {MEDIAN_TARGET * 1000:g}"
    )
    with capsys.disabled():
        print(
            f"\n  {len(every)} j and k steps through {LONG} messages, {PASSES} times, the UI"
            f" thread's time, {versions()}: median {median * 1000:.1f}"
            f" ms, 95th percentile {spent[round(len(spent) * 0.95) - 1] * 1000:.1f} ms,"
            f" slowest {slowest}; slowest by the middle of each step's {PASSES}: {said(steps)};"
            f" {read}"
        )
    bound, median_bound = reference.scaled(TARGET), reference.scaled(MEDIAN_TARGET)
    assert middle < bound, f"{where}: {said(steps)}; {read}"
    assert median < median_bound, f"median {median * 1000:.1f} ms; {read}"


async def move(app: MailArchiveApp, row: int) -> None:
    """Move the mouse, the scroll bar's thumb held, to a row of the bar, then wait until the
    app has nothing left to do: nothing to read, lay out, draw or put in place. The move goes to
    the screen as Pilot sends it, with none of Pilot's waits.

    Raises:
        AssertionError: If it never gets there.
    """
    bar = app.query_one(ReaderPane).vertical_scrollbar
    x, y = bar.region.x, bar.region.y + row
    app.mouse_position = Offset(x, y)
    app.screen._forward_event(
        events.MouseMove(
            widget=bar,
            x=x,
            y=y,
            delta_x=0,
            delta_y=0,
            button=1,
            shift=False,
            meta=False,
            ctrl=False,
            screen_x=x,
            screen_y=y,
        )
    )
    calm = 0
    for _ in range(10_000):
        await asyncio.sleep(0.002)
        calm = calm + 1 if app.settled and laid_out(app) else 0
        if calm == 3:  # Still so after two more looks: no event of the move's is still queued.
            return
    raise AssertionError(f"the move to row {row} never settled")


async def test_each_thumb_move_through_300_messages_takes_under_50_ms_in_two_of_three_passes(
    long_mailbox: Backends, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The scroll bar's thumb dragged a row at a time from the bottom of the bar to its top and
    back, three times: on a runner as fast as CI's typical one, every move, a row and the way it
    is reached from, takes under 50 ms of the UI thread's time by its middle time over the three
    passes (#439), #29's bound on one callback, all it sets off counted, and the median move
    under 29 ms (#273), both bounds scaled to the runner the bench runs on by the reference timed
    after each move (#202); and the view shows no more cards than #114 allows. The median, the
    95th percentile, the slowest moves and the slowest by their middle time are printed, with the
    reference, what each bound reads, and the slowest callbacks."""
    app = app_of(long_mailbox)
    moves: dict[str, list[float]] = defaultdict(list)
    reference = Reference()
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        bar = app.query_one(ReaderPane).vertical_scrollbar
        view = thread_view(app)
        last = bar.size.height - 1
        await pilot.mouse_down(bar, offset=(0, last))
        with ui_thread_timed(monkeypatch) as timings:
            for _ in range(PASSES):
                for way, rows in (("up", range(last - 1, -1, -1)), ("down", range(1, last + 1))):
                    for row in rows:
                        before = timings.total
                        await move(app, row)
                        moves[f"{way} to row {row}"].append(timings.total - before)
                        reference.run()  # Between moves: a load that comes and goes meets both.
                        assert len(view.cards) <= SHOWN_CARDS, row
        await pilot.mouse_up(bar, offset=(0, last))
    every = [(each, what) for what, times in moves.items() for each in times]
    spent = sorted(each for each, _ in every)
    median = statistics.median(spent)
    worst = sorted(every, reverse=True)[:5]
    slowest = ", ".join(f"{each * 1000:.1f} ms ({what})" for each, what in worst)
    middle, where = middles(moves)[0]
    pace = reference.pace
    read = (
        f"{reference.said()}, so the slowest move by its middle time reads as"
        f" {middle / pace * 1000:.1f} ms against {MOVE_TARGET * 1000:g} and the median as"
        f" {median / pace * 1000:.1f} ms against {MOVE_MEDIAN_TARGET * 1000:g}"
    )
    with capsys.disabled():
        print(
            f"\n  {len(every)} moves of the thumb through {LONG} messages, the UI thread's time,"
            f" {versions()}: median {median * 1000:.1f}"
            f" ms, 95th percentile {spent[round(len(spent) * 0.95) - 1] * 1000:.1f} ms,"
            f" slowest {slowest}; slowest by the middle of each move's {PASSES}: {said(moves)};"
            f" {read}; slowest callbacks: {timings.worst() or 'none over 10 ms'}"
        )
    bound, median_bound = reference.scaled(MOVE_TARGET), reference.scaled(MOVE_MEDIAN_TARGET)
    assert middle < bound, f"{where}: {said(moves)}; {read}"
    assert median < median_bound, f"median {median * 1000:.1f} ms; {read}"
