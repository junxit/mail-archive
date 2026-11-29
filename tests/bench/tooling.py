"""What the benchmarks share: the versions their numbers depend on, and a run of Python in a
process of its own that is never left running (#166).
"""

import asyncio
import contextlib
import json
import platform
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

#: The repository's root, where ``python -m tests...`` finds the tests' modules.
ROOT = Path(__file__).resolve().parents[2]

#: How long a bench's process of its own may run, in seconds, before it is killed.
TIMEOUT = 600.0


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
    so that none is left running on CI's runner; one left running when the bench stops for
    another reason, as on Ctrl-C, is killed too.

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
    try:
        out, err = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):  # It ended just now.
            process.kill()
        _, err = await process.communicate()
        pytest.fail(
            f"python {' '.join(argv)} was still running after {timeout:g} s, so it was killed"
            f" (pid {process.pid}); the end of its stderr:\n"
            f"{err.decode(errors='replace')[-2000:]}"
        )
    finally:
        if process.returncode is None:  # The bench stopped for another reason.
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    assert process.returncode == 0, err.decode(errors="replace")
    return json.loads(out.decode().splitlines()[-1])
