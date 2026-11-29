"""TEMPORARY (#202): regression probes for the j/k step bench, run in CI's bench job beside it,
so that each meets the same runner as the bench. They print what the bounds read and assert
nothing. Removed before the pull request is ready.

- ``mark``: each step's marks redraw with ``layout=True``, as before #133.
- ``cards``: each step also asks every card shown to lay itself out again.
- ``double``: every callback the UI thread runs costs twice its CPU time.
"""

import asyncio
import statistics
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

from mail_archive.backends import Backends
from mail_archive.tui.widgets.thread import MessageCard, ThreadView
from tests.bench.test_thread_bench import MEDIAN_TARGET, TARGET, step
from tests.bench.test_thread_bench import long_mailbox as long_mailbox  # The fixture.
from tests.bench.tooling import Reference
from tests.tui.helpers import SIZE, settle
from tests.tui.test_conversations import app_of
from tests.tui.test_long_conversations import LONG, conversation_at, opened, ui_thread_timed

pytestmark = pytest.mark.bench


def reflowing_mark(self: MessageCard, current: bool) -> None:
    """``mark()`` as before #133: the line drawn again with a layout."""
    if current != self.current:
        self.current = current
        self._redraw_line(layout=True)


def every_card(original: Callable[..., Any]) -> Callable[..., Any]:
    """``step()``, then every card shown asked to lay itself out again."""

    def stepped(self: ThreadView, delta: int) -> MessageCard | None:
        card = original(self, delta)
        for each in self.cards:
            each.refresh(layout=True)
        return card

    return stepped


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


@pytest.mark.parametrize("probe", ["mark", "cards", "double"])
async def test_probe(
    probe: str,
    long_mailbox: Backends,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Walk as the bench does, with a regression, and print what the bounds read."""
    app = app_of(long_mailbox)
    steps: list[tuple[float, str]] = []
    reference = Reference()
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await opened(pilot, conversation_at(app, LONG))
        await pilot.press("l")
        await settle(pilot)
        if probe == "mark":
            monkeypatch.setattr(MessageCard, "mark", reflowing_mark)
        elif probe == "cards":
            monkeypatch.setattr(ThreadView, "step", every_card(ThreadView.step))
        else:
            monkeypatch.setattr(asyncio.events.Handle, "_run", doubled(asyncio.events.Handle._run))
        with ui_thread_timed(monkeypatch) as timings:
            for key, places in (("k", reversed(range(LONG - 1))), ("j", range(1, LONG))):
                for place in places:
                    before = timings.total
                    await step(app, key, place)
                    steps.append((timings.total - before, f"{key} to message {place}"))
                    reference.run()
    spent = sorted(each for each, _ in steps)
    median = statistics.median(spent)
    slowest = spent[-1]
    pace = reference.pace
    with capsys.disabled():
        print(
            f"\n  probe {probe}: median {median * 1000:.1f} ms, 95th percentile"
            f" {spent[round(len(spent) * 0.95) - 1] * 1000:.1f} ms, slowest"
            f" {slowest * 1000:.1f} ms; the reference {reference.median * 1000:.2f} ms, pace"
            f" {pace:.2f}: the slowest reads as {slowest / pace * 1000:.1f} ms against"
            f" {TARGET * 1000:g}, the median as {median / pace * 1000:.1f} ms against"
            f" {MEDIAN_TARGET * 1000:g}; fails:"
            f" {slowest >= reference.scaled(TARGET) or median >= reference.scaled(MEDIAN_TARGET)}"
        )
