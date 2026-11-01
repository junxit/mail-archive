"""Benchmark: search over 50,000 generated messages stays under 50 ms at p95 (D15, #6).

CI's bench job runs it (``uv run pytest -m bench``), over the corpus that
:mod:`tests.bench.search_corpus` builds from the demo generator (#27).
"""

import sqlite3
import statistics
import time
from collections.abc import Iterator

import pytest

from mail_archive.core.db import CACHE, connect
from mail_archive.core.search import search
from mail_archive.core.state import Place, attach_vault
from tests.bench.search_corpus import SIZE, build_corpus

pytestmark = pytest.mark.bench

#: A mix of what people search for: words, parts of words, accents, senders, recipients,
#: phrases, operators with words, negation, filters alone, and a term too short for the index.
QUERIES = (
    "brisket",
    "isket",
    "cafe",
    "zurich",
    "from:kaur",
    "to:petra",
    "subject:invoice",
    '"demo feedback"',
    "lighthouse feedback",
    "invoice is:unread",
    "lighthouse -from:kaur",
    "after:2025-06-01 sync",
    "has:attachment report",
    "in:inbox brisket",
    "state:only",
    "state:vault receipt",
    "is:starred",
    "re",
)

#: How many times each query runs, after a warm-up.
RUNS = 20


@pytest.fixture(scope="module")
def corpus(tmp_path_factory: pytest.TempPathFactory) -> Iterator[sqlite3.Connection]:
    """Build the corpus once for the module.

    Yields:
        The header cache, with ``vault.db`` attached.
    """
    root = tmp_path_factory.mktemp("search-bench")
    started = time.perf_counter()
    vault = build_corpus(root)
    print(f"\nbuilt the {SIZE:,}-message corpus in {time.perf_counter() - started:.0f} s")
    cache = connect(root / "cache.db", CACHE)
    try:
        with attach_vault(cache, vault):
            yield cache
    finally:
        cache.close()


def test_search_over_50k_messages_is_under_50_ms_at_p95(
    corpus: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each query of the mix runs 20 times after a warm-up; p95 of every run is under 50 ms."""
    timings: dict[str, list[float]] = {}
    for query in QUERIES:
        search(corpus, query)  # The first run reads its pages from the disk.
        runs = timings[query] = []
        for _ in range(RUNS):
            start = time.perf_counter()
            search(corpus, query)
            runs.append(time.perf_counter() - start)
    every = sorted(run for runs in timings.values() for run in runs)
    p95 = every[round(len(every) * 0.95) - 1]
    with capsys.disabled():
        for query, runs in timings.items():
            print(
                f"  {query:<26} median {statistics.median(runs) * 1000:5.1f} ms, "
                f"slowest {max(runs) * 1000:5.1f} ms"
            )
        print(f"  p95 of {len(every)} runs: {p95 * 1000:.1f} ms")
    assert p95 < 0.050


def test_the_corpus_has_mail_in_each_state(corpus: sqlite3.Connection) -> None:
    """The timings cover each side of a search: server rows, archived or not, and only copies."""
    places = {
        hit.state.place
        for query in ("lighthouse", "state:only")
        for hit in search(corpus, query, limit=500).hits
    }
    assert places == {Place.SERVER_ONLY, Place.IN_VAULT, Place.ONLY_COPY}
