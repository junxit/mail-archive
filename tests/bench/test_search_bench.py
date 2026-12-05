"""Benchmark: search over 50,000 generated messages stays under 50 ms at p95 (D15, #6), and
each query of the mix under 50 ms at its median; and D15's slow shapes, queries that match
little, stay under a bound of their own.

CI's bench job runs it (``uv run pytest -m bench``), over two corpora that
:mod:`tests.bench.search_corpus` builds from the demo generator (#27): the usual one, and a
vault-heavy one whose archived mail is mostly gone from the server, as after Phase 3 clears it.
Each times its queries warm, and cold: the first search after another connection commits to
both databases, as a sync and an archive do, which drops the pages a search had read; and so
again with each page gathered into its conversations, as ``mail-archive search`` prints it
(#158). And each query of the mix finds, over both, what reading every row in date order finds.
"""

import sqlite3
import statistics
import time
from collections.abc import Iterator

import pytest

from mail_archive.core import search as search_module
from mail_archive.core.db import CACHE, connect, read_transaction, transaction
from mail_archive.core.listing import gathered
from mail_archive.core.search import search
from mail_archive.core.state import Place, attach_vault
from mail_archive.core.vault import Vault
from mail_archive.demo.generator import DEFAULT_END, AccountShape, account_spec
from tests.bench.search_corpus import GONE, SIZE, build_corpus

pytestmark = pytest.mark.bench

#: "Me" in from:me, to:me and is:needs-reply (#12): the corpus owner's address.
ME = (account_spec(AccountShape.IMAP).owner_address,)

#: The time a time ago counts back from, as in after:30d: the corpus's end, whatever today is.
NOW = DEFAULT_END

#: A mix of what people search for: words, parts of words, accents, senders, recipients,
#: phrases, operators with words, negation, filters alone, and a term too short for the index;
#: then what reads the most rows: each state alone, common trigrams, and filters that match
#: much of the mail; then #12's me, needs reply and a time ago.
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
    "from:me",
    "to:me",
    "is:needs-reply",
    "is:needs-reply after:30d",
    "to:me has:attachment",
    "before:1y",
)

#: How many times each query runs warm, after a warm-up; and cold.
RUNS = 20
COLD_RUNS = 6

#: D15's target, for p95; and for each query's median.
TARGET = 0.050

#: D15's slow shapes, accepted outside the mix and its target (#6): queries that match little
#: and so read every row, or far more rows than the page they find. A rare term of two letters
#: is too short for the trigram index, so every row's headers are tested for it; a common word
#: with a filter that matches little, here the smallest folder, reads rows of every folder to
#: find the few in it; and so does #12's to:me with it, finding none, since mail in Drafts is
#: mine.
SLOW_QUERIES = ("zz", "the in:drafts", "to:me in:drafts")

#: Their own bound, for p95 and for each one's median, as the mix's target is: about twice the
#: slowest median measured, ``zz``'s on the vault-heavy corpus, which took 157 ms in CI's bench
#: job and 78 ms on an Apple Silicon Mac (2026-11-08).
SLOW_TARGET = 0.320

#: has:attachment of a vault row as one test: its body's flag, else its cache row's.
PLAIN_VAULT_ATTACHMENT = "coalesce(b.has_attachment, o.has_attachment) = 1"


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


def run(cache: sqlite3.Connection, query: str, *, gather: bool = False) -> None:
    """Run a query, as the TUI's search does; or, with gather, as ``mail-archive search`` does,
    its page gathered into conversations on the search's snapshot (#158)."""
    if not gather:
        search(cache, query, me=ME, now=NOW)
        return
    with read_transaction(cache):
        gathered(cache, search(cache, query, me=ME, now=NOW).hits)


def warm(
    cache: sqlite3.Connection, queries: tuple[str, ...], *, gather: bool = False
) -> dict[str, list[float]]:
    """Time each query :data:`RUNS` times, after a warm-up; with gather, each page gathered
    into conversations too.

    Returns:
        Each query's timings, in seconds.
    """
    timings: dict[str, list[float]] = {}
    for query in queries:
        run(cache, query, gather=gather)  # The first run reads its pages from the disk.
        runs = timings[query] = []
        for _ in range(RUNS):
            start = time.perf_counter()
            run(cache, query, gather=gather)
            runs.append(time.perf_counter() - start)
    return timings


def cold(
    cache: sqlite3.Connection,
    other: sqlite3.Connection,
    vault: Vault,
    queries: tuple[str, ...],
    *,
    gather: bool = False,
) -> dict[str, list[float]]:
    """Time each query :data:`COLD_RUNS` times, each run the first search after another
    connection commits to the cache and to vault.db, as a sync and an archive do; with gather,
    each page gathered into conversations too.

    Returns:
        Each query's timings, in seconds.
    """
    vault_db = vault.open_db()
    timings: dict[str, list[float]] = {}
    try:
        for query in queries:
            runs = timings[query] = []
            for _ in range(COLD_RUNS):
                with transaction(other):
                    other.execute("UPDATE folders SET stale = stale")
                with transaction(vault_db):
                    vault_db.execute("UPDATE messages SET archived_at = archived_at WHERE id = 1")
                start = time.perf_counter()
                run(cache, query, gather=gather)
                runs.append(time.perf_counter() - start)
    finally:
        vault_db.close()
    return timings


def check(name: str, how: str, timings: dict[str, list[float]], target: float = TARGET) -> None:
    """Print each query's timings and the p95 of them all, and hold both to a target.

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
    assert p95(every) < target
    assert [query for query, median in medians.items() if median >= target] == []


def test_search_over_50k_messages_is_under_50_ms_at_p95(
    corpus: tuple[sqlite3.Connection, sqlite3.Connection, Vault, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Each query of the mix runs 20 times after a warm-up; p95 of every run is under 50 ms, and
    so is each query's median."""
    cache, _, _, name = corpus
    timings = warm(cache, QUERIES)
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
    timings = cold(cache, other, vault, QUERIES)
    with capsys.disabled():
        check(name, "cold", timings)


def test_a_search_gathered_into_conversations_is_under_50_ms_at_p95(
    corpus: tuple[sqlite3.Connection, sqlite3.Connection, Vault, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``mail-archive search`` gathers its page into conversations (#158): each query of the
    mix, its page gathered, still runs under 50 ms at p95, and at each query's median, warm
    and cold."""
    cache, other, vault, name = corpus
    timings = {
        "warm": warm(cache, QUERIES, gather=True),
        "cold": cold(cache, other, vault, QUERIES, gather=True),
    }
    with capsys.disabled():
        for how, runs in timings.items():
            check(name, f"{how}, gathered into conversations", runs)


def test_queries_that_match_little_stay_under_their_own_bound(
    corpus: tuple[sqlite3.Connection, sqlite3.Connection, Vault, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """D15's slow shapes run warm and cold, as the mix does; p95 of each way's runs is under
    their own bound, and so is each one's median."""
    cache, other, vault, name = corpus
    timings = {"warm": warm(cache, SLOW_QUERIES), "cold": cold(cache, other, vault, SLOW_QUERIES)}
    with capsys.disabled():
        for how, runs in timings.items():
            check(name, f"{how}, queries that match little", runs, SLOW_TARGET)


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


def test_the_mix_holds_has_attachment_report_to_d15s_target() -> None:
    """D15's 50 ms is still the mix's target, and has:attachment report, the mix's slowest
    query in CI's bench job before #127, is still in the mix, held to it rather than to the
    slow shapes' bound."""
    assert TARGET == 0.050
    assert "has:attachment report" in QUERIES
    assert "has:attachment report" not in SLOW_QUERIES


def test_each_query_finds_what_reading_every_row_finds(
    corpus: tuple[sqlite3.Connection, sqlite3.Connection, Vault, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each query of the mix finds the same messages, in the same order, as the plainest way of
    reading does: each side's every row newest first, through the index of every present row,
    with has:attachment one test on each side, as before #127. Starting from the words'
    matches, a window, the index of the rows with an attachment, and the order has:attachment
    is tested in change how fast a search is, never what it finds."""
    cache, _, _, _ = corpus

    def found() -> dict[str, list[object]]:
        pages: dict[str, list[object]] = {}
        for query in QUERIES:
            results = search(cache, query, me=ME, now=NOW)
            pages[query] = [*((hit.kind, hit.id) for hit in results.hits), results.more]
        return pages

    searched = found()
    monkeypatch.setattr(search_module, "_RARE", 0)  # Never from the words' matches,
    monkeypatch.setattr(search_module, "_WINDOW", 10**9)  # and every row in date order.
    # has:attachment as one test on each side: on the server side, the same for every row.
    monkeypatch.setattr(search_module, "_DATED_ATTACHMENT", search_module._SERVER_ATTACHMENT)
    monkeypatch.setattr(search_module, "_VAULT_ATTACHMENT", PLAIN_VAULT_ATTACHMENT)
    cache.execute("BEGIN")  # Each search runs in it, and its end puts the index back.
    try:
        cache.execute("DROP INDEX server_messages_present_with_attachment_by_date")
        assert found() == searched
    finally:
        cache.execute("ROLLBACK")
