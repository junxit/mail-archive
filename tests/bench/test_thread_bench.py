"""Benchmarks for moving through a long conversation in the thread view: on a runner as fast as
CI's typical one, every ``j`` and ``k`` step through 300 messages (#133) but the slowest takes
under 50 ms of the UI thread's time, #29's bound on one callback, all that the step sets off
counted, and the median step under 8 ms; and every move of the scroll bar's thumb dragged
through the 300 messages (#134) but the slowest takes under 50 ms too, and the median move under
30 ms (#273). One step or move may take longer, as a spike of the runner's own can make one:
a bound on the slowest move failed a bench job that a single move took past it (#273).

On another runner the bounds are scaled by how long a reference takes there, timed after each
step and each move (#202): plain Python wrapping a made message's text, with none of the app's
code in it, nor Textual's or Rich's (:class:`tests.bench.tooling.Reference`). A loaded runner
slows the reference as it slows the steps, and a regression in the app slows the steps far more
than the reference.

The mailbox is #114's (:mod:`tests.tui.test_long_conversations`): on the fake server, a note on
its own, newest, and conversations of 300 and 100 messages, each reply quoting the one before
it and ending with a signature. The reader opens the conversation of 300, every body arrives,
and ``k`` steps from its newest message to its first, then ``j`` back, one step at a time.

A step's time is the UI thread's own CPU time in the app's callbacks from the key until the app
has done all the step set off: the key's handler, the frame's layout and drawing, scrolling to
the card, and the cards shown and hidden around it. Garbage collection is held off while it is
timed, as #29's test holds it; #115's benchmark times the collector's pauses. The wait between
steps is the test's own, with no Pilot in it: Pilot's waits post to every widget on the screen,
whose callbacks would count as the app's.

A move of the thumb is timed the same way, from the mouse's move, sent as Pilot sends it but
with none of Pilot's waits, until the app has done all it set off: most moves take the view
further than the cards shown, so they lay out a window of cards afresh.

CI's bench job runs them (``uv run pytest -m bench``).
"""

import asyncio
import statistics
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

#: The longest a step but the slowest may take of the UI thread's time on a runner as fast as
#: CI's typical one: #29's bound on one callback. On another it is scaled by how long the
#: reference takes there beside the steps (:meth:`~tests.bench.tooling.Reference.scaled`, #202).
#: The drag bench bounds its moves but the slowest by #29's bound too
#: (:data:`~tests.tui.test_long_conversations.SLOWEST`).
#:
#: As 50 ms on every runner it failed 10 of 47 bench jobs on 2026-11-28 and 29, at 50.5 to
#: 56.8 ms: CI's slower runners ran every step 1.3 to 1.5 times as long as the others. They run
#: the reference about 1.5 times as long too, so scaled, the slowest step reads as 35 to 39 ms
#: on either kind of runner (51.9 to 56.8 ms unscaled on the slower ones). A regression that
#: doubles every step reads as 66 to 73 ms. PROVISIONAL (#273): the second slowest.
TARGET = 0.050

#: The longest the median step may take on such a runner, scaled the same way (#202).
#:
#: The slowest steps already lay out every card shown, so a step that lays all of them out, as
#: each did before #133, leaves the slowest as they were: the bound on them can't see it. It
#: raises the median 1.8 to 2.0 times, which reads as 8.8 to 10.6 ms, on CI's slower runners
#: and on an Apple Silicon Mac. Unchanged, the median reads as 6.2 to 6.8 ms on the typical
#: runners and 5.3 to 5.8 ms on the slower ones, which run the reference relatively slower than
#: a plain step. PROVISIONAL (#273).
MEDIAN_TARGET = 0.008

#: The longest the median move of the thumb may take on such a runner, scaled the same way
#: (#273). PROVISIONAL.
MOVE_MEDIAN_TARGET = 0.030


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


async def test_j_and_k_steps_through_300_messages_have_one_over_50_ms_at_most_scaled_to_its_runner(
    long_mailbox: Backends, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``k`` from the newest of the 300 messages to the first, then ``j`` back: on a runner as
    fast as CI's typical one, every step but the slowest takes under 50 ms of the UI thread's
    time (#273) and the median step under 8 ms, both bounds scaled to the runner the bench runs
    on by the reference timed after each step (#202). The median, the 95th percentile and the
    slowest steps are printed, with the reference, what the slowest step reads, and what each
    bound reads."""
    app = app_of(long_mailbox)
    steps: list[tuple[float, str]] = []
    reference = Reference()
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        await pilot.press("l")
        await settle(pilot)
        with ui_thread_timed(monkeypatch) as timings:
            for key, places in (("k", reversed(range(LONG - 1))), ("j", range(1, LONG))):
                for place in places:
                    before = timings.total
                    await step(app, key, place)
                    steps.append((timings.total - before, f"{key} to message {place}"))
                    reference.run()  # Between steps: a load that comes and goes meets both.
    spent = sorted(each for each, _ in steps)
    median = statistics.median(spent)
    worst = sorted(steps, reverse=True)[:5]
    said = ", ".join(f"{each * 1000:.1f} ms ({what})" for each, what in worst)
    pace = reference.pace
    read = (
        f"the reference {reference.median * 1000:.2f} ms beside them, {pace:.2f} times CI's"
        f" typical runner's, so the slowest step reads as {worst[0][0] / pace * 1000:.1f} ms,"
        f" the second slowest as {worst[1][0] / pace * 1000:.1f} ms against {TARGET * 1000:g}"
        f" and the median as {median / pace * 1000:.1f} ms against {MEDIAN_TARGET * 1000:g}"
    )
    with capsys.disabled():
        print(
            f"\n  {len(steps)} j and k steps through {LONG} messages, the UI thread's time,"
            f" {versions()}: median {median * 1000:.1f}"
            f" ms, 95th percentile {spent[round(len(spent) * 0.95) - 1] * 1000:.1f} ms,"
            f" slowest {said}; {read}"
        )
    bound, median_bound = reference.scaled(TARGET), reference.scaled(MEDIAN_TARGET)
    assert worst[1][0] < bound, f"{said}; {read}"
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


async def test_thumb_moves_through_300_messages_have_one_over_50_ms_at_most_scaled_to_its_runner(
    long_mailbox: Backends, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The scroll bar's thumb dragged a row at a time from the bottom of the bar to its top and
    back, three times: on a runner as fast as CI's typical one, every move but the slowest takes
    under 50 ms of the UI thread's time, #29's bound on one callback, all it sets off counted,
    and the median move under 30 ms (#273), both bounds scaled to the runner the bench runs on
    by the reference timed after each move (#202); and the view shows no more cards than #114
    allows. The median, the 95th percentile and the slowest moves are printed, with the
    reference, what the slowest move reads, what each bound reads, and the slowest callbacks."""
    app = app_of(long_mailbox)
    moves: list[tuple[float, str]] = []
    reference = Reference()
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        bar = app.query_one(ReaderPane).vertical_scrollbar
        view = thread_view(app)
        last = bar.size.height - 1
        await pilot.mouse_down(bar, offset=(0, last))
        with ui_thread_timed(monkeypatch) as timings:
            for _ in range(3):
                for row in [*range(last - 1, -1, -1), *range(1, last + 1)]:
                    before = timings.total
                    await move(app, row)
                    moves.append((timings.total - before, f"to row {row}"))
                    reference.run()  # Between moves: a load that comes and goes meets both.
                    assert len(view.cards) <= SHOWN_CARDS, row
        await pilot.mouse_up(bar, offset=(0, last))
    spent = sorted(each for each, _ in moves)
    median = statistics.median(spent)
    worst = sorted(moves, reverse=True)[:5]
    said = ", ".join(f"{each * 1000:.1f} ms ({what})" for each, what in worst)
    pace = reference.pace
    read = (
        f"the reference {reference.median * 1000:.2f} ms beside them, {pace:.2f} times CI's"
        f" typical runner's, so the slowest move reads as {worst[0][0] / pace * 1000:.1f} ms,"
        f" the second slowest as {worst[1][0] / pace * 1000:.1f} ms against {SLOWEST * 1000:g}"
        f" and the median as {median / pace * 1000:.1f} ms against"
        f" {MOVE_MEDIAN_TARGET * 1000:g}"
    )
    with capsys.disabled():
        print(
            f"\n  {len(moves)} moves of the thumb through {LONG} messages, the UI thread's time,"
            f" {versions()}: median {median * 1000:.1f}"
            f" ms, 95th percentile {spent[round(len(spent) * 0.95) - 1] * 1000:.1f} ms,"
            f" slowest {said}; {read}; slowest callbacks: {timings.worst() or 'none over 10 ms'}"
        )
    bound, median_bound = reference.scaled(SLOWEST), reference.scaled(MOVE_MEDIAN_TARGET)
    assert worst[1][0] < bound, f"{said}; {read}"
    assert median < median_bound, f"median {median * 1000:.1f} ms; {read}"
