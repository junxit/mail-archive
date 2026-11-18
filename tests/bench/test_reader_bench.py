"""A benchmark for the reader (#8): an archived or cached message opens in under 100 ms while a
5,000-message archive job runs.

CI's bench job runs it (``uv run pytest -m bench``). The mail is the generator's, on a plain
IMAP fake server, synced into a header cache. Some of it is archived first, and some fetched
into the On Demand cache, as the reader would have; then an archive job of 5,000 more messages
starts through core, on a thread of its own with its own session and ``vault.db`` connection,
as the TUI's archive will run (#29). While it runs, messages are opened as the reader opens
them: found on a connection to the cache with ``vault.db`` attached, as the TUI's data thread
does, then read from the vault file or the cache and laid out, and the first time, indexed for
search on that connection, as the data thread indexes what the reader opens (#113). Each open
is timed, from the lookup to the laid-out and indexed message: the next one's lookup waits
behind that indexing on the data thread.
"""

import statistics
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest

from mail_archive.core.body_cache import BodyCache
from mail_archive.core.db import CACHE, connect
from mail_archive.core.jobs import ArchiveResult, run_archive, start_archive
from mail_archive.core.listing import SERVER, VAULT
from mail_archive.core.mime import render
from mail_archive.core.opening import Foreground, Origin, index_opened, locate, open_message
from mail_archive.core.state import VAULT_SCHEMA, attach_vault
from mail_archive.core.vault import open_vault
from mail_archive.demo.generator import AccountShape
from tests.archiving import ACCOUNT, archive, generated_server, sync

pytestmark = pytest.mark.bench

#: The criterion's bound on one open.
TARGET = 0.100

#: The archive job's size, and what is archived and cached before it.
JOB = 5_000
ARCHIVED = 300
CACHED = 100


def p95(runs: list[float]) -> float:
    """The 95th percentile of some timings."""
    ordered = sorted(runs)
    return ordered[round(len(ordered) * 0.95) - 1]


def test_an_archived_or_cached_message_opens_in_under_100_ms_while_an_archive_runs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Opens of archived and of cached mail, while the job writes the vault, each take under
    100 ms at p95 and at the median; the slowest is reported."""
    server, _ = generated_server(AccountShape.IMAP, seed=8, size=7_000)
    vault = open_vault(tmp_path / "vault", create=True)
    bodies = BodyCache(tmp_path / "bodies")
    with closing(connect(tmp_path / "cache.db", CACHE)) as cache, closing(vault.open_db()) as db:
        sync(server, cache)
        ids = [
            row_id
            for (row_id,) in cache.execute(
                "SELECT s.id FROM server_messages s JOIN folders f ON f.id = s.folder_id "
                "WHERE s.present = 1 AND f.special_use IS NOT '\\Trash' "
                "AND f.special_use IS NOT '\\Junk' ORDER BY s.id"
            )
        ]
        assert len(ids) >= JOB + ARCHIVED + CACHED
        archive(server, cache, vault, db, select={"ids": ids[:ARCHIVED]})
        foreground = Foreground(lambda account: server.connect())
        with attach_vault(cache, vault):
            for row_id in ids[ARCHIVED : ARCHIVED + CACHED]:
                where = locate(cache, SERVER, row_id)
                assert where is not None
                opened = open_message(
                    where, maildir=vault.maildir, bodies=bodies, fetch=foreground.fetch
                )
                assert opened.origin is Origin.SERVER
        foreground.close()
        plan = start_archive(vault, db, cache, ACCOUNT, ids=ids[ARCHIVED + CACHED :][:JOB])
        assert plan.job is not None and plan.pending == JOB
    results: list[ArchiveResult] = []

    def run() -> None:
        with closing(vault.open_db()) as job_db, server.connect() as session:
            results.append(run_archive(session, vault, job_db, plan))

    timings: dict[str, list[float]] = {"archived": [], "cached": []}
    job = threading.Thread(target=run, name="archive-job")
    with closing(connect(tmp_path / "cache.db", CACHE)) as cache, attach_vault(cache, vault):
        archived = [
            (VAULT, row_id)
            for (row_id,) in cache.execute(
                f"SELECT id FROM {VAULT_SCHEMA}.messages ORDER BY id"  # noqa: S608 - a constant
            )
        ]
        cached = [(SERVER, row_id) for row_id in ids[ARCHIVED : ARCHIVED + CACHED]]
        assert len(archived) == ARCHIVED
        job.start()
        rounds = 0
        while job.is_alive():
            for name, rows in (("archived", archived), ("cached", cached)):
                kind, row_id = rows[rounds % len(rows)]
                start = time.perf_counter()
                where = locate(cache, kind, row_id)
                assert where is not None
                opened = open_message(where, maildir=vault.maildir, bodies=bodies, fetch=None)
                render(opened.raw)
                index_opened(cache, where, opened.raw)  # Only the first open of each indexes.
                elapsed = time.perf_counter() - start
                if job.is_alive():  # Only what was opened while the job ran counts.
                    timings[name].append(elapsed)
                expected = Origin.VAULT if name == "archived" else Origin.CACHE
                assert opened.origin is expected
            rounds += 1
            time.sleep(0.005)
        job.join()
    (result,) = results
    assert result.error is None and sum(f.archived for f in result.folders.values()) == JOB
    with capsys.disabled():
        print(f"\n  opening mail while a {JOB:,}-message archive job runs:")
        for name, runs in timings.items():
            print(
                f"    {name:<9} {len(runs):5} opens: median {statistics.median(runs) * 1000:6.2f} "
                f"ms, p95 {p95(runs) * 1000:6.2f} ms, slowest {max(runs) * 1000:7.2f} ms"
            )
    for name, runs in timings.items():
        assert len(runs) >= 50, name  # Enough of them while the job ran.
        assert p95(runs) < TARGET, name
        assert statistics.median(runs) < TARGET, name
