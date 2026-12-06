"""What the benchmarks share: the versions their numbers depend on, a run of Python in a
process of its own that is never left running (#166), and a reference to time beside a bench's
own work, so that its bound can move with the runner's load (#202), which says so when a run
has releases of Textual or Rich other than those it was timed with (#273).
"""

import asyncio
import contextlib
import json
import platform
import sqlite3
import statistics
import sys
import time
from dataclasses import dataclass, field
from importlib.metadata import version
from pathlib import Path
from typing import Any

from textual.content import Content

#: The repository's root, where ``python -m tests...`` finds the tests' modules.
ROOT = Path(__file__).resolve().parents[2]

#: How long a bench's process of its own may run, in seconds, before it is killed.
TIMEOUT = 600.0

#: The reference's text: a made message's 24 lines, each styled, as a card's lines are.
REFERENCE_LINES = tuple(
    (
        f"Line {number} of the reference: the plans for the harbor, the orchard and the mill"
        " are to be settled before the end of the month, and the minutes sent round after.\n",
        "bold" if number % 3 == 0 else "dim",
    )
    for number in range(24)
)

#: The width the reference lays its text out at: about a card's, in the reader at 120 columns.
REFERENCE_WIDTH = 70

#: How long :func:`reference_work` takes on CI's typical runner, in seconds of the thread's own
#: CPU time, by its median beside the j/k steps: its median over the 84 bench jobs from #214's
#: merge to 2026-12-05 on the commonest kind of runner, whose tuned start collection takes about
#: 2.7 ms in the GC bench (1.07 to 1.29 ms; #202 set 1.14 from three of them). The mid-speed
#: runners, about 2 ms there, ran it in 1.17 ms by the median; the slow ones, about 2.4 ms, in
#: 1.73; the fastest, about 1.7 ms, in 0.93 (#273). A bench scales a bound set for the typical
#: runner to the one it runs on by how long the reference takes there (:meth:`Reference.scaled`).
TYPICAL_REFERENCE = 0.00110

#: The releases :data:`TYPICAL_REFERENCE` was timed with. The reference is their code, so a
#: release of either can make it faster or slower beside the app, and move every bound scaled
#: by it: a bench run with others says so beside the reference (:meth:`Reference.said`, #273).
TIMED_WITH = {"textual": "8.2.8", "rich": "15.0.0"}


def reference_work() -> None:
    """The reference's work: Textual makes the reference's text, wraps it at
    :data:`REFERENCE_WIDTH` and renders each line, as it does a card's text. None of the app's
    code is in it."""
    for line in Content.assemble(*REFERENCE_LINES).wrap(REFERENCE_WIDTH):
        line.render_segments()


def untimed_releases() -> list[str]:
    """The releases of Textual and Rich in this run that :data:`TYPICAL_REFERENCE` wasn't timed
    with (#273).

    Returns:
        Such as ``["Textual 8.3.0"]``; none on the releases it was timed with.
    """
    return [
        f"{name.title()} {version(name)}"
        for name, timed in TIMED_WITH.items()
        if version(name) != timed
    ]


@dataclass
class Reference:
    """A fixed piece of work, :func:`reference_work`, timed beside a bench's own in the same
    thread's CPU time (#202). A loaded runner slows it as it slows the app, and it runs none of
    the app's code, so a bound relative to it moves with the runner's load but not with the
    app's code. A regression in the app moves it far less than the app's own times, through
    what the app's work leaves the thread to run on: #214's probes, which laid out every card
    on each step or doubled every callback's time, raised it by up to 13% on a slow runner, and
    #273's by up to 5%, while each still failed a bound. A plain-Python reference moved more,
    by up to 27%, as it shares none of the code the app's work leaves warm (#273). It is
    Textual's and Rich's code, though, so a release of either can move it, and the bounds with
    it: a bench says so when it runs on releases other than those it was timed with
    (:meth:`said`, #273).

    Attributes:
        runs: How long each run took, in seconds of the thread's own CPU time.
    """

    runs: list[float] = field(default_factory=list, repr=False)

    def run(self) -> None:
        """Do the work once, and keep how long it took."""
        started = time.thread_time()
        reference_work()
        self.runs.append(time.thread_time() - started)

    @property
    def median(self) -> float:
        """The median of the runs so far, in seconds."""
        return statistics.median(self.runs)

    @property
    def pace(self) -> float:
        """How much slower than CI's typical runner this one ran the reference: the runs'
        median against :data:`TYPICAL_REFERENCE`, above 1 on a slower runner."""
        return self.median / TYPICAL_REFERENCE

    def scaled(self, bound: float) -> float:
        """A bound set for CI's typical runner, for this one: in proportion to :attr:`pace`.

        Args:
            bound: The bound on CI's typical runner, in seconds.

        Returns:
            The bound on this runner, in seconds.
        """
        return bound * self.pace

    def said(self) -> str:
        """Say what the reference took, for a bench to print beside its own numbers: its median
        and its pace, and any release of Textual or Rich in this run other than those it was
        timed with, which may have moved it, and every bound scaled by it (#273).

        Returns:
            Such as ``"the reference 1.12 ms beside them, 1.02 times CI's typical runner's"``.
        """
        said = (
            f"the reference {self.median * 1000:.2f} ms beside them, {self.pace:.2f} times CI's"
            " typical runner's"
        )
        if untimed := untimed_releases():
            timed = " and ".join(f"{name.title()} {each}" for name, each in TIMED_WITH.items())
            said += (
                f" (timed with {timed}, not this run's {' and '.join(untimed)}, which may have"
                " moved it, and the bounds with it)"
            )
        return said


def versions() -> str:
    """Name the versions a bench's numbers depend on, for it to print beside them: Python's;
    SQLite's, since a release of SQLite can change how it plans a query and how it locks; and
    Textual's and Rich's, which lay out and draw all that the app shows (#273).

    Returns:
        Such as ``"Python 3.15.2, SQLite 3.50.4, Textual 8.2.8, Rich 15.0.0"``.
    """
    return (
        f"Python {platform.python_version()}, SQLite {sqlite3.sqlite_version},"
        f" Textual {version('textual')}, Rich {version('rich')}"
    )


async def run_apart(*argv: str, timeout: float = TIMEOUT) -> dict[str, Any]:
    """Run Python in a process of its own, from the repository's root, and read what it printed.

    A process still running after ``timeout`` seconds is killed, and the bench fails saying so,
    with the end of what it wrote to stderr, so that none is left running on CI's runner; one
    left running when the bench stops for another reason, as on Ctrl-C, is killed too.

    Args:
        *argv: Python's arguments, such as ``"-m", "tests.bench.gc_pauses", ROOT``.
        timeout: How long it may run, in seconds.

    Returns:
        The last line it printed, read as JSON.
    """
    # Imported here: the GC bench's process of its own times the reference, and pytest's
    # 12,000 objects there would be walked by the collections of the app as before #115 (#274).
    import pytest

    process = await asyncio.create_subprocess_exec(
        sys.executable,
        *argv,
        cwd=ROOT,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    # One read of all it writes, which the timeout doesn't cancel: a read cancelled part way
    # loses what it has read, and the timeout's message the end of its stderr (#240).
    reading = asyncio.create_task(process.communicate())
    try:
        await asyncio.wait({reading}, timeout=timeout)
        if not reading.done():
            with contextlib.suppress(ProcessLookupError):  # It ended just now.
                process.kill()
            _, err = await reading
            pytest.fail(
                f"python {' '.join(argv)} was still running after {timeout:g} s, so it was"
                f" killed (pid {process.pid}); the end of its stderr:\n"
                f"{err.decode(errors='replace')[-2000:]}"
            )
        out, err = reading.result()
    finally:
        if process.returncode is None:  # The bench stopped for another reason.
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
        reading.cancel()  # Done by now, unless the bench stopped for another reason.
    assert process.returncode == 0, err.decode(errors="replace")
    return json.loads(out.decode().splitlines()[-1])
