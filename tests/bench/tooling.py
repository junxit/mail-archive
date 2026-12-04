"""What the benchmarks share: the versions their numbers depend on, a run of Python in a
process of its own that is never left running (#166), and a reference to time beside a bench's
own work, so that its bound can move with the runner's load (#202).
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
from pathlib import Path
from typing import Any

import pytest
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
#: CPU time, by its median beside the j/k steps (#202): 1.11 and 1.14 ms on 2026-11-29 on the
#: two runners that ran the steps as main's typical bench jobs had (slowest steps of 37.7 and
#: 38.2 ms, against 34.8 to 39.7), and 1.71 to 1.76 ms on the slower runners that ran every
#: step about 1.3 to 1.5 times as long. A bench scales a bound set for the typical runner to the
#: one it runs on by how long the reference takes there (:meth:`Reference.scaled`).
TYPICAL_REFERENCE = 0.00114


def reference_work() -> None:
    """The reference's work: Textual makes the reference's text, wraps it at
    :data:`REFERENCE_WIDTH` and renders each line, as it does a card's text. None of the app's
    code is in it."""
    for line in Content.assemble(*REFERENCE_LINES).wrap(REFERENCE_WIDTH):
        line.render_segments()


@dataclass
class Reference:
    """A fixed piece of work, :func:`reference_work`, timed beside a bench's own in the same
    thread's CPU time (#202). A change to the app leaves it as it was, while a loaded runner
    slows it as it slows the app, so a bound relative to it moves with the runner's load but
    not with the app's code.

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


def versions() -> str:
    """Name the versions a bench's numbers depend on, for it to print beside them: Python's, and
    SQLite's, since a release of SQLite can change how it plans a query and how it locks.

    Returns:
        Such as ``"Python 3.15.2, SQLite 3.50.4"``.
    """
    return f"Python {platform.python_version()}, SQLite {sqlite3.sqlite_version}"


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
