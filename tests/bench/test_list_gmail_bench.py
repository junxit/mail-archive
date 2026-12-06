"""Benchmarks for the message list on Gmail (#230): a page of INBOX and of a label, views of All
Mail (D2), each conversation once (#10), is read and drawn in under 16 ms (D15) in the All and
Vault scopes, and a jump through a view's conversations, and their count, stay within #160's
bound for a jump; whether the header cache is the one sync kept, or a new one (D8), whose copies
of mail gone from Gmail are threaded through their own rows of ``bodies`` (#103), by the
X-GM-THRID ``vault.db`` records for them (#157).

CI's bench job runs them (``uv run pytest -m bench``), over the corpora that
:func:`tests.bench.list_corpus.build_gmail_corpora` builds: a Gmail account's All Mail of 20,000
generated messages, synced, partly archived and partly gone from Gmail, with the header cache
sync kept, and the same mail and vault with a new one.

Pages are read and drawn as the list bench's are (:mod:`tests.bench.test_list_bench`): by keyset,
down a view from its first page and up from its last, and by offset, in jumps; each row with its
conversation's messages. A view's vault side tests a copy's label with the copy's own conditions,
before the copy's thread is worked out (#230), so that a copy without the label costs no thread:
each walk down is timed beside one that tests the label as before, after the thread, in turn on
the same runner, and both read the same rows.
"""

import gc
import hashlib
import sqlite3
import statistics
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass

import pytest

from mail_archive.core import listing
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.listing import Row, Scope, Size, Source
from mail_archive.core.state import Place, attach_vault
from mail_archive.core.vault import open_vault
from mail_archive.tui.widgets.message_list import PAGE_ROWS, MessageList
from tests.bench.list_corpus import (
    ALL_MAIL,
    GMAIL_ACCOUNT,
    GMAIL_SIZE,
    GONE_BY_NEW_CACHE,
    Corpus,
    build_gmail_corpora,
)
from tests.bench.test_list_bench import JUMP_TARGET, PAGE_TARGET, app_on, p95
from tests.bench.tooling import versions
from tests.tui.helpers import SIZE as SCREEN
from tests.tui.helpers import settle

pytestmark = pytest.mark.bench

#: The views of All Mail that are read: INBOX, about a quarter of it, and a label that a tenth
#: of it carries, whole conversations each.
VIEWS = ("INBOX", "Family")

#: The scopes a view is read in: those with a vault side.
SCOPES = (Scope.ALL, Scope.VAULT)

#: How many times each view's pages are walked down in a scope, with the label tested first and
#: after the thread in turn.
WALKS = 3

#: The most pages walked up from a view's last, as the list bench walks.
UP = 300

#: How many times each view's conversations are counted in a scope.
COUNTS = 5

#: The corpora, by name.
CORPORA = ("gmail", "new cache.db")

#: How the list tests a row's label (#230).
LABELED = listing._labeled


@dataclass(frozen=True)
class Built:
    """The Gmail corpora.

    Attributes:
        corpora: Each corpus, by name: the header cache sync kept, and a new ``cache.db``.
        seconds: How long they took to build.
    """

    corpora: dict[str, Corpus]
    seconds: float


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Built:
    """Build the corpora once for the module.

    Returns:
        The corpora.
    """
    root = tmp_path_factory.mktemp("list-gmail-bench")
    started = time.perf_counter()
    gmail, new_cache = build_gmail_corpora(root)
    return Built(dict(zip(CORPORA, (gmail, new_cache), strict=True)), time.perf_counter() - started)


@contextmanager
def opened(corpus: Corpus) -> Iterator[sqlite3.Connection]:
    """Open a corpus's cache, with its vault attached.

    Yields:
        The connection.
    """
    with closing(connect(corpus.backends.data_dir / CACHE_FILE, CACHE)) as connection:
        with attach_vault(connection, open_vault(corpus.backends.default_vault)):
            yield connection


def folders(cache: sqlite3.Connection) -> dict[str, Source]:
    """The Gmail account's folders that hold mail, by name: All Mail and its views (D2)."""
    return {
        folder.name: folder.source
        for folder in listing.account_folders(cache, GMAIL_ACCOUNT)
        if folder.source is not None
    }


def label_after_thread(column: str, *, first: bool = False) -> str:
    """Test a row's label as the list did before #230, whatever ``first`` asks: an EXISTS, which
    SQLite makes a join of and reads after a vault row's thread and the test that the row leads
    its conversation."""
    return LABELED(column)


#: Draws a page's rows, as the list draws them, from the index of the first.
type Render = Callable[[list[Row], int], None]


@dataclass(frozen=True)
class Walk:
    """A walk down a view's conversations.

    Attributes:
        timings: How long each page took to read and draw, in seconds.
        rows: How many rows it read.
        digest: A digest of every row read, in order, whatever it holds, which another walk
            that reads the same rows gives too. A walk keeps no row, as the list keeps a few
            pages, so that what it reads doesn't make each collection of the heap take longer.
    """

    timings: list[float]
    rows: int
    digest: str


def walk_down(cache: sqlite3.Connection, source: Source, scope: Scope, render: Render) -> Walk:
    """Read and draw a view's conversations a page at a time, down from the first, by keyset.

    Returns:
        The walk.
    """
    timings: list[float] = []
    digest = hashlib.sha256()
    read = 0
    edge = None
    while True:
        start = time.perf_counter()
        rows = listing.page(cache, source, scope, after=edge, limit=PAGE_ROWS, conversations=True)
        render(rows, read)
        timings.append(time.perf_counter() - start)
        digest.update(repr(rows).encode())
        read += len(rows)
        if len(rows) < PAGE_ROWS:
            return Walk(timings, read, digest.hexdigest())
        edge = rows[-1].edge


def walk_up(cache: sqlite3.Connection, source: Source, scope: Scope, render: Render) -> list[float]:
    """Read and draw a view's conversations a page at a time, up from the last, by keyset, for
    up to :data:`UP` pages.

    Returns:
        How long each page took, in seconds.
    """
    timings: list[float] = []
    rows = listing.last_page(cache, source, scope, limit=PAGE_ROWS, conversations=True)
    for _ in range(UP):
        start = time.perf_counter()
        rows = listing.page(
            cache, source, scope, before=rows[0].edge, limit=PAGE_ROWS, conversations=True
        )
        render(rows, 0)
        timings.append(time.perf_counter() - start)
        if len(rows) < PAGE_ROWS:
            break
    return timings


def jumps(
    cache: sqlite3.Connection, source: Source, scope: Scope, known: Size, render: Render
) -> list[float]:
    """Read and draw the pages at 21 offsets through a view's conversations, from the first, as
    a drag of the scroll bar does, each reading past every row before it.

    Returns:
        How long each page took, in seconds.
    """
    timings: list[float] = []
    for offset in range(0, known.rows, max(1, known.rows // 20)):
        start = time.perf_counter()
        rows = listing.page(
            cache,
            source,
            scope,
            offset=offset,
            size=known,
            limit=PAGE_ROWS,
            conversations=True,
        )
        render(rows, offset)
        timings.append(time.perf_counter() - start)
    return timings


def counts(cache: sqlite3.Connection, source: Source, scope: Scope) -> tuple[list[float], Size]:
    """Count a view's conversations :data:`COUNTS` times, as the list counts them for its length.

    Returns:
        How long each count took, in seconds, and the count.
    """
    timings: list[float] = []
    for _ in range(COUNTS):
        start = time.perf_counter()
        known = listing.size(cache, source, scope, conversations=True)
        timings.append(time.perf_counter() - start)
    return timings, known


def line(name: str, runs: list[float]) -> str:
    """Say how many timings there are, and their median, p95 and slowest."""
    return (
        f"    {name:<48} {len(runs):5} reads: median {statistics.median(runs) * 1000:6.2f} ms, "
        f"p95 {p95(runs) * 1000:6.2f} ms, slowest {max(runs) * 1000:6.2f} ms"
    )


def test_the_gmail_corpora_list_every_state_and_thread_copies_with_a_new_cache_db(
    built: Built, capsys: pytest.CaptureFixture[str]
) -> None:
    """The timings cover what a Gmail view reads. All Mail lists 20,000 rows in the All scope:
    server only, in the vault, and only copy; and each view has copies. With the new cache.db,
    the header cache has no row of two in three copies, whose messages have left Gmail, and each
    is threaded through its own row of bodies into its X-GM-THRID's conversation (#157): each
    view lists as many conversations in the All scope as with the header cache sync kept."""
    with capsys.disabled():
        print(
            f"\n  built the Gmail corpora, {GMAIL_SIZE:,} messages each, in {built.seconds:.0f} s"
        )
    listed: dict[str, dict[str, Size]] = {}
    for name, corpus in built.corpora.items():
        with opened(corpus) as cache:
            found = folders(cache)
            all_mail = found[ALL_MAIL]
            assert listing.size(cache, all_mail, Scope.ALL).rows == GMAIL_SIZE, name
            places = {
                row.state.place for row in listing.page(cache, all_mail, Scope.ALL, limit=500)
            }
            places |= {
                row.state.place for row in listing.last_page(cache, all_mail, Scope.ALL, limit=500)
            }
            assert places == set(Place), name
            listed[name] = {}
            for view in VIEWS:
                source = found[view]
                assert listing.size(cache, source, Scope.VAULT).rows > 0, (name, view)
                listed[name][view] = listing.size(cache, source, Scope.ALL, conversations=True)
    assert listed["gmail"] == listed["new cache.db"]
    with opened(built.corpora["new cache.db"]) as cache:
        (copies,) = cache.execute("SELECT count(*) FROM vault.messages").fetchone()
        (rowless,) = cache.execute(
            "SELECT count(*) FROM vault.messages v WHERE NOT EXISTS (SELECT 1 FROM "
            "server_messages s WHERE s.account = v.account AND s.identity = v.identity)"
        ).fetchone()
        assert rowless == sum(number % 6 < GONE_BY_NEW_CACHE for number in range(copies))
        (threaded,) = cache.execute(
            "SELECT count(*) FROM bodies b JOIN threads t ON t.id = b.thread "
            "WHERE t.gm_thrid = b.gm_thrid"
        ).fetchone()
        assert threaded == rowless


@pytest.mark.parametrize("name", CORPORA)
async def test_a_page_of_a_gmail_view_renders_in_under_16_ms(
    built: Built,
    name: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In the All and Vault scopes, every page down INBOX and the label, and up to 300 back up
    from their ends, is read and drawn in under 16 ms at p95 and at the median, each
    conversation once; jumps, and the count of a view's conversations, which read past every row
    before them, within #160's bound for a jump. Each walk down reads the same rows with the
    label tested first (#230) as with it tested after the thread, and in the Vault scope, which
    reads every copy, faster at the median."""
    corpus = built.corpora[name]
    timings: dict[str, list[float]] = {}
    before: dict[str, list[float]] = {}
    app = app_on(corpus)
    async with app.run_test(size=SCREEN) as pilot:
        await settle(pilot, seconds=60)
        messages = app.query_one(MessageList)
        width = messages.scrollable_content_region.width
        base = messages.rich_style

        def render(rows: list[Row], first: int) -> None:
            for index, row in enumerate(rows, first):
                for part in (0, 1):
                    messages._draw(row, index, part, width, base)

        gc.collect()  # What building the corpora left, which no run of the app carries.
        with opened(corpus) as cache:
            found = folders(cache)
            for view in VIEWS:
                source = found[view]
                for scope in SCOPES:
                    named = f"{view}, {scope} scope"
                    timings[f"{named}, counted"], known = counts(cache, source, scope)
                    down = timings[f"{named}, down by keyset"] = []
                    after = before[f"{named}, down by keyset"] = []
                    for _ in range(WALKS):
                        walk = walk_down(cache, source, scope, render)
                        down += walk.timings
                        with monkeypatch.context() as patched:
                            patched.setattr(listing, "_labeled", label_after_thread)
                            old = walk_down(cache, source, scope, render)
                        after += old.timings
                        assert walk.digest == old.digest, named  # The same rows.
                        assert walk.rows == known.rows, named
                    timings[f"{named}, up by keyset"] = walk_up(cache, source, scope, render)
                    timings[f"{named}, jumps by offset"] = jumps(
                        cache, source, scope, known, render
                    )
    with capsys.disabled():
        print(
            f"\n  a page of {PAGE_ROWS} rows of a view of the {name} corpus's "
            f"{GMAIL_SIZE:,}-message All Mail, read and drawn; {versions()}:"
        )
        for key, runs in timings.items():
            print(line(key, runs))
            if key in before:
                change = statistics.median(runs) / statistics.median(before[key]) - 1
                as_before = line("  the label after the thread, as before", before[key])
                print(f"{as_before} ({change:+.0%})")
    for key, runs in timings.items():
        if key.endswith(("jumps by offset", "counted")):
            assert p95(runs) < JUMP_TARGET, key
            continue
        assert p95(runs) < PAGE_TARGET, key
        assert statistics.median(runs) < PAGE_TARGET, key
    for key, runs in before.items():
        if "vault scope" in key:
            assert statistics.median(timings[key]) < statistics.median(runs), key
