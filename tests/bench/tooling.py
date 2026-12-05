"""What the benchmarks share: the versions their numbers depend on, a run of Python in a
process of its own that is never left running (#166), and a reference to time beside a bench's
own work, so that its bound can move with the runner's load (#202): plain Python, which no
release of Textual or Rich can change (#273).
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

import pytest

#: The repository's root, where ``python -m tests...`` finds the tests' modules.
ROOT = Path(__file__).resolve().parents[2]

#: How long a bench's process of its own may run, in seconds, before it is killed.
TIMEOUT = 600.0

#: The reference's text: a made message's 24 lines, as a card's text is.
REFERENCE_LINES = tuple(
    f"Line {number} of the reference: the plans for the harbor, the orchard and the mill"
    " are to be settled before the end of the month, and the minutes sent round after.\n"
    for number in range(24)
)

#: The width the reference lays its text out at: about a card's, in the reader at 120 columns.
REFERENCE_WIDTH = 70

#: How long :func:`reference_work` takes on CI's typical runner, in seconds of the thread's own
#: CPU time, by its median beside the j/k steps, with Python 3.15.2 (#273). PROVISIONAL: set
#: from CI's bench jobs.
TYPICAL_REFERENCE = 0.00040


def reference_work() -> None:
    """The reference's work, in plain Python: the reference's text wrapped at
    :data:`REFERENCE_WIDTH` three times over, each word placed on its line, and the lines then
    sorted by what they hold (#273). It imports nothing, so neither a change to the app nor a
    release of Textual or Rich can change how long it takes."""
    lines: list[list[tuple[str, int]]] = []
    for text in REFERENCE_LINES * 3:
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


@dataclass
class Reference:
    """A fixed piece of work, :func:`reference_work`, timed beside a bench's own in the same
    thread's CPU time (#202). A loaded runner slows it as it slows the app, while it runs none
    of the app's code, nor Textual's or Rich's (#273), so a bound relative to it moves with the
    runner's load but not with the app's code or their releases. A regression in the app can
    still slow it a little, through what the bench's own work leaves the thread to run on:
    #214's probes, which laid out every card on each step or doubled every callback's time,
    raised #202's reference by up to 13%, though both still failed the bounds.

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
