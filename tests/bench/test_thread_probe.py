"""TEMPORARY (#273): regression probes for the thread benches, run in CI's bench job beside them,
so that each meets the same runner as the benches. They print what the bounds read and assert
nothing. Reverted before the pull request is ready.

Each walk times a candidate reference right after each step or move, in turn: #214's plain
Python, the same three times over, and the bench's own, Textual's wrap and render of the
reference's text, so that they can be compared on each kind of runner, each met as the bench
meets its own.

Steps, in one app, a walk each, k from the newest message to the first and j back, as the bench:

- ``none``: as the bench walks.
- ``cards``: each step also asks every card shown to lay itself out again (#214's probe).
- ``double``: every callback the UI thread runs costs twice its CPU time (#214's probe).

Moves of the thumb, in one app, a walk each, three times to the bar's top and back, as the bench:

- ``none``: as the bench drags.
- ``cards``: every move past the cards shown lays out all 21 cards afresh, as each did before
  ``ThreadView.around()`` kept the cards it shares (af55353).
- ``hold``: one move of the 210, the 105th, holds the UI thread 60 ms more.
- ``double``: every callback the UI thread runs costs twice its CPU time.
"""

import asyncio
import statistics
import threading
import time
import traceback
from collections.abc import Callable
from typing import Any

import pytest

from mail_archive.backends import Backends
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.thread import MessageCard, ThreadView
from tests.bench.test_thread_bench import MEDIAN_TARGET, MOVE_MEDIAN_TARGET, TARGET, move, step
from tests.bench.test_thread_bench import long_mailbox as long_mailbox  # The fixture.
from tests.bench.tooling import (
    REFERENCE_LINES,
    REFERENCE_WIDTH,
    TYPICAL_REFERENCE,
    reference_work,
)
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

#: The plain-Python candidate's median on CI's typical runner, about 0.35 of the bench's
#: reference's there (c284f8a's probes).
PLAIN_TYPICAL = 0.000385

#: How long the hold probe holds the UI thread, in seconds, and in which move.
HOLD, HELD_MOVE = 0.060, 104


def plain_work() -> None:
    """#214's plain-Python candidate: the reference's words placed on lines of its width, three
    times over, and the lines sorted."""
    lines: list[list[tuple[str, int]]] = []
    for text, _ in REFERENCE_LINES * 3:
        line: list[tuple[str, int]] = []
        used = 0
        for word in text.split():
            if used + len(word) > REFERENCE_WIDTH:
                lines.append(line)
                line, used = [], 0
            line.append((word, used))
            used += len(word) + 1
        lines.append(line)
    sorted((len(each), str(each[:2])) for each in lines)


def long_work() -> None:
    """The plain candidate's work three times over: about as long as the bench's reference."""
    for _ in range(3):
        plain_work()


#: The candidate references, each timed right after a step or move in turn, as the bench times
#: its own: what the step leaves the thread to run on meets each the same way.
CANDIDATES: tuple[tuple[str, Callable[[], None]], ...] = (
    ("plain", plain_work),
    ("long", long_work),
    ("textual", reference_work),
)


class Both:
    """The candidate references, one timed after each step or move, in turn."""

    def __init__(self) -> None:
        self.runs: dict[str, list[float]] = {name: [] for name, _ in CANDIDATES}

    def run(self) -> None:
        name, work = CANDIDATES[sum(len(each) for each in self.runs.values()) % len(CANDIDATES)]
        started = time.thread_time()
        work()
        self.runs[name].append(time.thread_time() - started)

    def median(self, name: str) -> float:
        return statistics.median(self.runs[name])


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


def said(
    title: str, spent: list[tuple[float, str]], both: Both, bound: float, median_bound: float
) -> str:
    """What a walk's figures read, against the bounds, by each reference."""
    times = sorted(each for each, _ in spent)
    median = statistics.median(times)
    worst = sorted(spent, reverse=True)[:5]
    plain, long, textual = both.median("plain"), both.median("long"), both.median("textual")
    parts = [
        f"probe {title}: {len(spent)}, median {median * 1000:.1f} ms, 95th percentile"
        f" {times[round(len(times) * 0.95) - 1] * 1000:.1f} ms, slowest "
        + ", ".join(f"{each * 1000:.1f} ms ({what})" for each, what in worst)
        + f"; references: plain {plain * 1000:.3f} ms, long {long * 1000:.3f} ms, textual"
        f" {textual * 1000:.3f} ms, plain/textual {plain / textual:.4f}, long/textual"
        f" {long / textual:.4f}"
    ]
    for name, pace in (
        ("plain", plain / PLAIN_TYPICAL),
        ("long", long / (3 * PLAIN_TYPICAL)),
        ("textual", textual / TYPICAL_REFERENCE),
    ):
        fails = worst[1][0] >= bound * pace or median >= median_bound * pace
        parts.append(
            f"{name} pace {pace:.3f}: slowest {worst[0][0] / pace * 1000:.1f}, second"
            f" {worst[1][0] / pace * 1000:.1f} against {bound * 1000:g}, median"
            f" {median / pace * 1000:.1f} against {median_bound * 1000:g}; fails: {fails}"
        )
    return "; ".join(parts)


async def test_step_probes(long_mailbox: Backends, capsys: pytest.CaptureFixture[str]) -> None:
    """Walk as the step bench does, with each regression in turn, and print what the bounds
    read."""
    app = app_of(long_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        await pilot.press("l")
        await settle(pilot)
        for probe in ("none", "cards", "double"):
            started = time.monotonic()
            steps: list[tuple[float, str]] = []
            both = Both()
            try:
                with pytest.MonkeyPatch.context() as patch:
                    if probe == "cards":
                        patch.setattr(ThreadView, "step", every_card(ThreadView.step))
                    elif probe == "double":
                        patch.setattr(
                            asyncio.events.Handle, "_run", doubled(asyncio.events.Handle._run)
                        )
                    with ui_thread_timed(patch) as timings:
                        for key, places in (
                            ("k", reversed(range(LONG - 1))),
                            ("j", range(1, LONG)),
                        ):
                            for place in places:
                                before = timings.total
                                await step(app, key, place)
                                steps.append((timings.total - before, f"{key} to message {place}"))
                                both.run()
                line = said(f"steps {probe}", steps, both, TARGET, MEDIAN_TARGET)
            except Exception:  # noqa: BLE001 - a probe says what went wrong and goes on.
                line = f"probe steps {probe} broke: {traceback.format_exc()[-1500:]}"
            await settle(pilot)
            with capsys.disabled():
                print(f"\n  {line}; took {time.monotonic() - started:.1f} s")


async def drag(
    app: MailArchiveApp, pilot: Any, patch: pytest.MonkeyPatch, both: Both, hold: bool
) -> list[tuple[float, str]]:
    """Drag the thumb as the drag bench does; with ``hold``, one move holds the UI thread."""
    moves: list[tuple[float, str]] = []
    bar = app.query_one(ReaderPane).vertical_scrollbar
    last = bar.size.height - 1
    await pilot.mouse_down(bar, offset=(0, last))
    with ui_thread_timed(patch) as timings:
        for _ in range(3):
            for row in [*range(last - 1, -1, -1), *range(1, last + 1)]:
                before = timings.total
                if hold and len(moves) == HELD_MOVE:
                    asyncio.get_running_loop().call_soon(held)
                await move(app, row)
                moves.append((timings.total - before, f"to row {row}"))
                both.run()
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
        for probe in ("none", "cards", "hold", "double"):
            started = time.monotonic()
            both = Both()
            try:
                with pytest.MonkeyPatch.context() as patch:
                    if probe == "cards":
                        patch.setattr(ThreadView, "around", all_afresh)
                    elif probe == "double":
                        patch.setattr(
                            asyncio.events.Handle, "_run", doubled(asyncio.events.Handle._run)
                        )
                    moves = await drag(app, pilot, patch, both, hold=probe == "hold")
                line = said(f"moves {probe}", moves, both, SLOWEST, MOVE_MEDIAN_TARGET)
                line += f"; cards shown at the end {len(view.cards)}"
            except Exception:  # noqa: BLE001 - a probe says what went wrong and goes on.
                line = f"probe moves {probe} broke: {traceback.format_exc()[-1500:]}"
            await settle(pilot)
            with capsys.disabled():
                print(f"\n  {line}; took {time.monotonic() - started:.1f} s")
