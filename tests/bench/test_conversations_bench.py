"""Benchmarks for conversations (#10): a full recompute of an account's threads over 100,000
headers, and the update a sync makes for a few new messages, which recomputes only the threads
they touch.

CI's bench job runs them (``uv run pytest -m bench``), over the list benchmark's corpus
(:mod:`tests.bench.list_corpus`): 100,000 generated messages in one folder, their conversations
among them, synced as sync does, which threads them as it goes. Sync never makes a full
recompute; it is timed here so that a change that makes one slow is seen.
"""

import random
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing

import pytest

from mail_archive.core.conversations import rethread, update
from mail_archive.core.db import CACHE, CACHE_FILE, connect, transaction
from tests.bench.list_corpus import ACCOUNT, SIZE, Corpus, build_corpus

pytestmark = pytest.mark.bench

#: A full recompute over the corpus, with headroom for a shared CI machine: 1.6 s on an Apple
#: Silicon Mac when #10 added it.
FULL_TARGET = 30.0

#: An update for a sync's few new messages, which recomputes only the threads they touch: 6 ms
#: on that Mac.
UPDATE_TARGET = 0.25

#: How many messages that sync brings.
NEW = 25


@pytest.fixture(scope="module")
def corpus(tmp_path_factory: pytest.TempPathFactory) -> Corpus:
    """Build the corpus once for the module.

    Returns:
        The corpus.
    """
    return build_corpus(tmp_path_factory.mktemp("conversations-bench"))


@pytest.fixture
def cache(corpus: Corpus) -> Iterator[sqlite3.Connection]:
    """The corpus's cache.

    Yields:
        The connection.
    """
    with closing(connect(corpus.backends.data_dir / CACHE_FILE, CACHE)) as connection:
        yield connection


def threads_of(cache: sqlite3.Connection) -> dict[int, int]:
    """Each row's thread."""
    return dict(cache.execute("SELECT id, thread FROM server_messages"))


def test_a_full_recompute_over_100000_headers(
    cache: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """Threading every row of the account again finds the threads that sync's updates made,
    with the same ids, within the bound."""
    (rows,) = cache.execute("SELECT count(*) FROM server_messages").fetchone()
    assert rows >= SIZE * 0.9
    before = threads_of(cache)
    start = time.perf_counter()
    result = rethread(cache, ACCOUNT)
    elapsed = time.perf_counter() - start
    with capsys.disabled():
        print(
            f"\n  a full recompute over {rows:,} headers: {elapsed:.2f} s, "
            f"{result.threads:,} conversations"
        )
    assert result.rows == 0 and threads_of(cache) == before
    assert result.threads < rows  # Conversations hold more than one message.
    assert elapsed < FULL_TARGET


def test_a_syncs_update_recomputes_only_the_threads_it_touches(
    cache: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """A sync's few new rows, replies in long conversations and short ones, are threaded in
    well under the bound, and into the threads a full recompute gives them."""
    before = threads_of(cache)
    r = random.Random(7)  # noqa: S311 - test data
    chosen = r.sample(sorted(before), NEW)
    with transaction(cache):
        cache.executemany(
            "UPDATE server_messages SET thread = NULL WHERE id = ?", [(row,) for row in chosen]
        )
    start = time.perf_counter()
    result = update(cache, ACCOUNT)
    elapsed = time.perf_counter() - start
    with capsys.disabled():
        print(
            f"\n  an update for {NEW} new messages: {elapsed * 1000:.1f} ms, "
            f"{result.threads:,} conversations worked out again"
        )
    assert result.rows == NEW and threads_of(cache) == before
    assert elapsed < UPDATE_TARGET
