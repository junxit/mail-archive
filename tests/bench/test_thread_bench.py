"""A benchmark for stepping through a long conversation in the thread view (#133): each ``j`` and
``k`` step through 300 messages takes under 50 ms of the UI thread's time, #29's bound on one
callback, all that the step sets off counted.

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

CI's bench job runs it (``uv run pytest -m bench``).
"""

import asyncio
import statistics
from collections.abc import Iterator
from pathlib import Path

import pytest

from mail_archive.backends import Backends
from mail_archive.tui.app import MailArchiveApp
from tests.bench.tooling import versions
from tests.tui.helpers import SIZE, laid_out, settle
from tests.tui.test_conversations import app_of, made_backends
from tests.tui.test_long_conversations import (
    LONG,
    conversation_at,
    long_server,
    opened,
    scrolled_to,
    thread_view,
    ui_thread_timed,
)

pytestmark = pytest.mark.bench

#: The longest a step may take of the UI thread's time: #29's bound on one callback.
TARGET = 0.050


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


async def test_each_j_and_k_step_through_a_300_message_conversation_takes_under_50_ms(
    long_mailbox: Backends, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``k`` from the newest of the 300 messages to the first, then ``j`` back, each step takes
    under 50 ms of the UI thread's time; the median, the 95th percentile and the slowest steps
    are printed."""
    app = app_of(long_mailbox)
    steps: list[tuple[float, str]] = []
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
    spent = sorted(each for each, _ in steps)
    worst = sorted(steps, reverse=True)[:5]
    said = ", ".join(f"{each * 1000:.1f} ms ({what})" for each, what in worst)
    with capsys.disabled():
        print(
            f"\n  {len(steps)} j and k steps through {LONG} messages, the UI thread's time,"
            f" {versions()}: median {statistics.median(spent) * 1000:.1f}"
            f" ms, 95th percentile {spent[round(len(spent) * 0.95) - 1] * 1000:.1f} ms,"
            f" slowest {said}"
        )
    assert worst[0][0] < TARGET, said
