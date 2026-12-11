"""TEMPORARY (#439): the lock bench's own test, run many times in CI's bench job right after the
lock bench, so that it meets the runner as the bench does. It prints what each run reads and
whether it passes, and asserts nothing. Reverted before the pull request is ready.

Each run copies the bench's mailbox afresh, flushes it to the disk, and runs the bench's test on
the copy, with the runner's I/O pressure over the run (``/proc/pressure/io``). Arms, in turn:

- ``bench``: the bench as it is, :data:`RUNS` times.
- ``transaction``: ``index_body()`` back in ``transaction()``, as before #113.
- ``onebatch``: the plan journals every item in one transaction, as before #241.
"""

import os
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from mail_archive.core import db as db_module
from mail_archive.core import search
from mail_archive.core.body_cache import BodyCache
from mail_archive.core.vault import open_vault
from tests.bench import test_locks_bench as bench
from tests.bench.test_locks_bench import Mailbox
from tests.bench.test_locks_bench import mailbox as mailbox  # The fixture.
from tests.bench.tooling import run_apart

pytestmark = pytest.mark.bench

#: Runs of the bench as it is.
RUNS = 25

#: Runs of each regression.
REGRESSION_RUNS = 3


def cpu_name() -> str:
    """The runner's CPU, as /proc/cpuinfo names it."""
    try:
        text = Path("/proc/cpuinfo").read_text()
    except OSError:
        return "?"
    for line in text.splitlines():
        if line.startswith("model name"):
            return line.split(":", 1)[1].strip()
    return "?"


def stalled_io() -> int:
    """The runner's total I/O stall time so far, in microseconds, or 0 where it isn't kept."""
    try:
        text = Path("/proc/pressure/io").read_text()
    except OSError:
        return 0
    for line in text.splitlines():
        if line.startswith("some"):
            return int(line.rsplit("total=", 1)[1])
    return 0


def fresh(source: Mailbox, into: Path) -> Mailbox:
    """A copy of the bench's mailbox, flushed to the disk."""
    shutil.copytree(source.root, into)
    os.sync()
    return Mailbox(
        into,
        open_vault(into / "vault"),
        BodyCache(into / "bodies"),
        source.archived,
        source.cached,
        source.synced,
        [],
    )


def one_batch(root: Path) -> Callable[..., Awaitable[dict]]:
    """``run_apart()`` for the bench's plan, with every item journaled in one transaction."""

    async def run(*argv: str, timeout: float) -> dict:
        code = (
            "import sys; import mail_archive.core.jobs as jobs; jobs.JOURNAL_BATCH = 10**7;"
            f" from tests.bench.planning import main; sys.exit(main([{str(root)!r}]))"
        )
        return await run_apart("-c", code, timeout=timeout)

    return run


async def test_locks_probe(
    mailbox: Mailbox, tmp_path_factory: pytest.TempPathFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    """Run the bench's test in each arm, and print whether each run passes."""
    with capsys.disabled():
        print(f"\n  probe lock: {os.cpu_count()} CPUs, {cpu_name()}")
    previous: Path | None = None
    arms = ["bench"] * RUNS + ["transaction"] * REGRESSION_RUNS + ["onebatch"] * REGRESSION_RUNS
    for number, arm in enumerate(arms):
        if previous is not None:
            shutil.rmtree(previous, ignore_errors=True)
        box = fresh(mailbox, tmp_path_factory.mktemp(f"locks-probe-{number}") / "box")
        previous = box.root
        before = stalled_io()
        with pytest.MonkeyPatch.context() as patch:
            if arm == "transaction":
                patch.setattr(search, "cache_transaction", db_module.transaction)
            elif arm == "onebatch":
                patch.setattr(bench, "run_apart", one_batch(box.root))
            try:
                await bench.test_an_opened_messages_indexing_never_waits_for_an_archive_plan(
                    box, capsys
                )
                said = "passes"
            except AssertionError as error:
                said = f"fails: {' '.join(str(error).split())[:300]}"
        with capsys.disabled():
            print(
                f"  probe lock {arm} {number}: {said}; I/O stalled"
                f" {(stalled_io() - before) / 1000:.0f} ms"
            )
