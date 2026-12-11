"""TEMPORARY (#439): the lock bench's indexing, timed part by part, run many times in CI's bench
job right after the lock bench, so that it meets the runner as the bench does. It prints what it
finds and asserts nothing. Reverted before the pull request is ready.

Each run copies the bench's mailbox afresh, flushes it to the disk, and runs the bench's plan in a
process of its own beside an opener, as the bench does, each open's indexing timed part by part:
the parse (``read_document()``), the wait for ``cache.db``'s write lock (``cache_transaction()``'s
``BEGIN`` and its write that changes nothing), the write (``_store_body()``), and the ``COMMIT``;
with the thread's CPU time, context switches and blocks written over the indexing, whether its
commit checkpointed ``cache.db``'s log (``cache.db``'s mtime moved), and the log's size. The
runner's I/O and CPU pressure (``/proc/pressure``) over each run is printed with it.

Arms, in turn:

- ``plain``: as the bench.
- ``nockpt``: the opener's automatic checkpoint off (``PRAGMA wal_autocheckpoint = 0``).

Then the bench's own test, on a fresh copy each, as it is and with each regression it is for:

- ``bench``: as it is.
- ``transaction``: ``index_body()`` back in ``transaction()``, as before #113.
- ``onebatch``: the plan journals every item in one transaction, as before #241.
"""

import asyncio
import os
import resource
import shutil
import statistics
import threading
import time
from collections.abc import Awaitable, Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import pytest

from mail_archive.core import db as db_module
from mail_archive.core import search
from mail_archive.core.body_cache import BodyCache
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.listing import SERVER, VAULT
from mail_archive.core.mime import read_document, render
from mail_archive.core.opening import Origin, locate, open_message
from mail_archive.core.search import BodyText
from mail_archive.core.state import attach_vault
from mail_archive.core.vault import open_vault
from tests.bench import test_locks_bench as bench
from tests.bench.planning import now
from tests.bench.test_locks_bench import PLAN_TIMEOUT, Mailbox
from tests.bench.test_locks_bench import mailbox as mailbox  # The fixture.
from tests.bench.tooling import run_apart

pytestmark = pytest.mark.bench

#: Runs of each arm, in turn.
RUNS = 30

#: Runs of the bench's own test, in each of its arms.
BENCH_RUNS = 3

#: Indexings over this, in seconds, are printed one by one.
SLOW = 0.030

#: The thread's own usage on Linux; the process's elsewhere, for a run on a Mac.
THREAD = getattr(resource, "RUSAGE_THREAD", resource.RUSAGE_SELF)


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


@dataclass(frozen=True)
class Indexing:
    """One indexing, its moments by :func:`now`, and what the thread did over it."""

    began: int
    read: int
    parsed: int
    locked: int
    written: int
    committing: int
    committed: int
    cpu: float
    voluntary: int
    involuntary: int
    written_blocks: int
    checkpointed: bool
    wal_before: int
    wal_after: int

    @property
    def seconds(self) -> float:
        return (self.committed - self.read) / 1e9

    def parts(self) -> str:
        return (
            f"parse {(self.parsed - self.read) / 1e6:.1f} + lock"
            f" {(self.locked - self.parsed) / 1e6:.1f} + write"
            f" {(self.written - self.locked) / 1e6:.1f} + commit"
            f" {(self.committed - self.written) / 1e6:.1f} ms; cpu {self.cpu * 1000:.1f} ms,"
            f" switches {self.voluntary}/{self.involuntary}, blocks out {self.written_blocks},"
            f" checkpoint {'yes' if self.checkpointed else 'no'}, log"
            f" {self.wal_before // 1024}->{self.wal_after // 1024} KiB"
        )


def size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return -1


def mtime(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except FileNotFoundError:
        return -1


def pressure() -> dict[str, int]:
    """The runner's total stall times so far, in microseconds, by resource."""
    totals = {}
    for kind in ("io", "cpu", "memory"):
        try:
            text = Path(f"/proc/pressure/{kind}").read_text()
        except OSError:
            continue
        for line in text.splitlines():
            if line.startswith("some"):
                totals[kind] = int(line.rsplit("total=", 1)[1])
    return totals


def probed_open_until(
    stop: threading.Event, box: Mailbox, arm: str
) -> tuple[list[Indexing], list[tuple[int, int, int]]]:
    """Open mail as the bench's opener does, timing each indexing part by part."""
    indexings: list[Indexing] = []
    opens: list[tuple[int, int, int]] = []
    rows = [(VAULT, Origin.VAULT, box.archived), (SERVER, Origin.CACHE, box.cached)]
    db_file = box.root / CACHE_FILE
    wal_file = box.root / f"{CACHE_FILE}-wal"
    with closing(connect(db_file, CACHE)) as cache:
        if arm == "nockpt":
            cache.execute("PRAGMA wal_autocheckpoint = 0")
        with attach_vault(cache, box.vault):
            rounds = 0
            while not stop.is_set():
                for kind, origin, ids in rows:
                    began = now()
                    where = locate(cache, kind, ids[rounds % len(ids)])
                    looked_up = now()
                    assert where is not None
                    opened = open_message(
                        where, maildir=box.vault.maildir, bodies=box.bodies, fetch=None
                    )
                    render(opened.raw)
                    read = now()
                    assert opened.origin is origin
                    if where.indexed or where.key is None:
                        opens.append((began, looked_up, now()))
                        continue
                    usage = resource.getrusage(THREAD)
                    cpu = time.thread_time()
                    document = read_document(opened.raw)
                    parsed = now()
                    cache.execute("BEGIN")
                    cache.execute("DELETE FROM main.ui_state WHERE false")
                    locked = now()
                    search._store_body(
                        cache, where.account, where.key, document, BodyText.HTML, int(time.time())
                    )
                    written = now()
                    db_before, wal_before = mtime(db_file), size(wal_file)
                    committing = now()
                    cache.execute("COMMIT")
                    committed = now()
                    spent = time.thread_time() - cpu
                    after = resource.getrusage(THREAD)
                    indexings.append(
                        Indexing(
                            began,
                            read,
                            parsed,
                            locked,
                            written,
                            committing,
                            committed,
                            spent,
                            after.ru_nvcsw - usage.ru_nvcsw,
                            after.ru_nivcsw - usage.ru_nivcsw,
                            after.ru_oublock - usage.ru_oublock,
                            mtime(db_file) != db_before,
                            wal_before,
                            size(wal_file),
                        )
                    )
                    opens.append((began, looked_up, committed))
                rounds += 1
                time.sleep(0.001)
    return indexings, opens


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


def plan_argv(arm: str, root: Path) -> tuple[str, ...]:
    """The plan's Python arguments: as the bench's, or, for ``onebatch``, every item journaled
    in one transaction, as before #241."""
    if arm != "onebatch":
        return ("-m", "tests.bench.planning", str(root))
    code = (
        "import sys; import mail_archive.core.jobs as jobs; jobs.JOURNAL_BATCH = 10**7;"
        f" from tests.bench.planning import main; sys.exit(main([{str(root)!r}]))"
    )
    return ("-c", code)


def one_batch(root: Path) -> Callable[..., Awaitable[dict]]:
    """``run_apart()`` for the bench's plan, with every item journaled in one transaction."""

    async def run(*argv: str, timeout: float) -> dict:
        return await run_apart(*plan_argv("onebatch", root), timeout=timeout)

    return run


def spread(runs: list[float]) -> str:
    if not runs:
        return "none"
    ordered = sorted(runs)
    return (
        f"n {len(runs)}, median {statistics.median(runs) * 1000:.2f}, p95"
        f" {ordered[round(len(ordered) * 0.95) - 1] * 1000:.2f}, max {max(runs) * 1000:.2f} ms"
    )


async def test_locks_probe(
    mailbox: Mailbox, tmp_path_factory: pytest.TempPathFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    """Run the arms in turn, and print what each indexing did."""
    with capsys.disabled():
        print(f"\n  probe lock: {os.cpu_count()} CPUs, {cpu_name()}")
    every: dict[str, list[Indexing]] = {"plain": [], "nockpt": [], "onebatch": []}
    slow_runs: dict[str, int] = {"plain": 0, "nockpt": 0, "onebatch": 0}
    previous: Path | None = None
    arms = [("plain", "nockpt")[number % 2] for number in range(RUNS * 2)] + ["onebatch"] * 4
    for number, arm in enumerate(arms):
        if previous is not None:
            shutil.rmtree(previous, ignore_errors=True)
        box = fresh(mailbox, tmp_path_factory.mktemp(f"locks-probe-{number}") / "box")
        previous = box.root
        before = pressure()
        stop = threading.Event()
        opening = asyncio.create_task(asyncio.to_thread(probed_open_until, stop, box, arm))
        try:
            plan = await run_apart(*plan_argv(arm, box.root), timeout=PLAN_TIMEOUT)
        finally:
            stop.set()
            indexings, opens = await opening
        after = pressure()
        began, ended = plan["began"], plan["ended"]
        commits = [(committing, end) for _, committing, end in plan["held"]]
        during = [each for each in indexings if each.read < ended and each.committed > began]
        timed = [(start, up) for start, up, end in opens if start < ended and end > began]
        lookups = [(up - start) / 1e9 for start, up in timed]
        every[arm] += during
        checkpoints = [each for each in during if each.checkpointed]
        longest = max(during, key=lambda each: each.seconds) if during else None
        stalls = ", ".join(
            f"{kind} {(after[kind] - before.get(kind, 0)) / 1000:.0f} ms" for kind in after
        )
        if longest is not None and longest.seconds > 0.1:
            slow_runs[arm] += 1
        with capsys.disabled():
            print(
                f"  probe lock {arm} {number}: {len(during)} indexed,"
                f" {spread([each.seconds for each in during])};"
                f" longest: {longest.parts() if longest else '-'}; {len(checkpoints)} checkpoints:"
                f" {[round(each.seconds * 1000, 1) for each in checkpoints]}; lookups"
                f" {spread(lookups)}; plan {(ended - began) / 1e9:.2f} s in {len(commits)},"
                f" commits max {max((e - c) / 1e6 for c, e in commits):.0f} ms; stalls: {stalls}"
            )
            for each in during:
                if each.seconds > SLOW or each.checkpointed:
                    overlapping = [
                        round((e - c) / 1e6, 1)
                        for c, e in commits
                        if c < each.committed and e > each.read
                    ]
                    print(
                        f"    {arm} {number} indexing {each.seconds * 1000:.1f} ms:"
                        f" {each.parts()}; plan commits over it {overlapping}"
                    )
            for start, up in timed:
                if up - start > SLOW * 1e9:
                    inside = sum(
                        max(0, min(up, end) - max(start, committing)) for committing, end in commits
                    )
                    holds = [
                        (round((c - s) / 1e6), round((e - c) / 1e6))
                        for s, c, e in plan["held"]
                        if s < up and e > start
                    ]
                    print(
                        f"    {arm} {number} lookup {(up - start) / 1e6:.1f} ms: inside the plan's"
                        f" commits {inside / 1e6:.1f} ms, outside {(up - start - inside) / 1e6:.1f}"
                        f" ms; the plan's transactions over it, held then committing: {holds}"
                    )
    with capsys.disabled():
        for arm, runs in every.items():
            plain = [each.seconds for each in runs if not each.checkpointed]
            checked = [each.seconds for each in runs if each.checkpointed]
            commits_no = [
                (each.committed - each.written) / 1e9 for each in runs if not each.checkpointed
            ]
            commits_ck = [
                (each.committed - each.written) / 1e9 for each in runs if each.checkpointed
            ]
            parse = [(each.parsed - each.read) / 1e9 for each in runs]
            lock = [(each.locked - each.parsed) / 1e9 for each in runs]
            write = [(each.written - each.locked) / 1e9 for each in runs]
            over_50 = sum(1 for each in runs if each.seconds > 0.05)
            over_100 = sum(1 for each in runs if each.seconds > 0.1)
            print(
                f"  probe lock summary {arm}: runs {arms.count(arm)}, runs with an indexing over"
                f" 100 ms {slow_runs[arm]}; indexings over 50 ms {over_50}, over 100 ms"
                f" {over_100}; without a checkpoint {spread(plain)}; with one {spread(checked)};"
                f" commits without {spread(commits_no)}; commits with {spread(commits_ck)};"
                f" parse {spread(parse)}; lock {spread(lock)}; write {spread(write)}"
            )
    for arm in ("bench", "transaction", "onebatch"):
        for number in range(BENCH_RUNS):
            if previous is not None:
                shutil.rmtree(previous, ignore_errors=True)
            box = fresh(mailbox, tmp_path_factory.mktemp(f"locks-probe-{arm}-{number}") / "box")
            previous = box.root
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
                    said = f"fails: {str(error).splitlines()[0][:200]}"
            with capsys.disabled():
                print(f"  probe lock bench arm {arm} {number}: {said}")
