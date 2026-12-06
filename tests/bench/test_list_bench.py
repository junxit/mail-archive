"""Benchmarks for the message list (#7): a page of a 100,000-message folder renders in under
16 ms (D15), memory doesn't grow with the folder however far the list scrolls, and with a warm
cache the main screen is painted in under a second (D15), whether the app was left in the
folder, in All Inboxes or in a saved view (#132). And for Explorer (#11), which browses the
same folder: its year level shows with every count at once (#161), a view's as big as the
folder's within the same bound (#163), a month and a day level read faster by each group's own
dates than by their parent's (#347), and the first page of its 60,000 conversations shows well
inside the time the whole level took before (#161).

CI's bench job runs them (``uv run pytest -m bench``), over the corpus that
:mod:`tests.bench.list_corpus` builds: one folder of 100,000 generated messages.

A page renders as the list shows one it lacks: it is read, by keyset after the page before,
through :func:`mail_archive.core.listing.page`, with its rows' states, and each of its rows'
two lines is drawn as the list draws it. Each timing is of one page, warm. The list shows each
conversation once (#10), so its pages are read that way, each row with its conversation's
messages, and so are the ungrouped pages that Explorer's groups and saved views read.

Explorer's levels show as the tree shows them: a page of groups is read, each with its emails,
how many are in the vault and how many are unread, in the one read
(:func:`mail_archive.core.explorer.page`), and drawn. The year level is one page, read beside
the per-row form it was counted by before #227, on the same runner, with the domains reported
beside it; the busiest year's months, and that year's busiest month's days, are each read
beside the read by their parent's range of dates that #347 replaced, in which each group read
all of its parent's rows, on the same runner; the conversations are tens of thousands, read a
page at a time, and the whole level, read unpaged (:func:`mail_archive.core.explorer.groups`),
is reported beside the first page.
"""

import asyncio
import dataclasses
import gc
import sqlite3
import statistics
import time
import tracemalloc
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from datetime import UTC, tzinfo
from pathlib import Path

import pytest
from textual import events

from mail_archive.config import load_config
from mail_archive.core import explorer, listing, ui_state, views
from mail_archive.core import search as search_module
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.explorer import Mode
from mail_archive.core.listing import Matching, Scope
from mail_archive.core.search import parse_query
from mail_archive.core.state import (
    SERVER_IN_VAULT,
    SERVER_IN_VAULT_PROVENANCE_FIRST,
    Place,
    attach_vault,
)
from mail_archive.core.vault import open_vault
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.widgets.explorer import ExplorerTree, counts_text, label_of
from mail_archive.tui.widgets.message_list import MAX_PAGES, PAGE_ROWS, MessageList
from mail_archive.tui.widgets.sidebar import AllInboxes
from tests.bench.list_corpus import SIZE, Corpus, build_corpus
from tests.tui.helpers import NOW, settle
from tests.tui.helpers import SIZE as SCREEN

pytestmark = pytest.mark.bench

#: D15's target for a page of a 100,000-row folder.
PAGE_TARGET = 0.016

#: #160's bound for a jump through the conversations, at p95, which D15's target leaves out: a
#: jump reads past every conversation before it, working each vault row's thread out once. About
#: twice the p95 measured in CI's bench job with #160, 147 ms; 148 to 168 ms before it
#: (2026-11-29).
JUMP_TARGET = 0.300

#: D15's target for startup with a warm cache.
STARTUP_TARGET = 1.0

#: The bound for Explorer's year level of a 100,000-message folder, read with every count of
#: each year (#161). #11's target, 100 ms, was for the emails and unread alone, how many were in
#: the vault following in a second read of about 120 ms in CI; the one read costs about the
#: two, the test of each server row for a vault copy being most of it. Tested provenance first
#: (#227), CI's bench job took a median of 164.2 ms in the All scope, p95 167.2 ms, on
#: 2026-12-05, against 180.3 ms by the per-row form in the same run; #11's runs saw slow
#: runners take up to about 1.9 times a typical one's, so the bound is twice that median.
YEAR_LEVEL_TARGET = 0.330

#: How many times the year level is timed in each scope, warm.
YEAR_RUNS = 20

#: How many times a month and a day level are timed in each scope, each way, warm: few, as CI's
#: bench job is near its limit, and the two ways are several times apart.
LEVEL_RUNS = 5

#: How long the whole level of the folder's 60,000 conversations took before #161, read at once
#: without how many of each were in the vault (#141's Known limits), and the share of it that
#: its first page must show within, every count of each known: well inside it.
WHOLE_LEVEL_BEFORE = 0.390
FIRST_PAGE_SHARE = 0.1

#: How many times a page of conversations is timed in each scope, warm.
PAGE_RUNS = 20

#: How much memory may grow while the list scrolls from a tenth of the way down to the end:
#: a few pages' worth, whatever the folder holds.
GROWTH_LIMIT = 2 * 1024 * 1024


@pytest.fixture(scope="module")
def corpus(tmp_path_factory: pytest.TempPathFactory) -> Corpus:
    """Build the corpus once for the module.

    Returns:
        The corpus.
    """
    root = tmp_path_factory.mktemp("list-bench")
    started = time.perf_counter()
    built = build_corpus(root)
    print(f"\nbuilt the {SIZE:,}-message folder in {time.perf_counter() - started:.0f} s")
    return built


@pytest.fixture(scope="module")
def cache(corpus: Corpus) -> Iterator[sqlite3.Connection]:
    """The corpus's cache, with its vault attached.

    Yields:
        The connection.
    """
    with closing(connect(corpus.backends.data_dir / CACHE_FILE, CACHE)) as connection:
        with attach_vault(connection, open_vault(corpus.backends.default_vault)):
            yield connection


def app_on(corpus: Corpus) -> MailArchiveApp:
    """The app on the corpus, with the tests' clock, and no live updates: the corpus has no
    server. It indexes at the start (#94), as a run of ``mail-archive`` does."""
    backends = corpus.backends
    config = load_config(backends.config_path, default_vault=backends.default_vault, required=True)
    return MailArchiveApp(backends, config, now=lambda: NOW, tz=UTC, live=False)


def p95(runs: list[float]) -> float:
    """The 95th percentile of some timings."""
    ordered = sorted(runs)
    return ordered[round(len(ordered) * 0.95) - 1]


def report(name: str, runs: list[float]) -> None:
    """Print some timings' median, p95 and slowest."""
    print(
        f"    {name:<46} {len(runs):5} pages: median {statistics.median(runs) * 1000:5.2f} ms, "
        f"p95 {p95(runs) * 1000:5.2f} ms, slowest {max(runs) * 1000:6.2f} ms"
    )


async def test_a_page_of_a_100000_message_folder_renders_in_under_16_ms(
    corpus: Corpus, cache: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """In each scope, every page down the folder, and back up from its end, is read and drawn
    in under 16 ms at p95 and at the median, as the list reads it, each conversation once, and
    each row on its own; jumps, which read past every row before them, are held to a bound of
    their own (#160)."""
    app = app_on(corpus)
    async with app.run_test(size=SCREEN) as pilot:
        await settle(pilot, seconds=60)
        messages = app.query_one(MessageList)
        source = app.folder.source if app.folder is not None else None
        assert source is not None
        grouped = listing.size(cache, source, Scope.ALL, conversations=True)
        assert messages.rows == grouped.rows < SIZE  # A conversation once, in a row.
        width = messages.scrollable_content_region.width
        base = messages.rich_style

        def render(rows: list[listing.Row], first: int) -> None:
            for index, row in enumerate(rows, first):
                for part in (0, 1):
                    messages._draw(row, index, part, width, base)

        timings: dict[str, list[float]] = {}
        for scope in Scope:
            for conversations in (True, False):
                how = "conversations" if conversations else "rows"
                down = timings[f"{scope} scope, {how}, down by keyset"] = []
                edge = None
                index = 0
                while True:
                    start = time.perf_counter()
                    rows = listing.page(
                        cache,
                        source,
                        scope,
                        after=edge,
                        limit=PAGE_ROWS,
                        conversations=conversations,
                    )
                    render(rows, index)
                    down.append(time.perf_counter() - start)
                    if len(rows) < PAGE_ROWS:
                        break
                    edge, index = rows[-1].edge, index + len(rows)
                up = timings[f"{scope} scope, {how}, up by keyset"] = []
                rows = listing.last_page(
                    cache, source, scope, limit=PAGE_ROWS, conversations=conversations
                )
                for _ in range(300):
                    start = time.perf_counter()
                    rows = listing.page(
                        cache,
                        source,
                        scope,
                        before=rows[0].edge,
                        limit=PAGE_ROWS,
                        conversations=conversations,
                    )
                    render(rows, 0)
                    up.append(time.perf_counter() - start)
                    if len(rows) < PAGE_ROWS:
                        break
        jumps = timings["all scope, conversations, jumps by offset"] = []
        for offset in range(0, grouped.rows, max(1, grouped.rows // 20)):
            start = time.perf_counter()
            rows = listing.page(
                cache, source, Scope.ALL, offset=offset, size=grouped, conversations=True
            )
            render(rows, offset)
            jumps.append(time.perf_counter() - start)
    with capsys.disabled():
        print(f"\n  a page of {PAGE_ROWS} rows of the {SIZE:,}-message folder, read and drawn:")
        for name, runs in timings.items():
            report(name, runs)
    for name, runs in timings.items():
        if "jumps" in name:
            assert p95(runs) < JUMP_TARGET, name
            continue
        assert p95(runs) < PAGE_TARGET, name
        assert statistics.median(runs) < PAGE_TARGET, name


async def test_memory_stays_flat_however_far_the_list_scrolls(
    corpus: Corpus, capsys: pytest.CaptureFixture[str]
) -> None:
    """Scrolled from a tenth of the way down to the end, a page at a time and then in jumps,
    the list keeps at most a few pages of rows, and memory grows by less than a few pages'
    worth: it doesn't grow with the folder."""
    app = app_on(corpus)
    async with app.run_test(size=SCREEN) as pilot:
        await settle(pilot, seconds=60)
        messages = app.query_one(MessageList)
        total = messages.rows  # Its conversations, each once (#10).
        assert total > SIZE // 10
        tracemalloc.start()
        try:
            most = 0

            async def visit(index: int) -> None:
                nonlocal most
                messages.move_to(index)
                await settle(pilot, seconds=30)
                assert messages.current is not None
                most = max(most, messages.cached_rows)

            for index in range(0, total // 10, PAGE_ROWS):  # A tenth, a page at a time.
                await visit(index)
            # What is kept, not what waits for the collector: the thread view (#10) keeps
            # its cards, but drops a body's widgets that the next one doesn't take.
            gc.collect()
            tenth, _ = tracemalloc.get_traced_memory()
            for index in range(total // 10, total, total // 50):  # The rest, in jumps.
                await visit(index)
            for index in range(total - 20 * PAGE_ROWS, total, PAGE_ROWS):  # The end, by pages.
                await visit(index)
            await visit(total - 1)
            gc.collect()
            end, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    with capsys.disabled():
        print(
            f"\n  scrolling the {SIZE:,}-message folder: {tenth / 1024:,.0f} KiB traced a tenth "
            f"of the way down, {end / 1024:,.0f} KiB at the end (peak {peak / 1024:,.0f} KiB); "
            f"at most {most:,} rows cached"
        )
    assert most <= MAX_PAGES * PAGE_ROWS
    assert end - tenth < GROWTH_LIMIT


@pytest.mark.parametrize("left", ["the folder", "All Inboxes", "a view"])
async def test_with_a_warm_cache_the_main_screen_is_painted_in_under_a_second(
    corpus: Corpus,
    cache: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    left: str,
) -> None:
    """From the app's start to its main screen painted: the sidebar filled, the folder's
    first page drawn, the reader showing its first message, and the header's counts. Left in
    All Inboxes, or in a view (#132), the start opens there: All Inboxes' first page, or what
    the view, Starred, finds, once its search has run. The first run warms the cache; the next
    five are timed. Each start's indexing (#94) runs, and finds nothing to index, so it reads no
    vault file."""
    reads: list[Path] = []
    real_read = search_module.read_file

    def read_file(path: Path) -> bytes:
        reads.append(path)
        return real_read(path)

    monkeypatch.setattr(search_module, "read_file", read_file)
    starred = next(view.id for view in views.views(cache) if view.name == "Starred")
    place = {"the folder": None, "All Inboxes": ui_state.ALL_INBOXES, "a view": starred}[left]
    ui_state.keep_left_in(cache, place)
    timings: dict[str, list[float]] = {"first page": [], "everything, counts included": []}
    try:
        for run in range(6):
            started = time.perf_counter()
            app = app_on(corpus)
            async with app.run_test(size=SCREEN) as pilot:
                messages = app.query_one(MessageList)
                while messages.current is None:
                    assert time.perf_counter() - started < 60, "the first page never showed"
                    await asyncio.sleep(0.001)
                await pilot.pause()
                first = time.perf_counter() - started
                await settle(pilot, seconds=60)
                everything = time.perf_counter() - started
                assert app._indexed, "the start's indexing didn't run"
                shown = app._view_shown()
                assert (shown.id if shown is not None else None) == (
                    starred if left == "a view" else None
                )
                assert isinstance(app.folder, AllInboxes) is (left == "All Inboxes")
            if run:
                timings["first page"].append(first)
                timings["everything, counts included"].append(everything)
    finally:
        ui_state.keep_left_in(cache, None)  # The other benchmarks open the folder.
    with capsys.disabled():
        print(f"\n  startup on the {SIZE:,}-message folder, warm, left in {left}:")
        for name, runs in timings.items():
            print(
                f"    {name:<28} median {statistics.median(runs) * 1000:6.0f} ms, "
                f"slowest {max(runs) * 1000:6.0f} ms"
            )
    for name, runs in timings.items():
        assert max(runs) < STARTUP_TARGET, name
    assert reads == []


def per_row(cache: sqlite3.Connection, side: object) -> str:
    """Test a level's server rows for a vault copy as #161 did: by the List's test, in its own
    order, whatever the level holds."""
    return SERVER_IN_VAULT


def by_parents_range(
    source: listing.Listed, mode: Mode, path: Sequence[str], tz: tzinfo | None
) -> listing.Listed:
    """Keep a level to its parent group's rows as before #347: by the parent's range of dates as
    SQLite can seek it, which it seeks in place of each group's own, reading all of the parent's
    rows for each group."""
    return listing.kept_to(source, explorer.within(mode, path, tz=tz))


def read_and_draw(
    cache: sqlite3.Connection,
    source: listing.Source,
    scope: Scope,
    mode: Mode,
    monkeypatch: pytest.MonkeyPatch,
    level_in_vault: Callable[[sqlite3.Connection, object], str],
    parent: tuple[str, ...] = (),
    within_source: Callable[..., listing.Listed] = explorer._within_source,
    *,
    days: bool = False,
) -> tuple[float, list[explorer.Group]]:
    """Read a level of Explorer and draw its lines, as the tree shows a level, testing its
    server rows for a vault copy by the form a level's choice gives, and keeping a level below
    the top to its parent group's rows by the form given: Explorer's own by default.

    Returns:
        How long it took, in seconds, and the groups.
    """
    monkeypatch.setattr(explorer, "_level_in_vault", level_in_vault)
    monkeypatch.setattr(explorer, "_within_source", within_source)
    start = time.perf_counter()
    found = explorer.groups(cache, source, scope, mode, parent, days=days, tz=UTC)
    drawn = [f"{label_of(group)} {counts_text(group)}" for group in found]
    elapsed = time.perf_counter() - start
    assert len(drawn) == len(found)
    return elapsed, found


async def test_a_100000_message_folder_shows_its_explorer_year_level_with_every_count(
    corpus: Corpus,
    cache: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In each scope, Explorer's year level of the 100,000-message folder is counted and drawn
    under :data:`YEAR_LEVEL_TARGET` at the median and at p95, warm, as the tree shows a level:
    its groups with every count, their emails, how many are in the vault and how many unread,
    in one read (#161).

    Each read is followed by one that tests the server rows for a vault copy by the List's test
    in its own order, as #161 counted (:data:`~mail_archive.core.state.SERVER_IN_VAULT`), so
    that both are timed on the same runner, a run of each in turn: the order Explorer chooses
    for a level (#227), provenance first in this folder, whose copies were archived from it,
    reads the year level faster wherever it has server rows, and both give the same groups. The
    domains, the sender level's top, are timed and reported beside it, each way. The TUI's time
    from `v` to the years on the screen is reported, which adds the key, the layout and the data
    thread's queue to the reading, as the page benchmark's timings don't."""
    (source,) = [
        folder.source for folder in listing.account_folders(cache, "work") if folder.source
    ]
    chosen = explorer._level_in_vault
    (server,) = explorer._level_sides(source, Scope.SERVER, Mode.DATE, (), UTC)
    assert chosen(cache, server) == SERVER_IN_VAULT_PROVENANCE_FIRST
    timings: dict[str, list[float]] = {}
    by_rows: dict[str, list[float]] = {}
    for mode, level, count in ((Mode.DATE, "year level", YEAR_RUNS), (Mode.SENDER, "domains", 10)):
        for scope in Scope:
            name = f"{scope} scope, {level}"
            new = timings[name] = []
            old = by_rows[name] = []
            read_and_draw(cache, source, scope, mode, monkeypatch, chosen)  # Warm.
            for _ in range(count):
                elapsed, found = read_and_draw(cache, source, scope, mode, monkeypatch, chosen)
                new.append(elapsed)
                elapsed, by_row = read_and_draw(cache, source, scope, mode, monkeypatch, per_row)
                old.append(elapsed)
            monkeypatch.setattr(explorer, "_level_in_vault", chosen)
            assert found == by_row, name
            if mode is Mode.DATE:
                assert len(found) >= 4, scope  # The corpus spans four years.
                emails = sum(group.counts.emails for group in found)
                assert emails == listing.size(cache, source, scope).rows
                assert sum(group.counts.in_vault for group in found) > 0, scope
    shown: list[float] = []
    app = app_on(corpus)
    async with app.run_test(size=SCREEN) as pilot:
        await settle(pilot, seconds=60)
        tree = app.query_one(ExplorerTree)
        for run in range(6):
            # As Pilot presses a key, but waiting only for the years, not for the app to be
            # idle.
            event = events.Key("v", "v")
            event.set_sender(app)
            started = time.perf_counter()
            app.post_message(event)
            while tree.lines < 4 or not tree.display:
                assert time.perf_counter() - started < 10, "the year level never showed"
                await asyncio.sleep(0.001)
            if run:  # The first warms the tree's widgets.
                shown.append(time.perf_counter() - started)
            await settle(pilot, seconds=60)
            await pilot.press("v")
            await settle(pilot, seconds=60)

    def line(name: str, runs: list[float]) -> str:
        return (
            f"    {name:<40} median {statistics.median(runs) * 1000:6.1f} ms, "
            f"p95 {p95(runs) * 1000:6.1f} ms, slowest {max(runs) * 1000:6.1f} ms"
        )

    with capsys.disabled():
        print(f"\n  Explorer's year level and domains of the {SIZE:,}-message folder, every count:")
        for name, runs in timings.items():
            old = by_rows[name]
            change = statistics.median(runs) / statistics.median(old) - 1
            print(line(name, runs))
            print(f"{line('  by the per-row form', old)} ({change:+.0%})")
        print(line("the TUI, from v to the year level", shown))
    for scope in Scope:
        name = f"{scope} scope, year level"
        runs = timings[name]
        assert statistics.median(runs) < YEAR_LEVEL_TARGET, name
        assert p95(runs) < YEAR_LEVEL_TARGET, name
        if scope is not Scope.VAULT:  # Which lists no server rows to test.
            assert statistics.median(runs) < statistics.median(by_rows[name]), name


def test_a_100000_message_folders_month_and_day_levels_read_each_group_by_its_own_dates(
    cache: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In each scope, Explorer's month level of the 100,000-message folder's busiest year, and
    the day level of that year's busiest month, are counted and drawn, warm, as the tree shows a
    level: every count of each group, each group read by its own range of dates (#347).

    Each read is followed by one that keeps the level to its parent group's range of dates as
    SQLite can seek it, as before #347 (:func:`by_parents_range`), so that both are timed on the
    same runner, a run of each in turn: SQLite seeks the parent's range then, and reads all of
    its rows for each group. Both give the same groups, which hold the parent's emails, and each
    level reads faster by its groups' own ranges, in every scope. Neither level has a bound of
    its own: each reads its parent's rows once, which the year level reads with all the others,
    within its bound (:data:`YEAR_LEVEL_TARGET`)."""
    started = time.perf_counter()
    (source,) = [
        folder.source for folder in listing.account_folders(cache, "work") if folder.source
    ]
    chosen = explorer._level_in_vault

    def busiest(parent: tuple[str, ...]) -> tuple[str, ...]:
        """The path of a level's group with the most mail, in the All scope."""
        level = explorer.groups(cache, source, Scope.ALL, Mode.DATE, parent, days=True, tz=UTC)
        dated = [group for group in level if group.key != explorer.UNDATED]
        return max(dated, key=lambda group: group.counts.emails).path

    year = busiest(())
    month = busiest(year)
    timings: dict[str, list[float]] = {}
    by_parent: dict[str, list[float]] = {}
    for level, parent in ((f"months of {year[-1]}", year), (f"days of {month[-1]}", month)):
        for scope in Scope:
            name = f"{scope} scope, {level}"
            new = timings[name] = []
            old = by_parent[name] = []
            read_and_draw(cache, source, scope, Mode.DATE, monkeypatch, chosen, parent, days=True)
            for _ in range(LEVEL_RUNS):
                elapsed, found = read_and_draw(
                    cache, source, scope, Mode.DATE, monkeypatch, chosen, parent, days=True
                )
                new.append(elapsed)
                elapsed, before = read_and_draw(
                    cache,
                    source,
                    scope,
                    Mode.DATE,
                    monkeypatch,
                    chosen,
                    parent,
                    by_parents_range,
                    days=True,
                )
                old.append(elapsed)
            assert found == before, name
            assert len(found) > 1, name
            kept = listing.kept_to(source, explorer.within(Mode.DATE, parent, tz=UTC))
            emails = sum(group.counts.emails for group in found)
            assert emails == listing.size(cache, kept, scope).rows, name
    spent = time.perf_counter() - started

    def line(name: str, runs: list[float]) -> str:
        return (
            f"    {name:<40} median {statistics.median(runs) * 1000:6.1f} ms, "
            f"p95 {p95(runs) * 1000:6.1f} ms, slowest {max(runs) * 1000:6.1f} ms"
        )

    with capsys.disabled():
        print(f"\n  Explorer's month and day levels of the {SIZE:,}-message folder, every count:")
        for name, runs in timings.items():
            old = by_parent[name]
            change = statistics.median(runs) / statistics.median(old) - 1
            print(line(name, runs))
            print(f"{line("  by the parent's range", old)} ({change:+.0%})")
        print(f"    {spent:.1f} s in all, both ways")
    for name, runs in timings.items():
        assert statistics.median(runs) < statistics.median(by_parent[name]), name


#: A view as big as the folder: its query finds each of the folder's messages, in each scope.
WHOLE_FOLDER_VIEW = "in:inbox"


def test_a_views_year_level_reads_inside_the_bound_of_a_folders_of_its_size(
    corpus: Corpus, cache: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """In each scope, Explorer's year level of a view that finds each of the 100,000-message
    folder's messages, as many as the folder's level holds, is counted and drawn under the
    folder's bound (:data:`YEAR_LEVEL_TARGET`) at the median and at p95, warm, with every count
    of each year, through the same statements as the folder's (#163). The default views' year
    levels, which find fewer, are reported beside it."""
    (source,) = [
        folder.source for folder in listing.account_folders(cache, "work") if folder.source
    ]
    backends = corpus.backends
    config = load_config(backends.config_path, default_vault=backends.default_vault, required=True)
    me = tuple(config.addresses)

    def view_of(query: str) -> Matching:
        return Matching(parse_query(query), me=me, now=NOW, tz=UTC)

    whole = view_of(WHOLE_FOLDER_VIEW)
    timings: dict[str, list[float]] = {}
    for scope in Scope:
        size = listing.size(cache, source, scope).rows
        assert listing.size(cache, whole, scope).rows == size, scope  # The folder's size.
        explorer.groups(cache, whole, scope, Mode.DATE, tz=UTC)  # Warm.
        runs = timings[f"{scope} scope, {WHOLE_FOLDER_VIEW}"] = []
        for _ in range(YEAR_RUNS):
            start = time.perf_counter()
            years = explorer.groups(cache, whole, scope, Mode.DATE, tz=UTC)
            drawn = [f"{label_of(group)} {counts_text(group)}" for group in years]
            runs.append(time.perf_counter() - start)
        assert len(drawn) >= 4, scope  # The corpus spans four years.
        assert sum(group.counts.emails for group in years) == size, scope
        assert years == explorer.groups(cache, source, scope, Mode.DATE, tz=UTC), scope
    reported: dict[str, list[float]] = {}
    for view in views.views(cache):
        mail = view_of(view.query)
        explorer.groups(cache, mail, Scope.ALL, Mode.DATE, tz=UTC)  # Warm.
        runs = reported[f"all scope, {view.name} ({view.query})"] = []
        for _ in range(5):
            start = time.perf_counter()
            explorer.groups(cache, mail, Scope.ALL, Mode.DATE, tz=UTC)
            runs.append(time.perf_counter() - start)
    # A view's conversations are found from every row's, which no index by thread covers: its
    # first page is reported, and is the folder's, each conversation saying its account.
    runs = reported[f"all scope, {WHOLE_FOLDER_VIEW}, first page of conversations"] = []
    for _ in range(3):
        start = time.perf_counter()
        page = explorer.page(cache, whole, Scope.ALL, Mode.CONVERSATION)
        runs.append(time.perf_counter() - start)
    folder_page = explorer.page(cache, source, Scope.ALL, Mode.CONVERSATION)
    assert [dataclasses.replace(group, account=None) for group in page.groups] == list(
        folder_page.groups
    )
    assert {group.account for group in page.groups} == {"work"} and page.more
    with capsys.disabled():
        print(f"\n  a view's year level, as big as the {SIZE:,}-message folder, every count:")
        for name, runs in {**timings, **reported}.items():
            print(
                f"    {name:<52} median {statistics.median(runs) * 1000:6.1f} ms, "
                f"p95 {p95(runs) * 1000:6.1f} ms, slowest {max(runs) * 1000:6.1f} ms"
            )
    for name, runs in timings.items():
        assert statistics.median(runs) < YEAR_LEVEL_TARGET, name
        assert p95(runs) < YEAR_LEVEL_TARGET, name


async def test_the_first_page_of_60000_conversations_shows_well_inside_the_whole_levels_time(
    corpus: Corpus, cache: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """In each scope, the first page of the folder's conversations, about 60,000 in All, is read
    and drawn, warm, with every count of each, as the tree shows a page (#161): at the median
    and at p95, well inside the whole level's time before (:data:`WHOLE_LEVEL_BEFORE`, of which
    :data:`FIRST_PAGE_SHARE`), and well inside the whole level read unpaged now, on the same
    runner. The whole level and the second page are reported, and so is the TUI's time from
    `b` to the conversations on the screen."""
    (source,) = [
        folder.source for folder in listing.account_folders(cache, "work") if folder.source
    ]
    timings: dict[str, list[float]] = {}
    reported: dict[str, list[float]] = {}
    wholes: dict[Scope, float] = {}
    for scope in Scope:
        explorer.page(cache, source, scope, Mode.CONVERSATION)  # Warm.
        first = timings[f"{scope} scope, first page"] = []
        for _ in range(PAGE_RUNS):
            start = time.perf_counter()
            page = explorer.page(cache, source, scope, Mode.CONVERSATION)
            drawn = [f"{label_of(group)} {counts_text(group)}" for group in page.groups]
            first.append(time.perf_counter() - start)
        assert len(drawn) == explorer.PAGE and page.more, scope
        second = reported[f"{scope} scope, second page"] = []
        for _ in range(PAGE_RUNS):
            start = time.perf_counter()
            after = page.groups[-1]
            more = explorer.page(cache, source, scope, Mode.CONVERSATION, after=after)
            drawn = [f"{label_of(group)} {counts_text(group)}" for group in more.groups]
            second.append(time.perf_counter() - start)
        whole = reported[f"{scope} scope, whole level, unpaged"] = []
        for _ in range(3):
            start = time.perf_counter()
            level = explorer.groups(cache, source, scope, Mode.CONVERSATION)
            whole.append(time.perf_counter() - start)
        wholes[scope] = statistics.median(whole)
        assert level[: 2 * explorer.PAGE] == [*page.groups, *more.groups], scope
        assert len(level) > (60_000 if scope is Scope.ALL else explorer.PAGE * 2), scope
    shown: list[float] = []
    app = app_on(corpus)
    async with app.run_test(size=SCREEN) as pilot:
        await settle(pilot, seconds=60)
        await pilot.press("v", "b")  # By sender.
        await settle(pilot, seconds=60)
        tree = app.query_one(ExplorerTree)
        for run in range(6):
            # By conversation, waiting only for its first page, not for the app to be idle.
            event = events.Key("b", "b")
            event.set_sender(app)
            started = time.perf_counter()
            app.post_message(event)
            while tree.mode is not Mode.CONVERSATION or not tree.lines:
                assert time.perf_counter() - started < 10, "the conversations never showed"
                await asyncio.sleep(0.001)
            if run:  # The first warms the tree's widgets.
                shown.append(time.perf_counter() - started)
            await settle(pilot, seconds=60)
            await pilot.press("b", "b")  # By date, then by sender again.
            await settle(pilot, seconds=60)
    reported["the TUI, from b to the conversations"] = shown
    with capsys.disabled():
        print(f"\n  Explorer's conversations of the {SIZE:,}-message folder, every count:")
        for name, runs in {**timings, **reported}.items():
            print(
                f"    {name:<40} median {statistics.median(runs) * 1000:6.1f} ms, "
                f"p95 {p95(runs) * 1000:6.1f} ms, slowest {max(runs) * 1000:6.1f} ms"
            )
    for scope in Scope:
        name = f"{scope} scope, first page"
        runs = timings[name]
        assert statistics.median(runs) < WHOLE_LEVEL_BEFORE * FIRST_PAGE_SHARE, name
        assert p95(runs) < WHOLE_LEVEL_BEFORE * FIRST_PAGE_SHARE, name
        assert statistics.median(runs) < wholes[scope] * FIRST_PAGE_SHARE, name


def test_the_corpus_is_one_folder_with_every_state(cache: sqlite3.Connection) -> None:
    """The timings cover what the list reads: 100,000 rows in one folder, server only, in the
    vault, and only copy."""
    (folders,) = cache.execute("SELECT count(*) FROM folders WHERE listed = 1").fetchone()
    assert folders == 1
    (gone,) = cache.execute(
        "SELECT count(*) FROM vault.messages WHERE server_gone_at IS NOT NULL"
    ).fetchone()
    assert gone > 4_000
    (source,) = [
        folder.source for folder in listing.account_folders(cache, "work") if folder.source
    ]
    places = {row.state.place for row in listing.page(cache, source, Scope.ALL, limit=500)}
    places |= {row.state.place for row in listing.last_page(cache, source, Scope.ALL, limit=500)}
    assert places == set(Place)
