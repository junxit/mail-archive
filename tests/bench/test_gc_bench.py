"""Benchmarks for the garbage collector's pauses on the UI thread (#115): a full collection
walks every object the collector tracks, and its pause falls in whatever callback the UI
thread is running.

- The UI thread's full collections at the start, with a 100-message conversation open, and
  once the list has moved on from it, #115's moments, take under :data:`TARGET`; once all of
  it has been read and the list has moved on again, they take at most :data:`READ_SHARE` of
  what the app took before #115. They are timed in a process of the app's own
  (:mod:`tests.bench.gc_pauses`), then again with the app as it was before #115, for the
  comparison, which is printed: by #115's moments, and by them all.
- Opening and leaving 50 conversations, after the first, grows memory by under 2 MiB, the
  list's scrolling bound (``tests/bench/test_list_bench.py``): what the app freezes at its
  start takes nothing from the mail with it.

CI's bench job runs them (``uv run pytest -m bench``).
"""

import asyncio
import gc
import json
import statistics
import sys
import tracemalloc
from pathlib import Path
from typing import Any

import pytest

from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.thread import ThreadView
from tests.bench import gc_pauses
from tests.bench.gc_pauses import LENGTH, app_of, conversation_rows, made_backends, made_server
from tests.tui.helpers import SIZE, settle

pytestmark = pytest.mark.bench

#: #115's moments: at the start, with the long conversation open, and once it is left.
TICKETS = ("start", "open", "left")

#: The longest a full collection may take at #115's moments, by the median of those timed
#: there, in the UI thread's own CPU time: when #115 added it, about 6 ms on an Apple Silicon
#: Mac and 7 ms on CI's runners, against 19 and 24 ms before.
TARGET = 0.015

#: The most of the app as it was before #115 that a full collection may take once the long
#: conversation has been read through, which makes the most cards, measured in the same job.
#:
#: A bound in milliseconds can't hold this moment. Over 30 bench jobs from 2026-11-18 to
#: 2026-11-24 the same measurement ran from 15.7 to 52.3 ms as CI's runners varied, and the
#: untuned app's from 31.2 to 88.5 ms: the tuned app on a slow runner costs more than the
#: untuned app on a fast one, so no number tells a regression from a loaded runner. Its share
#: of the untuned run does, because both runs meet the same runner: it ran from 0.24 to 0.64
#: over those jobs, and losing #115's freezing would put it near 1, since the collector would
#: walk the 80,000 objects the start freezes as well. 0.80 leaves room above the worst share
#: seen. The 35 ms bound this replaces, set when #143 was built, missed on three of those
#: jobs, at 36.3, 50.9 and 52.3 ms, one of them on main; and again on main on 2026-11-27, at
#: 37.5 ms against the untuned 57.6 ms of the same job, a share of 0.65, which is the failure
#: this replacement answers.
READ_SHARE = 0.80

#: How much memory may grow while 50 conversations open and close: the list's bound.
GROWTH_LIMIT = 2 * 1024 * 1024

#: The repository's root, where ``python -m tests...`` finds the tests' modules.
ROOT = Path(__file__).resolve().parents[2]


async def timed_apart(root: Path, *options: str) -> dict[str, Any]:
    """Run :mod:`tests.bench.gc_pauses` in a process of its own, in a new directory.

    Args:
        root: The directory to make; the mailbox goes in it.
        *options: The module's options, such as ``--untuned``.

    Returns:
        What it timed.
    """
    root.mkdir()
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.bench.gc_pauses",
        str(root),
        *options,
        cwd=ROOT,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(process.communicate(), timeout=600)
    assert process.returncode == 0, err.decode()
    return json.loads(out.decode().splitlines()[-1])


def longest(found: dict[str, Any], among: tuple[str, ...] | None = None) -> tuple[float, str]:
    """The moment whose full collections took longest, by their median, and that median.

    Args:
        found: What :mod:`tests.bench.gc_pauses` timed.
        among: The moments to look at; None for them all.
    """
    medians = {
        name: statistics.median(moment["runs"])
        for name, moment in found["moments"].items()
        if among is None or name in among
    }
    name = max(medians, key=lambda each: medians[each])
    return medians[name], name


async def test_the_ui_threads_full_collections_take_under_15_ms(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """At the start, with a 100-message conversation open, and once the list has moved on from
    it, a full collection on the UI thread takes under 15 ms; once the conversation has been
    read through, and the list has moved on again, it takes at most :data:`READ_SHARE` of what
    the app took before #115 on the same runner, since how long it takes at all depends on how
    loaded that runner is. What it took before #115, with nothing frozen, is printed beside
    them."""
    tuned = await timed_apart(tmp_path / "tuned")
    untuned = await timed_apart(tmp_path / "untuned", "--untuned")
    with capsys.disabled():
        print(f"\n  full collections on the UI thread, Python {tuned['python'].split()[0]}:")
        for title, found in (("as before #115", untuned), ("now", tuned)):
            print(f"    {title}:")
            for line in gc_pauses.summary(found):
                print(f"      {line}")
        for title, among in (("#115's moments", TICKETS), ("all the moments", None)):
            (now, at), (before, then) = longest(tuned, among), longest(untuned, among)
            print(
                f"    the longest by {title}: {now * 1000:.1f} ms ({at}), {before * 1000:.1f} ms"
                f" ({then}) before, {now / before:.2f} of it"
            )
    now, at = longest(tuned, TICKETS)
    assert now < TARGET, f"{now * 1000:.1f} ms {at}"
    now, at = longest(tuned)
    before, then = longest(untuned)
    assert now < before * READ_SHARE, (
        f"{now * 1000:.1f} ms {at}, {now / before:.2f} of the {before * 1000:.1f} ms"
        f" ({then}) before #115"
    )


async def test_memory_stays_flat_as_50_conversations_open_and_close(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The list's cursor moves down 52 conversations of 6 messages, each opened, all of it
    arrived, and then left for the next: once the first is left, the next 50 grow memory by
    under 2 MiB."""
    backends = made_backends(tmp_path / "mailbox", made_server())
    app = app_of(backends)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=60)
        messages = app.query_one(MessageList)
        view = app.query_one(ReaderPane).query_one(ThreadView)
        (long,) = conversation_rows(app, gc_pauses.LONG)
        others = range(long + 1, long + 1 + gc_pauses.OTHERS)  # Below it, newest first.

        async def visit(index: int) -> None:
            messages.move_to(index)
            await settle(pilot, seconds=60)
            row = messages.current
            assert row is not None and row.messages == LENGTH == len(view.rows)
            assert all(card.filled for card in view.cards)

        tracemalloc.start()  # Before the first, whose widgets and caches the next ones take.
        try:
            await visit(others[0])
            await visit(others[1])  # The first left.
            gc.collect()
            first, _ = tracemalloc.get_traced_memory()
            for index in others[2:]:  # Each opened, and the one before left: 50 of them.
                await visit(index)
            gc.collect()
            end, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    with capsys.disabled():
        print(
            f"\n  {len(others) - 2} conversations opened and left: {first / 1024:,.0f} KiB"
            f" traced after the first, {end / 1024:,.0f} KiB at the end"
            f" (peak {peak / 1024:,.0f} KiB)"
        )
    assert end - first < GROWTH_LIMIT
