"""The benchmarks' own tooling, in the fast suite (#166): a bench's process of its own is never
left running, the benches name SQLite's, Textual's and Rich's versions, their corpora journal
what they archive, and the reference a bench scales its bounds by runs none of the app's code
(#202), and says so when a run has releases of Textual or Rich other than those it was timed
with (#273). The GC bench times it in its process of its own with collection held off, and
without pytest (#274).

None of these is a benchmark, so they carry no ``bench`` marker.
"""

import asyncio
import gc
import os
import platform
import re
import sqlite3
from contextlib import closing
from importlib.metadata import version
from pathlib import Path

import pytest

from mail_archive.core.vault import open_vault
from tests.bench import gc_pauses, list_corpus, search_corpus, tooling
from tests.bench.tooling import (
    TIMED_WITH,
    TYPICAL_REFERENCE,
    Reference,
    run_apart,
    untimed_releases,
    versions,
)


async def test_a_process_still_running_at_its_timeout_is_killed_and_the_bench_says_so() -> None:
    """A bench's process of its own that outlives its timeout is killed, and the bench fails
    saying so, with its pid, which is gone afterwards, and the end of what it wrote to stderr.
    Not killed, it would sleep on for 600 s, and the test fails within seconds instead (#240)."""
    hangs = "import sys, time; print('about to hang', file=sys.stderr, flush=True); time.sleep(600)"
    with pytest.raises(pytest.fail.Exception) as failed:
        async with asyncio.timeout(10):  # About 1 s, killed; 600 s, not.
            await run_apart("-c", hangs, timeout=1)
    said = str(failed.value)
    assert "was still running after 1 s, so it was killed" in said
    assert "the end of its stderr:\nabout to hang\n" in said
    found = re.search(r"\(pid (\d+)\)", said)
    assert found is not None
    with pytest.raises(ProcessLookupError):
        os.kill(int(found.group(1)), 0)


async def test_a_process_of_its_own_gives_the_last_line_it_printed() -> None:
    """What a bench's process of its own prints last is read as JSON; what comes before it isn't
    read at all."""
    found = await run_apart("-c", "print('starting'); print('{\"took\": 1.5}')")
    assert found == {"took": 1.5}


async def test_a_process_of_its_own_that_fails_fails_the_bench_with_what_it_said() -> None:
    """A process that exits with an error fails the bench, which shows its stderr."""
    with pytest.raises(AssertionError, match="it broke"):
        await run_apart("-c", "import sys; sys.exit('it broke')")


async def test_the_reference_runs_none_of_the_apps_code() -> None:
    """The reference a bench times beside its own work is Textual's alone: run in a process of
    its own, it imports no module of the app's, so no change to the app can change it."""
    found = await run_apart(
        "-c",
        "import json, sys; from tests.bench.tooling import Reference; reference = Reference();"
        " reference.run(); print(json.dumps({'runs': len(reference.runs),"
        " 'took': reference.runs[0], 'app': sorted(name for name in sys.modules"
        " if name.partition('.')[0] == 'mail_archive')}))",
    )
    assert found["runs"] == 1 and found["took"] > 0
    assert found["app"] == []


async def test_the_gc_benchs_process_of_its_own_times_the_reference_without_pytest() -> None:
    """The GC bench's process of its own times the reference beside the collections, but
    imports no pytest: pytest's 12,000 objects would be walked by every collection of the app as
    before #115, which the bench compares the app with (#274)."""
    found = await run_apart(
        "-c",
        "import json, sys; from tests.bench import gc_pauses;"
        " print(json.dumps({'pytest': 'pytest' in sys.modules,"
        " 'reference': gc_pauses.Reference.__module__}))",
    )
    assert found == {"pytest": False, "reference": "tests.bench.tooling"}


def test_the_gc_bench_times_the_reference_with_collection_held_off() -> None:
    """In the GC bench's process, each run of the reference holds off automatic collection, as
    the thread benches' runs do, so that no collection's pause counts as its work; and leaves
    it after as it found it, on or off (#274)."""
    seen: list[bool] = []

    class Seen(Reference):
        def run(self) -> None:
            seen.append(gc.isenabled())

    enabled = gc.isenabled()
    try:
        gc.enable()
        gc_pauses.referenced(Seen())
        assert gc.isenabled()
        gc.disable()
        gc_pauses.referenced(Seen())
        assert not gc.isenabled()
    finally:
        if enabled:
            gc.enable()
    assert seen == [False, False]


def test_a_bound_is_scaled_by_how_long_the_reference_took_against_ci_s_typical_runner() -> None:
    """A bound set for CI's typical runner is scaled to another by how long the reference took
    there, by its median, against how long it takes on CI's typical runner."""
    reference = Reference(runs=[TYPICAL_REFERENCE * 1.5, TYPICAL_REFERENCE * 3, TYPICAL_REFERENCE])
    assert reference.pace == pytest.approx(1.5)
    assert reference.scaled(0.050) == pytest.approx(0.075)


def test_a_run_on_other_releases_of_textual_or_rich_says_so_beside_the_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reference is Textual's and Rich's code, so a release of either can move how long it
    takes, and every bound scaled by it. Beside the reference, a bench run with releases other
    than those it was timed with names them, and the ones it was timed with; a run with those
    says no more than how long it took and its pace (#273)."""
    reference = Reference(runs=[TYPICAL_REFERENCE])
    took = (
        f"the reference {TYPICAL_REFERENCE * 1000:.2f} ms beside them, 1.00 times CI's typical"
        " runner's"
    )
    monkeypatch.setattr(tooling, "version", TIMED_WITH.__getitem__)
    assert untimed_releases() == []
    assert reference.said() == took
    others = {"textual": "9.0.0", "rich": "15.1.0"}
    monkeypatch.setattr(tooling, "version", others.__getitem__)
    assert untimed_releases() == ["Textual 9.0.0", "Rich 15.1.0"]
    assert reference.said() == (
        f"{took} (timed with Textual {TIMED_WITH['textual']} and Rich {TIMED_WITH['rich']},"
        " not this run's Textual 9.0.0 and Rich 15.1.0, which may have moved it, and the bounds"
        " with it)"
    )
    monkeypatch.setattr(tooling, "version", {**TIMED_WITH, "rich": "15.1.0"}.__getitem__)
    assert reference.said().endswith(
        " not this run's Rich 15.1.0, which may have moved it, and the bounds with it)"
    )


def test_the_benches_name_sqlites_textuals_and_richs_versions_beside_pythons() -> None:
    """What the benches print beside their numbers names SQLite's version, which changes how a
    query is planned and how locks are taken, and Textual's and Rich's, which lay out and draw
    what the app shows (#273), as well as Python's."""
    assert versions() == (
        f"Python {platform.python_version()}, SQLite {sqlite3.sqlite_version},"
        f" Textual {version('textual')}, Rich {version('rich')}"
    )


def journaled(vault_db: sqlite3.Connection) -> tuple[int, int]:
    """Count a vault's rows, and those the journal links to a done item of a finished archive
    job, from the place each row says it was archived from.

    Args:
        vault_db: ``vault.db``.

    Returns:
        The rows, and the rows journaled so.
    """
    (rows,) = vault_db.execute("SELECT count(*) FROM messages").fetchone()
    (linked,) = vault_db.execute(
        "SELECT count(DISTINCT m.id) FROM messages m JOIN folders f ON f.id = m.folder_id "
        "JOIN job_items i ON i.message = m.id AND i.folder = f.name "
        "AND i.uidvalidity = m.uidvalidity AND i.uid = m.uid AND i.state = 'done' "
        "JOIN jobs j ON j.id = i.job_id AND j.kind = 'archive' AND j.state = 'done' "
        "AND j.account = m.account"
    ).fetchone()
    return rows, linked


def test_the_list_corpus_journals_every_vault_row_it_writes(tmp_path: Path) -> None:
    """The list benchmark's corpus records each vault row it writes straight into ``vault.db``
    in the archive journal, as the archive job would, so that the journal's lookups are
    measured as they run."""
    corpus = list_corpus.build_corpus(tmp_path, size=200)
    with closing(open_vault(corpus.backends.default_vault).open_db()) as vault_db:
        rows, linked = journaled(vault_db)
    assert rows > 0 and linked == rows


def test_the_search_corpus_journals_every_vault_row_it_writes(tmp_path: Path) -> None:
    """The search benchmark's corpus does the same."""
    vault = search_corpus.build_corpus(tmp_path, size=200)
    with closing(vault.open_db()) as vault_db:
        rows, linked = journaled(vault_db)
    assert rows > 0 and linked == rows
