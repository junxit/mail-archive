"""TEMPORARY (#439): probes for the thread benches' bounds, run in CI's bench job beside them, so
that each meets the same runner as the benches. They print what each candidate bound reads and
assert nothing. Reverted before the pull request is ready.

Each walk is the bench's, :data:`PASSES` times through, in its own app session, with the
bench's reference timed after each step or move, and reads, scaled by that reference: the
median; the second slowest step or move (the bound before #439); the third slowest (#439's
option a); and the slowest by its middle time over the passes (option b, the bench's now).

Steps, in one app, a walk each:

- ``none``: as the bench walks; every step's times are printed too.
- ``busy``: two steps of each pass, the same two each time, hold the UI thread :data:`HOLD`
  more of its CPU time, in a callback of their own.
- ``cards``: each step also asks every card shown to lay itself out again (#214's probe).
- ``double``: every callback the UI thread runs costs twice its CPU time (#214's probe).

Moves of the thumb, in one app, a walk each:

- ``none``: as the bench drags; every move's times are printed too.
- ``busy``: two moves of each pass, the same two each time, hold the UI thread :data:`HOLD`
  more.
- ``cards``: every move past the cards shown lays out all 21 cards afresh, as each did before
  ``ThreadView.around()`` kept the cards it shares (af55353, #273's probe).
- ``double``: every callback the UI thread runs costs twice its CPU time (#273's probe).
"""

import asyncio
import json
import statistics
import threading
import time
import traceback
from collections import defaultdict
from collections.abc import Callable
from typing import Any

import pytest

from mail_archive.backends import Backends
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.thread import MessageCard, ThreadView
from tests.bench.test_thread_bench import (
    MEDIAN_TARGET,
    MOVE_MEDIAN_TARGET,
    PASSES,
    TARGET,
    middles,
    move,
    step,
)
from tests.bench.test_thread_bench import long_mailbox as long_mailbox  # The fixture.
from tests.bench.tooling import Reference
from tests.tui.helpers import SIZE, settle
from tests.tui.test_conversations import app_of
from tests.tui.test_long_conversations import (
    LONG,
    SLOWEST,
    conversation_at,
    opened,
    thread_view,
    ui_thread_timed,
)

pytestmark = pytest.mark.bench

#: How long the busy probe holds the UI thread at each of its steps or moves, in seconds.
HOLD = 0.060

#: The steps and moves the busy probe holds, the same in each pass.
HELD_STEPS = frozenset({"k to message 150", "j to message 200"})
HELD_MOVES = frozenset({"up to row 20", "down to row 10"})


def every_card(original: Callable[..., Any]) -> Callable[..., Any]:
    """``ThreadView.step()``, then every card shown asked to lay itself out again (#214)."""

    def stepped(self: ThreadView, delta: int) -> MessageCard | None:
        card = original(self, delta)
        for each in self.cards:
            each.refresh(layout=True)
        return card

    return stepped


def all_afresh(self: ThreadView, place: int) -> None:
    """``ThreadView.around()`` as before it kept the cards it shares: all 21 laid out afresh."""
    self.show(self.rows, self.current, near=place)


def doubled(original: Callable[[asyncio.Handle], None]) -> Callable[[asyncio.Handle], None]:
    """``Handle._run``, each callback on the main thread followed by as much CPU time again."""

    def run(handle: asyncio.Handle) -> None:
        if threading.current_thread() is not threading.main_thread():
            return original(handle)
        started = time.thread_time()
        try:
            return original(handle)
        finally:
            until = time.thread_time() + (time.thread_time() - started)
            while time.thread_time() < until:
                pass

    return run


def held() -> None:
    """Hold the UI thread for :data:`HOLD` of its CPU time."""
    until = time.thread_time() + HOLD
    while time.thread_time() < until:
        pass


def read(
    title: str,
    timed: dict[str, list[float]],
    reference: Reference,
    bound: float,
    median_bound: float,
) -> str:
    """What a walk's figures read against each candidate bound, scaled by its reference."""
    every = sorted(((each, what) for what, times in timed.items() for each in times), reverse=True)
    median = statistics.median(each for each, _ in every)
    pace = reference.pace
    middle, where = middles(timed)[0]
    second, third = every[1][0] / pace, every[2][0] / pace
    return (
        f"probe {title}: {len(every)}, pace {pace:.3f} (reference {reference.median * 1000:.3f}"
        f" ms); median {median / pace * 1000:.1f} against {median_bound * 1000:g}"
        f" (fails {median >= reference.scaled(median_bound)}); second slowest"
        f" {second * 1000:.1f} ({every[1][1]}), third {third * 1000:.1f} ({every[2][1]}),"
        f" slowest middle {middle / pace * 1000:.1f} ({where}) against {bound * 1000:g}"
        f" (fails: second {second >= bound}, third {third >= bound}, middle"
        f" {middle / pace >= bound}); slowest"
        f" {[(round(each * 1000, 1), what) for each, what in every[:6]]}; slowest middles"
        f" {[(round(each * 1000, 1), what) for each, what in middles(timed)[:6]]}"
    )


def dump(title: str, timed: dict[str, list[float]]) -> str:
    """Every step's or move's times, in ms, for the pull request's figures."""
    return f"probe {title} times: " + json.dumps(
        {what: [round(each * 1000, 2) for each in times] for what, times in timed.items()},
        separators=(",", ":"),
    )


async def test_step_probes(long_mailbox: Backends, capsys: pytest.CaptureFixture[str]) -> None:
    """Walk as the step bench does, with each regression in turn, and print what the bounds
    read."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        await pilot.press("l")
        await settle(pilot)
        for probe in ("none", "busy", "cards", "double"):
            started = time.monotonic()
            steps: dict[str, list[float]] = defaultdict(list)
            reference = Reference()
            lines = []
            try:
                with pytest.MonkeyPatch.context() as patch:
                    if probe == "cards":
                        patch.setattr(ThreadView, "step", every_card(ThreadView.step))
                    elif probe == "double":
                        patch.setattr(
                            asyncio.events.Handle, "_run", doubled(asyncio.events.Handle._run)
                        )
                    with ui_thread_timed(patch) as timings:
                        for _ in range(PASSES):
                            for key, places in (
                                ("k", reversed(range(LONG - 1))),
                                ("j", range(1, LONG)),
                            ):
                                for place in places:
                                    what = f"{key} to message {place}"
                                    before = timings.total
                                    if probe == "busy" and what in HELD_STEPS:
                                        asyncio.get_running_loop().call_soon(held)
                                    await step(app, key, place)
                                    steps[what].append(timings.total - before)
                                    reference.run()
                lines.append(read(f"steps {probe}", steps, reference, TARGET, MEDIAN_TARGET))
                if probe == "none":
                    lines.append(dump(f"steps {probe}", steps))
            except Exception:  # noqa: BLE001 - a probe says what went wrong and goes on.
                lines.append(f"probe steps {probe} broke: {traceback.format_exc()[-1500:]}")
            await settle(pilot)
            with capsys.disabled():
                for line in lines:
                    print(f"\n  {line}; took {time.monotonic() - started:.1f} s")


async def drag(
    app: MailArchiveApp, pilot: Any, patch: pytest.MonkeyPatch, reference: Reference, busy: bool
) -> dict[str, list[float]]:
    """Drag the thumb as the drag bench does; with ``busy``, two moves of each pass hold the UI
    thread."""
    moves: dict[str, list[float]] = defaultdict(list)
    bar = app.query_one(ReaderPane).vertical_scrollbar
    last = bar.size.height - 1
    await pilot.mouse_down(bar, offset=(0, last))
    with ui_thread_timed(patch) as timings:
        for _ in range(PASSES):
            for way, rows in (("up", range(last - 1, -1, -1)), ("down", range(1, last + 1))):
                for row in rows:
                    what = f"{way} to row {row}"
                    before = timings.total
                    if busy and what in HELD_MOVES:
                        asyncio.get_running_loop().call_soon(held)
                    await move(app, row)
                    moves[what].append(timings.total - before)
                    reference.run()
    await pilot.mouse_up(bar, offset=(0, last))
    return moves


async def test_drag_probes(long_mailbox: Backends, capsys: pytest.CaptureFixture[str]) -> None:
    """Drag as the drag bench does, with each regression in turn, and print what the bounds
    read."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        view = thread_view(app)
        for probe in ("none", "busy", "cards", "double"):
            started = time.monotonic()
            reference = Reference()
            lines = []
            try:
                with pytest.MonkeyPatch.context() as patch:
                    if probe == "cards":
                        patch.setattr(ThreadView, "around", all_afresh)
                    elif probe == "double":
                        patch.setattr(
                            asyncio.events.Handle, "_run", doubled(asyncio.events.Handle._run)
                        )
                    moves = await drag(app, pilot, patch, reference, busy=probe == "busy")
                lines.append(
                    read(f"moves {probe}", moves, reference, SLOWEST, MOVE_MEDIAN_TARGET)
                    + f"; cards shown at the end {len(view.cards)}"
                )
                if probe == "none":
                    lines.append(dump(f"moves {probe}", moves))
            except Exception:  # noqa: BLE001 - a probe says what went wrong and goes on.
                lines.append(f"probe moves {probe} broke: {traceback.format_exc()[-1500:]}")
            await settle(pilot)
            with capsys.disabled():
                for line in lines:
                    print(f"\n  {line}; took {time.monotonic() - started:.1f} s")
