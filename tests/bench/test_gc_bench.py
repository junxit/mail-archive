"""Benchmarks for the garbage collector's pauses on the UI thread (#115): a full collection
walks every object the collector tracks, and its pause falls in whatever callback the UI
thread is running.

- The UI thread's full collections at the start, with a 100-message conversation open, and
  once the list has moved on from it, #115's moments, take at most :data:`SHARE` of what the
  app took there before #115; once all of it has been read and the list has moved on again,
  at most :data:`READ_SHARE` of what it took before #115 at any moment. They are timed in a
  process of the app's own (:mod:`tests.bench.gc_pauses`), then again with the app as it was
  before #115, on the same runner, for the comparison, which is printed: by #115's moments,
  and by them all, each with its bound.
- What they walk, which no runner's speed or load moves (#274): at #115's moments at most
  :data:`MOST_OBJECTS` objects, and at every moment at most :data:`OBJECTS_SHARE` of what the
  app as before #115 walks at the same moment. Each process runs for :data:`PROCESS_TIMEOUT` at
  most, and times the reference the thread benches scale their bounds by beside the
  collections; what the longest collection reads scaled by it is printed, but bounds nothing.
- Opening and leaving 50 conversations, after the first, grows memory by under 2 MiB, the
  list's scrolling bound (``tests/bench/test_list_bench.py``): what the app freezes at its
  start takes nothing from the mail with it.

CI's bench job runs them (``uv run pytest -m bench``).
"""

import contextlib
import gc
import platform
import statistics
import time
import tracemalloc
from pathlib import Path
from typing import Any

import pytest

from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.thread import ThreadView
from tests.bench import gc_pauses
from tests.bench.gc_pauses import LENGTH, app_of, conversation_rows, made_backends, made_server
from tests.bench.tooling import run_apart, versions
from tests.tui.helpers import SIZE, settle

pytestmark = pytest.mark.bench

#: #115's moments: at the start, with the long conversation open, and once it is left.
TICKETS = ("start", "open", "left")

#: The most of the app as it was before #115 that a full collection may take at #115's moments,
#: by the longest median of each, measured in the same job (#240).
#:
#: A bound in milliseconds can't hold these moments either. Over 163 bench jobs from
#: 2026-11-24 to 2026-12-03 the measure ran from 4.7 to 23.0 ms, and the 15 ms bound this
#: replaces failed four of them, at 15.7 to 23.0 ms, on loaded runners, where the untuned app
#: took 1.3 to 1.8 times as long as on others of their kind. The share held: 0.28 to 0.35 on
#: those four, and 0.09 to 0.59 over all 163, set by the kind of runner more than by its load
#: (0.09 to 0.23 on the fastest, 0.21 to 0.59 on the typical ones). Losing #115's freeze puts
#: it at about 1, since the app then walks what the untuned one does: 0.97 and 1.05 on a
#: typical CI runner, 0.99 to 1.19 on a Mac. 0.75 is 1.27 times the most seen, and a lost
#: freeze about 1.33 times 0.75.
SHARE = 0.75

#: The most of the app as it was before #115 that a full collection may take once the long
#: conversation has been read through, which fills the most cards, measured in the same job.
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

#: The most objects a full collection may walk at #115's moments (#274): a count that no
#: runner's speed or load moves, as they move a collection's time.
#:
#: Over the 276 bench jobs from #214's merge to 2026-12-06, on every kind of runner, the most
#: was always once the long conversation was left: 123,419 to 128,322 objects in the 136 since
#: #296 made the cards fewer widgets, and up to 138,531 before. A lost freeze walks what the app
#: as before #115 walks, 203,547 to 212,856 there since #296: 1.4 times this. A walk that grows
#: by 17,000 objects there, 1.13 times the most seen, fails it, where :data:`SHARE` needs it 3.5
#: times as long on a typical runner. What moves the counts is the app, Python's releases and
#: Textual's: a change to any of them that walks more on purpose sets this again, from the most
#: its bench jobs print, at about 1.13 times it, with the jobs' figures beside it.
MOST_OBJECTS = 145_000

#: The most of the objects the app as before #115 walks at a moment that a full collection may
#: walk at the same moment, at every moment, measured in the same job (#274). The start's freeze
#: sets aside about 85,000 objects that the app as before #115 walks at every moment.
#:
#: Over the same 276 bench jobs it read 0.36 to 0.38 at the start, 0.59 to 0.64 at #115's other
#: moments, and 0.56 to 0.71 once the long conversation had been read through, where how many
#: objects stay alive moves with how the reading went, in both runs. A lost freeze puts it at
#: about 1 at every moment, where READ_SHARE's time has the least room. 0.80 is 1.13 times the
#: most seen. A release that grows both runs alike leaves it where it was, as it leaves the
#: shares of time: :data:`MOST_OBJECTS` sees that, at #115's moments.
OBJECTS_SHARE = 0.80

#: How long each of the bench's processes of its own may run, in seconds, before it is killed
#: and the bench fails saying so (:func:`~tests.bench.tooling.run_apart`). The two took 5.3 to
#: 12.9 s together in the same 276 bench jobs, the most on slow runners, whose bench jobs ran
#: up to 1,135 s of their 20 minutes. One that hangs fails the bench within half a minute, so
#: that what run_apart() says still prints before the job's limit, rather than after
#: run_apart()'s 600 s (#274).
PROCESS_TIMEOUT = 30.0

#: How much memory may grow while 50 conversations open and close: the list's bound.
GROWTH_LIMIT = 2 * 1024 * 1024


async def timed_apart(root: Path, *options: str) -> dict[str, Any]:
    """Run :mod:`tests.bench.gc_pauses` in a process of its own, in a new directory. If it is
    still running after :data:`PROCESS_TIMEOUT`, it is killed, and the bench fails saying so
    (:func:`~tests.bench.tooling.run_apart`).

    Args:
        root: The directory to make; the mailbox goes in it.
        *options: The module's options, such as ``--untuned``.

    Returns:
        What it timed, with how long its process ran, in seconds, as ``"ran"``.
    """
    root.mkdir()
    started = time.monotonic()
    found = await run_apart(
        "-m", "tests.bench.gc_pauses", str(root), *options, timeout=PROCESS_TIMEOUT
    )
    found["ran"] = time.monotonic() - started
    return found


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


def most_objects(found: dict[str, Any]) -> tuple[int, str]:
    """The one of #115's moments whose full collections walked the most objects, and how many.

    Args:
        found: What :mod:`tests.bench.gc_pauses` timed.
    """
    counts = {name: found["moments"][name]["objects"] for name in TICKETS}
    name = max(counts, key=lambda each: counts[each])
    return counts[name], name


def most_share(tuned: dict[str, Any], untuned: dict[str, Any]) -> tuple[float, str]:
    """The moment whose full collections walked the most of what the app as before #115 walked
    at the same moment, and that share.

    Args:
        tuned: What :mod:`tests.bench.gc_pauses` timed of the app.
        untuned: What it timed of the app as before #115.
    """
    shares = {
        name: moment["objects"] / untuned["moments"][name]["objects"]
        for name, moment in tuned["moments"].items()
    }
    name = max(shares, key=lambda each: shares[each])
    return shares[name], name


def walks(tuned: dict[str, Any], untuned: dict[str, Any]) -> list[tuple[str, bool]]:
    """What the bounds on the objects a collection walks read, :data:`MOST_OBJECTS` and
    :data:`OBJECTS_SHARE`, said as the bench prints them, and whether each held (#274).

    Args:
        tuned: What :mod:`tests.bench.gc_pauses` timed of the app.
        untuned: What it timed of the app as before #115.
    """
    (most, at), (before, then) = most_objects(tuned), most_objects(untuned)
    share, where = most_share(tuned, untuned)
    return [
        (
            f"the most objects walked by #115's moments: {most:,} ({at}), {before:,} ({then})"
            f" before, against {MOST_OBJECTS:,}",
            most < MOST_OBJECTS,
        ),
        (
            f"the most objects walked by their share of what the same moment walked before:"
            f" {share:.2f} ({where}: {tuned['moments'][where]['objects']:,} of"
            f" {untuned['moments'][where]['objects']:,}), against {OBJECTS_SHARE:.2f}",
            share < OBJECTS_SHARE,
        ),
    ]


async def test_the_ui_threads_full_collections_take_and_walk_a_share_of_what_the_untuned_app_did(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """At the start, with a 100-message conversation open, and once the list has moved on from
    it, a full collection on the UI thread takes at most :data:`SHARE` of what the app took
    there before #115; once the conversation has been read through, and the list has moved on
    again, at most :data:`READ_SHARE` of what it took before #115 at any moment. Both are
    measured on the same runner, since how long a collection takes at all depends on what
    runner it is and how loaded. What it took before #115, with nothing frozen, is printed
    beside them, with the share each bound reads.

    What a collection walks, no runner moves (#274): at #115's moments at most
    :data:`MOST_OBJECTS` objects, and at every moment at most :data:`OBJECTS_SHARE` of what
    the app as before #115 walked there. Each process says how long it ran, and the reference
    timed beside its collections, with what the longest reads scaled by it."""
    tuned = await timed_apart(tmp_path / "tuned")
    untuned = await timed_apart(tmp_path / "untuned", "--untuned")
    bounds = {"#115's moments": (TICKETS, SHARE), "all the moments": (None, READ_SHARE)}
    walked = walks(tuned, untuned)
    with capsys.disabled():
        print(f"\n  full collections on the UI thread, {versions()}:")
        for title, found in (("as before #115", untuned), ("now", tuned)):
            print(f"    {title}:")
            for line in gc_pauses.summary(found):
                print(f"      {line}")
            pace = gc_pauses.reference_of(found).pace
            reads = ", ".join(
                f"by {each} as {longest(found, among)[0] / pace * 1000:.1f} ms"
                for each, (among, _) in bounds.items()
            )
            print(
                f"      its process ran {found['ran']:.1f} s of the {PROCESS_TIMEOUT:g} it may;"
                f" scaled by the reference, the longest reads {reads}"
            )
        for title, (among, bound) in bounds.items():
            (now, at), (before, then) = longest(tuned, among), longest(untuned, among)
            print(
                f"    the longest by {title}: {now * 1000:.1f} ms ({at}), {before * 1000:.1f} ms"
                f" ({then}) before, {now / before:.2f} of it, against {bound:.2f}"
            )
        for line, _ in walked:
            print(f"    {line}")
    for among, bound in bounds.values():
        (now, at), (before, then) = longest(tuned, among), longest(untuned, among)
        assert now < before * bound, (
            f"{now * 1000:.1f} ms {at}, {now / before:.2f} of the {before * 1000:.1f} ms"
            f" ({then}) before #115, against {bound:.2f}"
        )
    for line, held in walked:
        assert held, line


#: TEMPORARY, for #274's evidence, reverted before its pull request is merged: the app with
#: gc.freeze() made a no-op, in a process of its own, as gc_pauses runs it (#248's probe).
LOST_FREEZE = (
    "import gc, sys; gc.freeze = lambda: None; from tests.bench import gc_pauses;"
    " sys.exit(gc_pauses.main(sys.argv[1:]))"
)


def cpu() -> str:
    """TEMPORARY (#274): the runner's CPU, to tell CI's kinds of runner apart."""
    with contextlib.suppress(OSError):
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.partition(":")[2].strip()
    return platform.machine()


async def test_probe_what_a_lost_freeze_reads(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """TEMPORARY (#274): what the bounds read with the start's freeze lost, twice: the app
    without gc.freeze() in the tuned run's place, then the untuned app, as the bench runs
    them."""
    for pair in range(2):
        (tmp_path / f"lost{pair}").mkdir()
        started = time.monotonic()
        lost = await run_apart(
            "-c", LOST_FREEZE, str(tmp_path / f"lost{pair}"), timeout=PROCESS_TIMEOUT
        )
        lost["ran"] = time.monotonic() - started
        untuned = await timed_apart(tmp_path / f"untuned{pair}", "--untuned")
        with capsys.disabled():
            print(f"\n  probe {pair}, the start's freeze lost, on {cpu()}:")
            for title, found in (("as before #115", untuned), ("lost", lost)):
                pace = gc_pauses.reference_of(found).pace
                print(f"    probe {pair}, {title}, ran {found['ran']:.1f} s:")
                for line in gc_pauses.summary(found):
                    print(f"      probe {pair}, {line}")
                for each, among in (("#115's moments", TICKETS), ("all the moments", None)):
                    print(
                        f"      probe {pair}, scaled, the longest by {each} reads as"
                        f" {longest(found, among)[0] / pace * 1000:.1f} ms"
                    )
            for each, among, bound in (
                ("#115's moments", TICKETS, SHARE),
                ("all the moments", None, READ_SHARE),
                ("the read-through moments", ("read", "read, left"), READ_SHARE),
            ):
                (now, at), (before, then) = longest(lost, among), longest(untuned, among)
                print(
                    f"    probe {pair}, the longest by {each}: {now * 1000:.1f} ms ({at}),"
                    f" {before * 1000:.1f} ms ({then}) before, {now / before:.2f} of it,"
                    f" against {bound:.2f}"
                )
            for line, held in walks(lost, untuned):
                print(f"    probe {pair}, {line} ({'held' if held else 'failed'})")
            shares = ", ".join(
                f"{name} {moment['objects'] / untuned['moments'][name]['objects']:.3f}"
                for name, moment in lost["moments"].items()
            )
            print(
                f"    probe {pair}, the objects' share at each moment: {shares},"
                f" against {OBJECTS_SHARE:.2f}"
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
