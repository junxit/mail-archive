"""Explorer's groups and counts (#11), against the demo mailbox.

Every level of every mode, in every scope, is checked against the List's own rows, each message
on its own (:func:`mail_archive.core.listing.page`): bucketed in Python, by INTERNALDATE in the
time zone, by the sender's address, or by thread, and counted from each row's state and flags.
So Explorer's counts are the List's for the same scope, and each group's rows, which the TUI
lists and archives, are the List's rows in it.

A level read a page at a time by keyset (#161) gives the groups of an unpaged read, in its
order, with its counts, every count in the read that finds a group; and a level of
conversations orders and labels each by its newest message as the List shows the conversation,
ties at a page's edge included.

A level of dates holds the List's rows bucketed by date, however many years it spans (#162):
its years run between the first and last dates of the rows it lists, and it reads them all
without a term of a compound SELECT each, so a folder dated from year 1 to today browses. At
the calendar's edges (#282), mail dated 9999-12-31, or at a moment the zone's calendar can't
hold, before 0001-01-01 or past 9999-12-31 there, is in the first or last day's groups, which
reach the earliest and latest moments; and December 9999's days read, its 31st starting where
the local zone starts it (#374). Each group of a month or day level is sought by its own range
of dates alone, on each side, not by its parent's (#347).
"""

import dataclasses
import re
import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from mail_archive.core import explorer, listing
from mail_archive.core.conversations import VAULT_THREAD
from mail_archive.core.db import CACHE, CACHE_FILE, transaction
from mail_archive.core.db import connect as connect_database
from mail_archive.core.explorer import UNDATED, Group, Mode, Position
from mail_archive.core.listing import SERVER, Matching, Row, Scope, Source, Unified
from mail_archive.core.search import parse_query
from mail_archive.core.state import (
    SERVER_IN_VAULT_IDENTITY_FIRST,
    SERVER_IN_VAULT_PROVENANCE_FIRST,
    Place,
    attach_vault,
)
from mail_archive.core.vault import open_vault, retire_account
from mail_archive.demo.mailbox import DemoMailbox
from tests.conftest import copy_demo

#: A zone west of UTC with no daylight saving time, so that midnight falls elsewhere than UTC's.
WEST = timezone(timedelta(hours=-7))

#: The time zones the counts are checked in.
ZONES = [UTC, WEST]


@pytest.fixture(scope="module")
def cache(demo_mailbox: DemoMailbox) -> Iterator[sqlite3.Connection]:
    """The demo's header cache, with its vault.db attached.

    Yields:
        The connection.
    """
    path = demo_mailbox.backends.data_dir / CACHE_FILE
    with closing(connect_database(path, CACHE)) as connection:
        with attach_vault(connection, open_vault(demo_mailbox.vault_root)):
            yield connection


@pytest.fixture(scope="module")
def sources(cache: sqlite3.Connection) -> dict[tuple[str, str], Source]:
    """Every folder with mail of both demo accounts, by account and name.

    Returns:
        The folders' sources.
    """
    return {
        (folder.account, folder.name): folder.source
        for account in ("personal", "work")
        for folder in listing.account_folders(cache, account)
        if folder.source is not None
    }


def listed(cache: sqlite3.Connection, source: Source, scope: Scope) -> list[Row]:
    """Read every row the List lists for a folder in a scope, each message on its own, a page
    at a time by keyset, as the TUI's list reads them."""
    rows: list[Row] = []
    edge = None
    while True:
        found = listing.page(cache, source, scope, after=edge, limit=200)
        rows += found
        if len(found) < 200:
            return rows
        edge = found[-1].edge


def tally(rows: list[Row]) -> tuple[int, int, int]:
    """Count rows as a group's counts do: messages, those in the vault, those unread."""
    in_vault = sum(row.state.place in (Place.IN_VAULT, Place.ONLY_COPY) for row in rows)
    return len(rows), in_vault, sum(row.unread for row in rows)


def shown(group: Group) -> tuple[int, int, int]:
    """A group's counts, as its line shows them."""
    return group.counts.emails, group.counts.in_vault, group.counts.unread


def threads(cache: sqlite3.Connection, rows: list[Row]) -> dict[tuple[int, int], int | None]:
    """Each row's thread, read on its own: a server row's, and a vault copy's by its server
    rows (#10)."""
    found: dict[tuple[int, int], int | None] = {}
    for row in rows:
        if row.kind == SERVER:
            (thread,) = cache.execute(
                "SELECT thread FROM server_messages WHERE id = ?", (row.id,)
            ).fetchone()
        else:
            (thread,) = cache.execute(
                f"SELECT {VAULT_THREAD} FROM vault.messages v "  # noqa: S608 - a constant
                "JOIN vault.folders vf ON vf.id = v.folder_id WHERE v.id = ?",
                (row.id,),
            ).fetchone()
        found[row.kind, row.id] = thread
    return found


def key_of(
    row: Row,
    mode: Mode,
    level: int,
    tz: tzinfo,
    thread: int | None,
    retired: bool,
) -> str:
    """The key a row has at a level, worked out in Python from the row the List shows."""
    if mode is Mode.DATE:
        if row.internal_date is None:
            return UNDATED
        when = datetime.fromtimestamp(row.internal_date, tz)
        month = f"{when.year}-{when.month:02d}"  # A year before 1000 has fewer digits.
        return [f"{when.year}", month, f"{month}-{when.day:02d}"][level]
    if mode is Mode.SENDER:
        address = row.from_address or ""
        if level == 0:
            return address.rpartition("@")[2] if "@" in address else ""
        return address
    if retired:
        return f"v{row.id}"
    if thread is not None:
        return f"t{thread}"
    return f"{'s' if row.kind == SERVER else 'v'}{row.id}"


def walk(
    cache: sqlite3.Connection,
    source: Source,
    scope: Scope,
    mode: Mode,
    *,
    days: bool,
    tz: tzinfo,
) -> list[Group]:
    """Read every group of every level, top down, unpaged, with all its counts.

    Returns:
        The groups, each level after its parent.
    """
    found: list[Group] = []
    parents: list[tuple[str, ...]] = [()]
    while parents:
        parent = parents.pop(0)
        level = explorer.groups(cache, source, scope, mode, parent, days=days, tz=tz)
        found += level
        parents += [group.path for group in level if not group.leaf]
    return found


def paged(
    cache: sqlite3.Connection,
    source: Source,
    scope: Scope,
    mode: Mode,
    parent: tuple[str, ...] = (),
    *,
    limit: int,
    days: bool = False,
    tz: tzinfo = UTC,
) -> list[Group]:
    """Read a level a page at a time, each after the last group of the page before, as the
    tree reads it while the cursor moves down.

    Returns:
        Its groups, in the order read.
    """
    found: list[Group] = []
    after = None
    while True:
        page = explorer.page(
            cache, source, scope, mode, parent, after=after, limit=limit, days=days, tz=tz
        )
        found += page.groups
        if not page.more:
            return found
        assert len(page.groups) == limit, "a page with more after it is full"
        after = page.groups[-1]


def conversations_of(
    rows: list[Row], thread_of: dict[tuple[int, int], int | None], retired: bool
) -> list[tuple[str, int | None, str]]:
    """Work a folder's conversations out in Python from the List's rows, as the List shows
    each: at its first row in the List's order, which gives its newest INTERNALDATE and the
    subject it is labeled with, newest first, then by key.

    Returns:
        Each conversation's key, newest INTERNALDATE and label, in the level's order.
    """
    first: dict[str, Row] = {}
    for row in rows:  # The List's order: newest first, server first, then the newer row.
        first.setdefault(
            key_of(row, Mode.CONVERSATION, 0, UTC, thread_of[row.kind, row.id], retired), row
        )
    found = [(key, row.internal_date, row.subject or "(no subject)") for key, row in first.items()]
    return sorted(found, key=lambda each: (each[1] is None, -(each[1] or 0), each[0]))


def newest_first(key: str) -> tuple[bool, list[int]]:
    """Where a date group comes in its level, from its key alone: newest first, by its year,
    month and day as numbers, and mail without a date last."""
    if key == UNDATED:
        return True, []
    return False, [-int(part) for part in key.split("-")]


def date_groups(
    rows: list[Row], tz: tzinfo, *, days: bool
) -> dict[tuple[str, ...], list[tuple[str, tuple[int, int, int]]]]:
    """Work a folder's date groups out in Python from the List's rows, as Explorer's must be:
    each level's groups that hold mail, newest first and mail without a date last, each group's
    key with its counts.

    Returns:
        Each level's groups, by its parent's path, the top level's by ().
    """
    members: dict[tuple[str, ...], list[Row]] = {}
    for row in rows:
        levels = 1 if row.internal_date is None else explorer.depth(Mode.DATE, days=days)
        path = tuple(key_of(row, Mode.DATE, level, tz, None, False) for level in range(levels))
        for level in range(1, levels + 1):
            members.setdefault(path[:level], []).append(row)
    found: dict[tuple[str, ...], list[tuple[str, tuple[int, int, int]]]] = {(): []}
    for path in sorted(members, key=lambda path: [newest_first(key) for key in path]):
        found.setdefault(path[:-1], []).append((path[-1], tally(members[path])))
    return found


def check_dates(
    cache: sqlite3.Connection, source: Source, scope: Scope, tz: tzinfo, *, days: bool
) -> int:
    """Check that each level of a folder's date groups, read whole, gives what the List's rows
    bucketed by date in Python give: the same groups, in the same order, with the same counts,
    none missing.

    Returns:
        How many groups were checked.
    """
    expected = date_groups(listed(cache, source, scope), tz, days=days)
    for parent, groups in expected.items():
        found = explorer.groups(cache, source, scope, Mode.DATE, parent, days=days, tz=tz)
        assert [(group.key, shown(group)) for group in found] == groups, (
            source.name,
            scope,
            parent,
        )
    return sum(len(groups) for groups in expected.values())


def work_inbox(cache: sqlite3.Connection) -> Source:
    """The work account's INBOX, which has server rows, copies the server has too, and copies
    the server no longer has."""
    (source,) = [
        folder.source
        for folder in listing.account_folders(cache, "work")
        if folder.name == "INBOX" and folder.source is not None
    ]
    return source


def redate(
    cache: sqlite3.Connection, demo: DemoMailbox, dates: dict[tuple[int, int], int | None]
) -> None:
    """Give some rows of a demo's copy, by their side and id, another INTERNALDATE, or none:
    server rows in its header cache, vault copies in its vault.db."""
    with transaction(cache):
        cache.executemany(
            "UPDATE server_messages SET internal_date = ? WHERE id = ?",
            [(moment, row_id) for (kind, row_id), moment in dates.items() if kind == SERVER],
        )
    copies = [(moment, row_id) for (kind, row_id), moment in dates.items() if kind != SERVER]
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        with transaction(vault_db):
            vault_db.executemany("UPDATE messages SET internal_date = ? WHERE id = ?", copies)


def moment(year: int) -> int:
    """Midday on the first of July of a year, UTC, in Unix seconds: in that year in any zone."""
    return int(datetime(year, 7, 1, 12, tzinfo=UTC).timestamp())


@pytest.mark.parametrize("tz", ZONES, ids=["utc", "west"])
@pytest.mark.parametrize("scope", list(Scope))
def test_explorers_counts_equal_the_lists_for_the_same_scope(
    cache: sqlite3.Connection,
    sources: dict[tuple[str, str], Source],
    scope: Scope,
    tz: tzinfo,
) -> None:
    """In every folder of both accounts, every group of every level of every mode counts what
    the List lists in it, in the same scope: its messages, those in the vault, those unread.
    Every message the List lists is in exactly one group of each level, and a group's rows, as
    the TUI lists them, are the List's rows in it."""
    checked = Counter[Mode]()
    for source in sources.values():
        rows = listed(cache, source, scope)
        by_id = {(row.kind, row.id): row for row in rows}
        thread_of = threads(cache, rows)
        for mode, days in ((Mode.DATE, True), (Mode.DATE, False), (Mode.SENDER, False)) + (
            (Mode.CONVERSATION, False),
        ):
            groups = walk(cache, source, scope, mode, days=days, tz=tz)
            top = [group for group in groups if len(group.path) == 1]
            assert sum(group.counts.emails for group in top) == len(rows)
            for group in groups:
                level = len(group.path) - 1
                members = [
                    row
                    for row in rows
                    if all(
                        key_of(row, mode, depth, tz, thread_of[row.kind, row.id], source.retired)
                        == group.path[depth]
                        for depth in range(level + 1)
                    )
                ]
                assert shown(group) == tally(members), (source.name, mode, group.path)
                assert members, "a group holds mail"
                within = explorer.within(mode, group.path, tz=tz)
                kept = listed(cache, dataclasses.replace(source, within=within), scope)
                assert [(row.kind, row.id) for row in kept] == [
                    (row.kind, row.id) for row in members
                ]
                assert all(by_id[row.kind, row.id] == row for row in kept)
                checked[mode] += 1
            if mode is Mode.CONVERSATION:  # The List's conversations, each once, as it shows them.
                grouped = listing.size(cache, source, scope, conversations=True)
                assert len(top) == grouped.rows, source.name
                expected = conversations_of(rows, thread_of, source.retired)
                assert [(g.key, g.newest, g.label) for g in top] == expected, source.name
    assert all(checked[mode] for mode in Mode)


def test_date_groups_go_newest_first_with_mail_without_a_date_last(
    cache: sqlite3.Connection, sources: dict[tuple[str, str], Source]
) -> None:
    """Years run newest first, then months and days, and only a group that holds mail is
    listed; a day's label names it."""
    source = sources["work", "INBOX"]
    years = explorer.groups(cache, source, Scope.ALL, Mode.DATE, tz=UTC)
    assert [group.key for group in years] == sorted((g.key for g in years), reverse=True)
    assert all(not group.leaf for group in years)
    months = explorer.groups(cache, source, Scope.ALL, Mode.DATE, years[0].path, tz=UTC)
    assert months and all(group.leaf for group in months)
    assert [group.key for group in months] == sorted((g.key for g in months), reverse=True)
    assert months[0].label in {datetime(2026, month, 1).strftime("%B") for month in range(1, 13)}
    days = explorer.groups(cache, source, Scope.ALL, Mode.DATE, months[0].path, days=True, tz=UTC)
    assert days and all(group.leaf for group in days)
    year, month, day = (int(part) for part in days[0].key.split("-"))
    assert days[0].label == f"{datetime(year, month, day):%A} {day}"
    assert explorer.groups(cache, source, Scope.ALL, Mode.DATE, months[0].path, tz=UTC) == []


@pytest.mark.parametrize("tz", ZONES, ids=["utc", "west"])
def test_an_ordinary_folders_date_groups_are_unchanged(
    cache: sqlite3.Connection, sources: dict[tuple[str, str], Source], tz: tzinfo
) -> None:
    """In every folder of both accounts, in every scope, with days and without, each level of
    date groups is what the List's rows bucketed by date in Python give, as before #162: the
    same groups, newest first, with the same counts, and none of a level missing."""
    checked = 0
    for source in sources.values():
        for scope in Scope:
            for days in (False, True):
                checked += check_dates(cache, source, scope, tz, days=days)
    assert checked > 1000


@pytest.mark.parametrize("tz", ZONES, ids=["utc", "west"])
def test_a_folder_dated_from_year_1_to_today_browses_by_date(
    demo_mailbox: DemoMailbox, tmp_path: Path, tz: tzinfo
) -> None:
    """A folder holding a message dated year 1 and one dated today spans more years than SQLite
    takes terms of a compound SELECT, a date group each (#162). It browses by date with no
    error: every level of it, in every scope, with days and without, holds what the List's rows
    bucketed by date give, year 1 last before the mail without a date."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    path = demo.backends.data_dir / CACHE_FILE
    with closing(connect_database(path, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            source = work_inbox(cache)
            rows = listed(cache, source, Scope.ALL)
            first, second = [row for row in rows if row.kind == SERVER][:2]
            undated = next(row for row in rows if row.kind != SERVER)  # Listed in All too.
            copy = next(row for row in listed(cache, source, Scope.VAULT) if row.id != undated.id)
            today = int(datetime.now(UTC).timestamp())
            redate(
                cache,
                demo,
                {
                    (SERVER, first.id): moment(1),
                    (SERVER, second.id): today,
                    (undated.kind, undated.id): None,  # Only a copy can be.
                    (copy.kind, copy.id): moment(1),
                },
            )
            for scope in Scope:
                for days in (False, True):
                    check_dates(cache, source, scope, tz, days=days)
            years = explorer.groups(cache, source, Scope.ALL, Mode.DATE, tz=tz)
            newest = datetime.fromtimestamp(today, tz).year
            assert [years[0].key, years[-2].key, years[-1].key] == [str(newest), "1", UNDATED]
            assert newest > cache.getlimit(sqlite3.SQLITE_LIMIT_COMPOUND_SELECT)  # Its years.


#: The paths of the date groups at the calendar's edges (#282): year 1, its January and that
#: month's 1st; year 9999, its December and that month's 31st. A year before 1000 has fewer
#: digits.
FIRST_DAY = ("1", "1-01", "1-01-01")
LAST_DAY = ("9999", "9999-12", "9999-12-31")


def group_rows(
    cache: sqlite3.Connection, source: Source, scope: Scope, group: Group, tz: tzinfo | None
) -> list[tuple[int, int]]:
    """Check that a date group's rows, as the TUI lists them, are the rows it counts, and give
    them, by their side and id, in the List's order."""
    within = explorer.within(Mode.DATE, group.path, tz=tz)
    assert within is not None, group.path
    rows = listed(cache, dataclasses.replace(source, within=within), scope)
    assert tally(rows) == shown(group), (scope, group.path)
    return [(row.kind, row.id) for row in rows]


@pytest.mark.parametrize("tz", ZONES, ids=["utc", "west"])
def test_mail_dated_9999_12_31_is_in_its_year_its_month_and_its_day(
    demo_mailbox: DemoMailbox, tmp_path: Path, tz: tzinfo
) -> None:
    """Mail dated 9999-12-31 at midday, the calendar's last day, is in year 9999's group,
    December 9999's and that day's, in every scope, which list it as each holding it, and every
    level, with days and without, holds what the List's rows bucketed by date give (#282).
    Year 9999 and December 9999 used to end where that day starts, and its days couldn't be
    read."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    path = demo.backends.data_dir / CACHE_FILE
    with closing(connect_database(path, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            source = work_inbox(cache)
            server = next(row for row in listed(cache, source, Scope.ALL) if row.kind == SERVER)
            copy = listed(cache, source, Scope.VAULT)[0]
            midday = int(datetime(9999, 12, 31, 12, tzinfo=tz).timestamp())
            redate(cache, demo, {(SERVER, server.id): midday, (copy.kind, copy.id): midday})
            for scope in Scope:
                for days in (False, True):
                    check_dates(cache, source, scope, tz, days=days)
                rows = listed(cache, source, scope)
                dated = [(row.kind, row.id) for row in rows if row.internal_date == midday]
                assert dated, scope  # The server row in All and Server, the copy in Vault.
                for depth in range(len(LAST_DAY)):
                    parent = LAST_DAY[:depth]
                    level = explorer.groups(
                        cache, source, scope, Mode.DATE, parent, days=True, tz=tz
                    )
                    assert level[0].key == LAST_DAY[depth], (scope, parent)  # Newest first.
                    assert group_rows(cache, source, scope, level[0], tz) == dated, (scope, parent)


@pytest.mark.parametrize("tz", ZONES, ids=["utc", "west"])
def test_december_9999s_days_read_and_each_lists_the_rows_it_counts(
    demo_mailbox: DemoMailbox, tmp_path: Path, tz: tzinfo
) -> None:
    """December 9999's day level reads, whole and a page at a time, in every scope (#282): its
    31st holds the mail dated that day in the zone up to the last second it has, and each day's
    rows, as the TUI lists them, are the rows it counts. A place kept on that day reads back,
    where reading it used to fail ("date value out of range")."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    path = demo.backends.data_dir / CACHE_FILE
    with closing(connect_database(path, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            source = work_inbox(cache)
            day_of = {  # Moments in December 9999 in the zone, by the day they are dated.
                int(datetime(9999, 12, day, *time, tzinfo=tz).timestamp()): f"9999-12-{day:02d}"
                for day, *time in ((1, 0, 0, 0), (30, 23, 59, 59), (31, 0, 0, 0), (31, 23, 59, 59))
            }
            server = [row for row in listed(cache, source, Scope.ALL) if row.kind == SERVER]
            copies = listed(cache, source, Scope.VAULT)
            redate(
                cache,
                demo,
                {
                    (row.kind, row.id): moment
                    for rows in (server[: len(day_of)], copies[: len(day_of)])
                    for row, moment in zip(rows, day_of, strict=True)
                },
            )
            assert explorer.valid(Mode.DATE, LAST_DAY, days=True)
            kept = Position(True, Mode.DATE, True, LAST_DAY, rows=True)
            assert Position.loads(kept.dumps()) == kept
            december = LAST_DAY[:2]
            for scope in Scope:
                rows = listed(cache, source, scope)
                members: dict[str, list[tuple[int, int]]] = {}
                for row in rows:
                    if row.internal_date in day_of:
                        members.setdefault(day_of[row.internal_date], []).append((row.kind, row.id))
                days = explorer.groups(cache, source, scope, Mode.DATE, december, days=True, tz=tz)
                assert [group.key for group in days] == sorted(members, reverse=True), scope
                assert days[0].key == LAST_DAY[-1], scope
                for group in days:
                    assert group_rows(cache, source, scope, group, tz) == members[group.key]
                paged_days = paged(
                    cache, source, scope, Mode.DATE, december, limit=1, days=True, tz=tz
                )
                assert paged_days == days, scope


def test_december_9999s_31st_starts_where_the_local_zone_starts_it(
    demo_mailbox: DemoMailbox, tmp_path: Path, local_zone: str
) -> None:
    """In the local zone, as the app runs (no zone given), December 9999's 30th ends and its
    31st starts at the zone's midnight, west of UTC and east, and search's
    ``before:9999-12-31`` and ``after:9999-12-31`` split there too (#374): an hour after
    midnight UTC on the 31st, still the 30th in Chicago, is in the 30th, which ``before:``
    finds and ``after:`` doesn't; an hour into the zone's 31st, still the 30th at UTC east of
    it, is in the 31st, which ``after:`` finds. Both used to split at midnight UTC. Every level
    holds what the List's rows bucketed by date in the zone, as zoneinfo has it, give."""
    zone = ZoneInfo(local_zone)
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    path = demo.backends.data_dir / CACHE_FILE
    with closing(connect_database(path, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            source = work_inbox(cache)
            midnight = datetime(9999, 12, 31, tzinfo=zone)
            moments = [
                int(datetime(9999, 12, 31, 1, tzinfo=UTC).timestamp()),
                int((midnight - timedelta(hours=1)).timestamp()),
                int((midnight + timedelta(hours=1)).timestamp()),
            ]
            day_of = {
                moment: datetime.fromtimestamp(moment, zone).strftime("%Y-%m-%d")
                for moment in moments
            }
            assert sorted(set(day_of.values())) == ["9999-12-30", "9999-12-31"]
            server = [row for row in listed(cache, source, Scope.ALL) if row.kind == SERVER]
            copies = listed(cache, source, Scope.VAULT)
            redate(
                cache,
                demo,
                {
                    (row.kind, row.id): moment
                    for rows in (server[: len(moments)], copies[: len(moments)])
                    for row, moment in zip(rows, moments, strict=True)
                },
            )
            for scope in Scope:
                rows = listed(cache, source, scope)
                for parent, groups in date_groups(rows, zone, days=True).items():
                    found = explorer.groups(
                        cache, source, scope, Mode.DATE, parent, days=True, tz=None
                    )
                    assert [(g.key, shown(g)) for g in found] == groups, (scope, parent)
                members: dict[str, list[tuple[int, int]]] = {}
                for row in rows:
                    if row.internal_date in day_of:
                        members.setdefault(day_of[row.internal_date], []).append((row.kind, row.id))
                december = explorer.groups(
                    cache, source, scope, Mode.DATE, LAST_DAY[:2], days=True, tz=None
                )
                assert [group.key for group in december] == sorted(members, reverse=True), scope
                for group in december:
                    assert group_rows(cache, source, scope, group, None) == members[group.key]

            def found(query: str) -> set[int]:
                """The moments above of the folder's rows a search finds in the local zone."""
                hits = listing.found(cache, query, limit=5000, tz=None, source=source).rows
                return {row.internal_date for row in hits if row.internal_date in day_of}

            def on(day: str) -> set[int]:
                """The moments above the zone dates a day."""
                return {moment for moment in moments if day_of[moment] == day}

            assert found("after:9999-12-31") == on("9999-12-31")
            assert found("before:9999-12-31") == on("9999-12-30")


@pytest.mark.parametrize("tz", ZONES, ids=["utc", "west"])
def test_mail_the_zones_calendar_cant_date_is_in_its_edge_groups(
    demo_mailbox: DemoMailbox, tmp_path: Path, tz: tzinfo
) -> None:
    """Mail at a moment past 9999-12-31 in the zone, which no date there holds, is in year
    9999's group, December 9999's and its 31st's, and mail before 0001-01-01 there in year 1's,
    its January's and its 1st's (#282), in every scope. Every level, with days and without,
    holds what the List's rows bucketed by date give, those two read as dated on those days.
    Seven hours west, the moment before 0001-01-01 is one UTC's calendar holds."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    path = demo.backends.data_dir / CACHE_FILE
    with closing(connect_database(path, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            source = work_inbox(cache)
            past = int(datetime(9999, 12, 31, 23, 59, 59, tzinfo=tz).timestamp()) + 3600
            before = int(datetime(1, 1, 1, tzinfo=tz).timestamp()) - 3600
            server = [row for row in listed(cache, source, Scope.ALL) if row.kind == SERVER]
            first, second = server[:2]
            one, other = listed(cache, source, Scope.VAULT)[:2]
            redate(
                cache,
                demo,
                {
                    (SERVER, first.id): past,
                    (SERVER, second.id): before,
                    (one.kind, one.id): past,
                    (other.kind, other.id): before,
                },
            )
            # Midday UTC on the calendar's last and first days, which both zones date those days.
            read_as = {
                past: int(datetime(9999, 12, 31, 12, tzinfo=UTC).timestamp()),
                before: int(datetime(1, 1, 1, 12, tzinfo=UTC).timestamp()),
            }
            for scope in Scope:
                rows = listed(cache, source, scope)
                as_read = [
                    dataclasses.replace(
                        row, internal_date=read_as.get(row.internal_date, row.internal_date)
                    )
                    for row in rows
                ]
                for days in (False, True):
                    for parent, groups in date_groups(as_read, tz, days=days).items():
                        found = explorer.groups(
                            cache, source, scope, Mode.DATE, parent, days=days, tz=tz
                        )
                        assert [(g.key, shown(g)) for g in found] == groups, (scope, parent)
                for moment, edge in ((past, LAST_DAY), (before, FIRST_DAY)):
                    dated = {(row.kind, row.id) for row in rows if row.internal_date == moment}
                    assert dated, scope
                    for depth in range(len(edge)):
                        level = explorer.groups(
                            cache, source, scope, Mode.DATE, edge[:depth], days=True, tz=tz
                        )
                        (group,) = [group for group in level if group.key == edge[depth]]
                        held = set(group_rows(cache, source, scope, group, tz))
                        assert dated <= held, (scope, group.path)


@pytest.mark.parametrize("tz", ZONES, ids=["utc", "west"])
def test_only_the_groups_at_the_calendars_edges_reach_past_its_days(tz: tzinfo) -> None:
    """A date group's rows are those from when its first day starts in the zone to when the day
    after its last does, as search's ``after:`` and ``before:`` take them (D18), as before #282,
    and each group starts where the one before it ends; but year 1, its January and that
    month's 1st start at the least integer SQLite holds, and year 9999, its December and that
    month's 31st end at the greatest, so that no row is dated before or past them all."""

    def starts(day: date) -> int:
        """When a day starts in the zone."""
        return int(datetime(day.year, day.month, day.day, tzinfo=tz).timestamp())

    def bounds(path: tuple[str, ...]) -> tuple[object, ...]:
        """The first moment a group's rows hold and the first after them, as it reads them."""
        within = explorer.within(Mode.DATE, path, tz=tz)
        assert within is not None, path
        return tuple(value for _, value in within.params)

    # Each level's groups, oldest first, by path and first day.
    years = [((str(year),), date(year, 1, 1)) for year in range(1, 10000)]
    first_months = [(("1", f"1-{month:02d}"), date(1, month, 1)) for month in range(1, 13)]
    last_months = [(("9999", f"9999-{month:02d}"), date(9999, month, 1)) for month in range(1, 13)]
    first_days = [((*FIRST_DAY[:2], f"1-01-{day:02d}"), date(1, 1, day)) for day in range(1, 32)]
    last_days = [
        ((*LAST_DAY[:2], f"9999-12-{day:02d}"), date(9999, 12, day)) for day in range(1, 32)
    ]
    earliest, latest = -(2**63), 2**63 - 1
    for groups, end in (  # A level, and where its last group ends.
        (years, latest),
        (first_months, starts(date(2, 1, 1))),
        (last_months, latest),
        (first_days, starts(date(1, 2, 1))),
        (last_days, latest),
    ):
        firsts = [earliest if first == date.min else starts(first) for _, first in groups]
        expected = list(zip(firsts, [*firsts[1:], end], strict=True))
        assert [bounds(path) for path, _ in groups] == expected, groups[0][0]


def test_a_levels_span_comes_from_the_rows_it_lists(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """A wild date on a row a level doesn't list doesn't widen the level (#162): not on a
    server row the server no longer has, nor in All on a vault copy whose message the server
    has. Each side's span runs from the first to the last INTERNALDATE of the rows the List
    lists on that side, and in the Vault scope, which lists the copy, its date widens it."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    path = demo.backends.data_dir / CACHE_FILE
    with closing(connect_database(path, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            source = work_inbox(cache)
            (gone,) = cache.execute(
                "SELECT id FROM server_messages WHERE folder_id = ? AND present = 0 LIMIT 1",
                (source.server_folder,),
            ).fetchone()
            in_all = {(row.kind, row.id) for row in listed(cache, source, Scope.ALL)}
            copy = next(
                row
                for row in listed(cache, source, Scope.VAULT)
                if (row.kind, row.id) not in in_all
            )
            redate(cache, demo, {(SERVER, gone): moment(1), (copy.kind, copy.id): moment(9000)})
            for scope in Scope:
                rows = listed(cache, source, scope)
                for side in explorer._level_sides(source, scope, Mode.DATE, (), UTC):
                    dates = [r.internal_date for r in rows if r.kind == side.kind]
                    dated = [date for date in dates if date is not None]
                    assert explorer._span(cache, side) == (min(dated), max(dated)), scope
                level = explorer.groups(cache, source, scope, Mode.DATE, tz=UTC)
                years = [group.key for group in level]
                assert "1" not in years, scope
                assert ("9000" in years) == (scope is Scope.VAULT), scope
                check_dates(cache, source, scope, UTC, days=False)


def test_a_level_of_1000_years_reads_without_a_compound_select(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """A folder's server rows spread over more than 1,000 years make a level of more than 1,000
    years to read, a date group each, twice what SQLite takes terms of a compound SELECT
    (#162). It reads them, whole and a page at a time, each group with the List's counts; and
    with SQLite's compound SELECTs kept to one term, so that none of its statements can be one,
    it reads the same."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    path = demo.backends.data_dir / CACHE_FILE
    with closing(connect_database(path, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            source = work_inbox(cache)
            server = [row for row in listed(cache, source, Scope.ALL) if row.kind == SERVER]
            assert len(server) >= 80  # Enough for 1,000 years, 13 apart.
            redate(
                cache,
                demo,
                {(SERVER, row.id): moment(2026 - 13 * number) for number, row in enumerate(server)},
            )
            years = explorer.groups(cache, source, Scope.ALL, Mode.DATE, tz=UTC)
            dated = [int(group.key) for group in years if group.key != UNDATED]
            assert max(dated) - min(dated) + 1 >= 1000
            assert 1000 > cache.getlimit(sqlite3.SQLITE_LIMIT_COMPOUND_SELECT)
            for scope in Scope:
                check_dates(cache, source, scope, UTC, days=False)
            assert paged(cache, source, Scope.ALL, Mode.DATE, limit=7) == years
    with closing(connect_database(path, CACHE)) as cache:  # No statement of it kept yet.
        with attach_vault(cache, open_vault(demo.vault_root)):
            cache.setlimit(sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, 1)
            assert explorer.groups(cache, source, Scope.ALL, Mode.DATE, tz=UTC) == years
            with pytest.raises(sqlite3.OperationalError, match="too many terms in compound"):
                cache.execute("SELECT 1 UNION ALL SELECT 2")


def plan(cache: sqlite3.Connection, statement: str, params: object = ()) -> list[str]:
    """Each step of SQLite's plan for a statement, as EXPLAIN QUERY PLAN words it."""
    return [step for *_, step in cache.execute(f"EXPLAIN QUERY PLAN {statement}", params)]


def busiest(level: list[Group]) -> Group:
    """A level's date group with the most mail."""
    return max((g for g in level if g.key != UNDATED), key=lambda group: group.counts.emails)


@pytest.mark.parametrize("scope", list(Scope))
def test_each_group_of_a_month_or_day_level_reads_its_own_dates_alone(
    cache: sqlite3.Connection, scope: Scope
) -> None:
    """Each group of a month or day level is read by its own range of dates alone, on each side
    (#347). SQLite seeks an index by one range: given its parent group's as well, it took that
    one, and read all of the parent's rows for each group. So a level only checks its parent's
    range: what each side reads, planned without the groups' ranges, gives SQLite no range of
    dates to seek, and the statement each side runs seeks one, its group's, through the side's
    index by date. EXPLAIN QUERY PLAN words a seek the same whichever range it takes, so the
    sides are planned without the groups' ranges, where only the parent's could be sought. A
    folder, All Inboxes and a view (#163) read so."""
    inboxes = Unified(
        tuple(
            folder.source
            for account in ("personal", "work")
            for folder in listing.account_folders(cache, account)
            if folder.is_inbox and folder.source is not None
        )
    )
    for source in (work_inbox(cache), inboxes, Matching(parse_query("in:inbox"), tz=UTC)):
        year = busiest(explorer.groups(cache, source, scope, Mode.DATE, tz=UTC))
        months = explorer.groups(cache, source, scope, Mode.DATE, year.path, days=True, tz=UTC)
        for parent in (year.path, busiest(months).path):
            where = (type(source).__name__, parent)
            sides = explorer._level_sides(source, scope, Mode.DATE, parent, UTC)
            assert sides, where
            for side in sides:
                read = f"SELECT count(*) FROM {side.rows} WHERE {side.where}"  # noqa: S608
                steps = plan(cache, read, side.params)
                assert not [s for s in steps if re.search("internal_date[<>]", s)], (where, steps)
            run: list[str] = []
            cache.set_trace_callback(run.append)  # Each statement, its parameters written in.
            try:
                explorer.groups(cache, source, scope, Mode.DATE, parent, days=True, tz=UTC)
            finally:
                cache.set_trace_callback(None)
            counting = [statement for statement in run if "bucket.value" in statement]
            assert len(counting) == len(sides), where
            for side, statement in zip(sides, counting, strict=True):
                seek = rf"SEARCH {side.alias} USING .*\binternal_date>\? AND internal_date<\?\)"
                assert any(re.match(seek, step) for step in plan(cache, statement)), where


def check_senders(cache: sqlite3.Connection, source: Source, scope: Scope) -> int:
    """Check that each level of a folder's sender groups, read whole, counts what the List's
    rows grouped by sender in Python count.

    Returns:
        How many groups were checked.
    """
    rows = listed(cache, source, scope)
    groups = walk(cache, source, scope, Mode.SENDER, days=False, tz=UTC)
    for group in groups:
        level = len(group.path) - 1
        members = [
            row
            for row in rows
            if all(
                key_of(row, Mode.SENDER, depth, UTC, None, False) == group.path[depth]
                for depth in range(level + 1)
            )
        ]
        assert shown(group) == tally(members), (source.name, scope, group.path)
    return len(groups)


@pytest.mark.parametrize("first", ["provenance", "identity"])
def test_a_levels_in_vault_count_is_the_lists_whichever_way_a_copy_is_found(
    demo_mailbox: DemoMailbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """Every level of dates and senders, in every scope, counts in the vault what the List
    does (#227), though it tests its rows in another order, either one: in the work INBOX,
    server rows whose copy only one way finds, its identity, provenance, the journal or its
    Message-ID, each in the vault; one whose copy's file is missing, not; and the rest, which
    several ways find."""
    order = {
        "provenance": SERVER_IN_VAULT_PROVENANCE_FIRST,
        "identity": SERVER_IN_VAULT_IDENTITY_FIRST,
    }[first]
    monkeypatch.setattr(explorer, "_level_in_vault", lambda cache, side: order)
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    path = demo.backends.data_dir / CACHE_FILE
    with closing(connect_database(path, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            source = work_inbox(cache)
            found = cache.execute(
                "SELECT s.id, v.id FROM server_messages s JOIN vault.messages v "
                "ON v.uidvalidity = s.uidvalidity AND v.uid = s.uid "
                "WHERE s.folder_id = ? AND s.present = 1 AND v.folder_id = ? "
                "AND v.missing_since IS NULL ORDER BY s.id LIMIT 5",
                (source.server_folder, source.vault_folders[0]),
            ).fetchall()
            assert len(found) == 5
            ways = ("identity", "provenance", "journal", "message-id", "missing")
            server = {way: row for way, (row, _) in zip(ways, found, strict=True)}
            copy = {way: row for way, (_, row) in zip(ways, found, strict=True)}
            # Away from its UID, provenance can't find a copy; without the archive's item, nor
            # the journal; without an identity, nor the identity; without a Message-ID, nor that.
            changes = {
                "identity": ("uid = uid + 1000000", True),
                "provenance": ("identity = NULL, message_id = NULL", True),
                "journal": ("identity = NULL, message_id = NULL, uid = uid + 1000000", False),
                "message-id": ("identity = NULL, uid = uid + 1000000", True),
                "missing": ("missing_since = 1", False),
            }
            with closing(open_vault(demo.vault_root).open_db()) as vault_db:
                with transaction(vault_db):
                    for way, (columns, drop_item) in changes.items():
                        vault_db.execute(
                            f"UPDATE messages SET {columns} WHERE id = ?",  # noqa: S608 - own
                            (copy[way],),
                        )
                        if drop_item:
                            vault_db.execute(
                                "DELETE FROM job_items WHERE message = ?", (copy[way],)
                            )
            states = {row.id: row.state.place for row in listed(cache, source, Scope.SERVER)}
            assert {way: states[server[way]] for way in ways} == {
                **dict.fromkeys(ways[:4], Place.IN_VAULT),
                "missing": Place.SERVER_ONLY,
            }
            for scope in Scope:
                for days in (False, True):
                    assert check_dates(cache, source, scope, UTC, days=days), scope
                assert check_senders(cache, source, scope), scope


def test_a_level_tests_its_rows_first_by_the_way_that_finds_more_of_them(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """A level tests its server rows for a vault copy by provenance first where their copies
    were archived from their folder, as the work INBOX's were, and by identity first once those
    copies are filed under another folder, where provenance finds none of them, as with mail
    moved after it was archived (#227); and a view's mail, which spans folders, by identity
    first, as the List does. Either way, a level's counts are the List's."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    path = demo.backends.data_dir / CACHE_FILE
    with closing(connect_database(path, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            source = work_inbox(cache)
            (server,) = explorer._level_sides(source, Scope.SERVER, Mode.DATE, (), UTC)
            assert explorer._level_in_vault(cache, server) == SERVER_IN_VAULT_PROVENANCE_FIRST
            view = Matching(parse_query("in:inbox"))
            (spanning,) = explorer._level_sides(view, Scope.SERVER, Mode.DATE, (), UTC)
            assert explorer._level_in_vault(cache, spanning) == SERVER_IN_VAULT_IDENTITY_FIRST
            with closing(open_vault(demo.vault_root).open_db()) as vault_db:
                with transaction(vault_db):
                    elsewhere = vault_db.execute(
                        "INSERT INTO folders (account, segments, name, path, path_key) "
                        "VALUES ('work', '[\"Elsewhere\"]', 'Elsewhere', 'Elsewhere', 'elsewhere')"
                    ).lastrowid
                    for folder in source.vault_folders:
                        vault_db.execute(
                            "UPDATE messages SET folder_id = ? WHERE folder_id = ?",
                            (elsewhere, folder),
                        )
            assert explorer._level_in_vault(cache, server) == SERVER_IN_VAULT_IDENTITY_FIRST
            moved = work_inbox(cache)
            assert moved.vault_folders == ()
            for days in (False, True):
                assert check_dates(cache, moved, Scope.SERVER, UTC, days=days)
            assert check_senders(cache, moved, Scope.SERVER)


@pytest.mark.parametrize("scope", list(Scope))
def test_pages_give_the_unpaged_levels_groups_in_its_order(
    cache: sqlite3.Connection, sources: dict[tuple[str, str], Source], scope: Scope
) -> None:
    """Every level of every mode, in every folder, read a page at a time, each after the last
    group of the one before, gives the groups an unpaged read gives, in the same order, with
    the same counts, labels and dates; and after its last group, a level has none."""
    checked = Counter[Mode]()
    for source in sources.values():
        for mode, days in ((Mode.DATE, True), (Mode.DATE, False), (Mode.SENDER, False)) + (
            (Mode.CONVERSATION, False),
        ):
            parents: list[tuple[str, ...]] = [()]
            while parents:
                parent = parents.pop()
                whole = explorer.groups(cache, source, scope, mode, parent, days=days, tz=UTC)
                for limit in (1, 3):
                    found = paged(cache, source, scope, mode, parent, limit=limit, days=days)
                    assert found == whole, (source.name, mode, parent, limit)
                if whole:
                    after = explorer.page(
                        cache, source, scope, mode, parent, after=whole[-1], days=days, tz=UTC
                    )
                    assert after == explorer.Page((), False)
                    checked[mode] += len(whole) > 3
                parents += [group.path for group in whole if not group.leaf]
    assert all(checked[mode] for mode in Mode), "each mode has a level of more than a page"


def test_a_pages_counts_match_an_unpaged_reads(
    cache: sqlite3.Connection, sources: dict[tuple[str, str], Source]
) -> None:
    """In the All scope, where a folder lists server rows, some with a vault copy, and vault
    copies the server has none of, each group a page reads counts what an unpaged read counts
    for it: its emails, those in the vault and those unread, each first read whole."""
    for name in (("work", "INBOX"), ("personal", "INBOX")):
        source = sources[name]
        top = explorer.groups(cache, source, Scope.ALL, Mode.DATE, tz=UTC)
        assert sum(group.counts.server_in_vault for group in top) > 0, name
        assert sum(group.counts.vault for group in top) > 0, name
        assert sum(group.counts.server - group.counts.server_in_vault for group in top) > 0
        for mode in Mode:
            parents: list[tuple[str, ...]] = [()]
            while parents:
                parent = parents.pop()
                whole = explorer.groups(cache, source, Scope.ALL, mode, parent, tz=UTC)
                counts = {group.path: group.counts for group in whole}
                for group in paged(cache, source, Scope.ALL, mode, parent, limit=2):
                    assert group.counts == counts[group.path], (name, mode, group.path)
                parents += [group.path for group in whole if not group.leaf]


def test_conversations_that_tie_page_by_their_keys(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """Conversations as new as each other come by their keys, across a page's edge too; a
    conversation whose newest messages are as new as each other is labeled by the later of
    them, as the List shows the conversation; and vault copies without an INTERNALDATE come
    last, by their keys. A paged read gives what an unpaged one does, in every scope."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    path = demo.backends.data_dir / CACHE_FILE
    with closing(connect_database(path, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            (source,) = [
                folder.source
                for folder in listing.account_folders(cache, "work")
                if folder.name == "INBOX" and folder.source is not None
            ]
            rows = listed(cache, source, Scope.ALL)
            thread_of = threads(cache, rows)
            by_thread: dict[int, list[Row]] = {}
            for row in rows:  # Each thread's server rows, newest first.
                thread = thread_of[row.kind, row.id]
                if row.kind == SERVER and thread is not None:
                    by_thread.setdefault(thread, []).append(row)
            pair = next(thread for thread, found in by_thread.items() if len(found) > 1)
            newer, older = by_thread[pair][:2]
            tying = [found for thread, found in by_thread.items() if thread != pair][:7]
            moment = max(row.internal_date or 0 for row in rows) + 3600
            with transaction(cache):
                for found in tying:  # Seven conversations as new as each other, the newest.
                    cache.execute(
                        "UPDATE server_messages SET internal_date = ? WHERE id = ?",
                        (moment, found[0].id),
                    )
                # A conversation's two newest messages, as new as each other, the later row
                # with a subject of its own.
                later, earlier = sorted((newer, older), key=lambda row: -row.id)
                for row, subject in ((later, "The later row"), (earlier, "The earlier row")):
                    cache.execute(
                        "UPDATE server_messages SET internal_date = ?, subject = ? WHERE id = ?",
                        (newer.internal_date, subject, row.id),
                    )
            copies = [(row.id,) for row in rows if row.kind != SERVER]
            assert copies, "the folder has copies the server has none of"
            with closing(open_vault(demo.vault_root).open_db()) as vault_db:
                with transaction(vault_db):  # Without an INTERNALDATE.
                    vault_db.executemany(
                        "UPDATE messages SET internal_date = NULL WHERE id = ?", copies
                    )
            levels: dict[Scope, list[Group]] = {}
            for scope in Scope:
                rows = listed(cache, source, scope)
                expected = conversations_of(rows, threads(cache, rows), retired=False)
                whole = levels[scope] = explorer.groups(cache, source, scope, Mode.CONVERSATION)
                assert [(g.key, g.newest, g.label) for g in whole] == expected, scope
                for limit in (1, 2, 3):
                    found = paged(cache, source, scope, Mode.CONVERSATION, limit=limit)
                    assert found == whole, (scope, limit)
            first = levels[Scope.ALL]
            assert [group.newest for group in first[:7]] == [moment] * 7
            assert [group.key for group in first[:7]] == sorted(group.key for group in first[:7])
            undated = [group for group in first if group.newest is None]
            assert undated and first[-len(undated) :] == undated
            assert [g.key for g in undated] == sorted(g.key for g in undated)
            (both,) = [group for group in first if group.key == f"t{pair}"]
            assert (both.newest, both.label) == (newer.internal_date, "The later row")


def test_a_retired_accounts_conversations_are_each_message_on_its_own(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """By conversation, each message of a retired account's folder (D7) is a group of one, by a
    choice kept on 2026-11-27, though the List gathers them into their conversations (#116); its
    other modes count its copies as its List lists them, each on its own."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    retire_account(demo.vault_root, "work", host="imap.fennick.test", username="robin")
    path = demo.backends.data_dir / CACHE_FILE
    gathered = 0
    with closing(connect_database(path, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            ((_, folders),) = listing.retired_folders(cache)
            for folder in folders:
                source = folder.source
                assert source is not None
                rows = listed(cache, source, Scope.ALL)
                conversations = walk(
                    cache, source, Scope.ALL, Mode.CONVERSATION, days=False, tz=UTC
                )
                assert sorted(group.key for group in conversations) == sorted(
                    f"v{row.id}" for row in rows
                )
                assert all(shown(group)[0] == 1 for group in conversations)
                listed_as = listing.size(cache, source, Scope.ALL, conversations=True)
                gathered += len(rows) - listed_as.rows
                years = walk(cache, source, Scope.ALL, Mode.DATE, days=False, tz=UTC)
                assert sum(g.counts.emails for g in years if len(g.path) == 1) == len(rows)
                assert explorer.groups(cache, source, Scope.SERVER, Mode.DATE, tz=UTC) == []
    assert gathered > 0, "the List gathers some of them into conversations"


def test_a_group_lists_each_message_on_its_own(
    cache: sqlite3.Connection, sources: dict[tuple[str, str], Source]
) -> None:
    """The List gathers a folder's conversations (#10), but a group's rows stand for one message
    each, since a conversation reaches past the group: selecting one takes that message."""
    source = sources["work", "INBOX"]
    (year, *_) = explorer.groups(cache, source, Scope.ALL, Mode.DATE, tz=UTC)
    kept = dataclasses.replace(source, within=explorer.within(Mode.DATE, year.path, tz=UTC))
    rows = listing.page(cache, kept, Scope.ALL, limit=1000, conversations=True)
    assert rows == listing.page(cache, kept, Scope.ALL, limit=1000)
    assert all(row.members == () and row.keys == ((row.kind, row.id),) for row in rows)
    assert listing.size(cache, kept, Scope.ALL, conversations=True).rows == len(rows)
    assert len(rows) == year.counts.emails


@pytest.mark.parametrize("scope", list(Scope))
def test_archiving_a_group_takes_exactly_its_server_rows(
    cache: sqlite3.Connection, sources: dict[tuple[str, str], Source], scope: Scope
) -> None:
    """A group's server ids, which ``e`` archives, are the server rows the List lists in it,
    and of several groups each once; the Vault scope lists none."""
    source = sources["work", "INBOX"]
    months = [
        group
        for year in explorer.groups(cache, source, scope, Mode.DATE, tz=UTC)
        for group in explorer.groups(cache, source, scope, Mode.DATE, year.path, tz=UTC)
    ]
    assert len(months) > 2
    chosen = months[:2]
    withins = [explorer.within(Mode.DATE, group.path, tz=UTC) for group in chosen]
    found = explorer.server_ids(cache, source, scope, [w for w in withins if w is not None])
    expected = sorted(
        row.id
        for within in withins
        for row in listed(cache, dataclasses.replace(source, within=within), scope)
        if row.kind == SERVER
    )
    assert found == expected
    assert bool(found) == (scope is not Scope.VAULT)
    twice = explorer.server_ids(cache, source, scope, [withins[0], withins[0]])
    assert twice == explorer.server_ids(cache, source, scope, [withins[0]])


def test_a_search_inside_a_group_finds_only_its_mail(
    cache: sqlite3.Connection, sources: dict[tuple[str, str], Source]
) -> None:
    """A search inside a group finds what the same search finds across the mail, but only the
    group's: each hit is a row of the group as the All scope lists it."""
    source = sources["work", "INBOX"]
    (year, *_) = explorer.groups(cache, source, Scope.ALL, Mode.DATE, tz=UTC)
    within = explorer.within(Mode.DATE, year.path, tz=UTC)
    kept = dataclasses.replace(source, within=within)
    rows = {(row.kind, row.id) for row in listed(cache, kept, Scope.ALL)}
    for query in ("-is:starred", "is:unread", "the"):
        everywhere = listing.found(cache, query, limit=5000, tz=UTC)
        inside = listing.found(cache, query, limit=5000, tz=UTC, source=kept)
        expected = [(row.kind, row.id) for row in everywhere.rows if (row.kind, row.id) in rows]
        assert [(row.kind, row.id) for row in inside.rows] == expected, query
        assert not inside.more
    folder = {(row.kind, row.id) for row in listed(cache, source, Scope.ALL)}
    everywhere = listing.found(cache, "-is:starred", limit=5000, tz=UTC)
    whole = listing.found(cache, "-is:starred", limit=5000, tz=UTC, source=source)
    expected = [(row.kind, row.id) for row in everywhere.rows if (row.kind, row.id) in folder]
    assert [(row.kind, row.id) for row in whole.rows] == expected
    assert len(expected) > len(rows) > 0


def test_sender_domains_follow_the_last_at_sign(cache: sqlite3.Connection) -> None:
    """A domain is what follows an address's last ``@``, in SQL as in Python; an address
    without one has none."""
    addresses = [
        "ines@example.com",
        '"a@b"@c.example',
        "x@",
        "mailbox",
        "",
        "ñandú@exämple.test",
    ]
    for address in addresses:
        statement = f"SELECT {explorer._domain_sql(':address')}"
        (found,) = cache.execute(statement, {"address": address}).fetchone()
        assert found == explorer._domain(address), address
    (none,) = cache.execute(f"SELECT {explorer._domain_sql('NULL')}").fetchone()
    assert none == ""


def test_a_domains_rows_match_it_literally(cache: sqlite3.Connection) -> None:
    """A domain's characters that a GLOB pattern reads as its own match only themselves."""
    within = explorer.within(Mode.SENDER, ("a*b?[c].test",))
    assert within is not None
    params = dict(within.params)
    for address, matches in (
        ("x@a*b?[c].test", True),
        ("x@aXbY[c].test", False),
        ("x@a*b?c.test", False),
        ("x@y@a*b?[c].test", True),
    ):
        (found,) = cache.execute("SELECT ? GLOB ?", (address, params["within_pattern"])).fetchone()
        assert bool(found) == matches, address


def test_paths_no_group_can_have_are_refused() -> None:
    """A path read back from ui_state is used only when its mode's groups can have it."""
    assert explorer.valid(Mode.DATE, ("2026", "2026-10"))
    assert explorer.valid(Mode.DATE, ("2026", "2026-10", "2026-10-18"), days=True)
    assert not explorer.valid(Mode.DATE, ("2026", "2026-10", "2026-10-18"))
    assert not explorer.valid(Mode.DATE, ("2026", "2025-10"))
    assert not explorer.valid(Mode.DATE, ("2026", "2026-13"))
    assert not explorer.valid(Mode.DATE, ("2026", "2026-02", "2026-02-30"), days=True)
    assert not explorer.valid(Mode.DATE, ("soon",))
    assert explorer.valid(Mode.DATE, (UNDATED,))
    assert explorer.valid(Mode.SENDER, ("example.com", "ines@example.com"))
    assert not explorer.valid(Mode.SENDER, ("example.com", "ines@example.org"))
    assert not explorer.valid(Mode.SENDER, ("ines@example.com",))
    assert explorer.valid(Mode.CONVERSATION, ("t12",))
    assert not explorer.valid(Mode.CONVERSATION, ("x12",))
    assert explorer.within(Mode.DATE, ("soon",)) is None
    assert explorer.within(Mode.DATE, ()) is None


def test_a_position_survives_being_kept_and_read_back() -> None:
    """A position written for ui_state reads back the same; one this app can't read, as a later
    release may write, reads as the default, and a path its mode can't have as the top."""
    kept = Position(True, Mode.DATE, True, ("2026", "2026-10", "2026-10-18"), rows=True)
    assert Position.loads(kept.dumps()) == kept
    assert Position.loads("not json") == Position()
    assert Position.loads("[1, 2]") == Position()
    odd = Position.loads('{"shown": true, "mode": "tags", "path": ["2026"], "rows": true}')
    assert odd == Position(True, Mode.DATE, False, ("2026",), rows=False)
    wrong = Position.loads('{"shown": true, "mode": "sender", "path": ["2026", 7]}')
    assert wrong == Position(True, Mode.SENDER, False, ())
