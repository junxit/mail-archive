"""Benchmark: search over 50,000 generated messages stays under 50 ms at p95 (D15, #6), and
each query of the mix under 50 ms at its median.

CI's bench job runs it (``uv run pytest -m bench``), over two corpora that
:mod:`tests.bench.search_corpus` builds from the demo generator (#27): the usual one, and a
vault-heavy one whose archived mail is mostly gone from the server, as after Phase 3 clears it.
Each times the mix of queries warm, and cold: the first search after another connection
commits to both databases, as a sync and an archive do, which drops the pages a search had
read.
"""

import sqlite3
import statistics
import time
from collections.abc import Iterator

import pytest

from mail_archive.core.db import CACHE, connect, transaction
from mail_archive.core.search import search
from mail_archive.core.state import Place, attach_vault
from mail_archive.core.vault import Vault
from tests.bench.search_corpus import GONE, SIZE, build_corpus

pytestmark = pytest.mark.bench

#: A mix of what people search for: words, parts of words, accents, senders, recipients,
#: phrases, operators with words, negation, filters alone, and a term too short for the index;
#: then what reads the most rows: each state alone, common trigrams, and filters that match
#: much of the mail.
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
    "state:server",
    "state:vault",
    "-state:server",
    "state:backup",
    "the",
    "ing",
    "-the",
    "-is:read",
    "has:attachment",
)

#: How many times each query runs warm, after a warm-up; and cold.
RUNS = 20
COLD_RUNS = 6

#: D15's target, for p95; and for each query's median.
TARGET = 0.050


@pytest.fixture(scope="module", params=list(GONE), ids=str)
def corpus(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[sqlite3.Connection, sqlite3.Connection, Vault, str]]:
    """Build each corpus once for the module.

    Yields:
        The header cache, with ``vault.db`` attached; another connection to the cache, for
        commits; the vault; and the corpus's name.
    """
    name = request.param
    root = tmp_path_factory.mktemp(f"search-bench-{name}")
    started = time.perf_counter()
    vault = build_corpus(root, gone=GONE[name])
    print(f"\nbuilt the {name} {SIZE:,}-message corpus in {time.perf_counter() - started:.0f} s")
    cache = connect(root / "cache.db", CACHE)
    other = connect(root / "cache.db", CACHE)
    try:
        with attach_vault(cache, vault):
            yield cache, other, vault, name
    finally:
        other.close()
        cache.close()


def p95(runs: list[float]) -> float:
    """The 95th percentile of some timings."""
    ordered = sorted(runs)
    return ordered[round(len(ordered) * 0.95) - 1]


def check(name: str, how: str, timings: dict[str, list[float]]) -> None:
    """Print each query's timings and the p95 of them all, and hold both to the target.

    The mix's p95 is D15's measure. Each query's median is held to the target too: one query's
    runs are fewer than the twentieth of the mix's runs that p95 leaves out, so on its own the
    mix's p95 would pass however long the slowest query took.
    """
    every = [run for runs in timings.values() for run in runs]
    medians = {query: statistics.median(runs) for query, runs in timings.items()}
    print(f"\n  {name}, {how}:")
    for query, runs in timings.items():
        print(
            f"    {query:<26} median {medians[query] * 1000:5.1f} ms, "
            f"slowest {max(runs) * 1000:5.1f} ms"
        )
    print(f"    p95 of {len(every)} runs: {p95(every) * 1000:.1f} ms")
    assert p95(every) < TARGET
    assert [query for query, median in medians.items() if median >= TARGET] == []


def test_search_over_50k_messages_is_under_50_ms_at_p95(
    corpus: tuple[sqlite3.Connection, sqlite3.Connection, Vault, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Each query of the mix runs 20 times after a warm-up; p95 of every run is under 50 ms, and
    so is each query's median."""
    cache, _, _, name = corpus
    timings: dict[str, list[float]] = {}
    for query in QUERIES:
        search(cache, query)  # The first run reads its pages from the disk.
        runs = timings[query] = []
        for _ in range(RUNS):
            start = time.perf_counter()
            search(cache, query)
            runs.append(time.perf_counter() - start)
    with capsys.disabled():
        check(name, "warm", timings)


def test_the_first_search_after_a_commit_is_under_50_ms_at_p95(
    corpus: tuple[sqlite3.Connection, sqlite3.Connection, Vault, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Before each run, another connection commits to the cache and to vault.db, as a sync and
    an archive do, so each run reads what it needs again; p95 is still under 50 ms, and so is
    each query's median."""
    cache, other, vault, name = corpus
    vault_db = vault.open_db()
    timings: dict[str, list[float]] = {}
    try:
        for query in QUERIES:
            runs = timings[query] = []
            for _ in range(COLD_RUNS):
                with transaction(other):
                    other.execute("UPDATE folders SET stale = stale")
                with transaction(vault_db):
                    vault_db.execute("UPDATE messages SET archived_at = archived_at WHERE id = 1")
                start = time.perf_counter()
                search(cache, query)
                runs.append(time.perf_counter() - start)
    finally:
        vault_db.close()
    with capsys.disabled():
        check(name, "cold", timings)


def test_the_corpus_has_mail_in_each_state(
    corpus: tuple[sqlite3.Connection, sqlite3.Connection, Vault, str],
) -> None:
    """The timings cover each side of a search: server rows, archived or not, and only copies,
    which the vault-heavy corpus holds most of its archived mail as."""
    cache, _, _, name = corpus
    places = {
        hit.state.place
        for query in ("lighthouse", "state:only")
        for hit in search(cache, query, limit=500).hits
    }
    assert places == {Place.SERVER_ONLY, Place.IN_VAULT, Place.ONLY_COPY}
    (gone,) = cache.execute(
        "SELECT count(*) FROM vault.messages WHERE server_gone_at IS NOT NULL"
    ).fetchone()
    assert gone > (20_000 if name == "vault-heavy" else 500)
