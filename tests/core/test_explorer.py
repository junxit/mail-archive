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
"""

import dataclasses
import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path

import pytest

from mail_archive.core import explorer, listing
from mail_archive.core.conversations import VAULT_THREAD
from mail_archive.core.db import CACHE, CACHE_FILE, transaction
from mail_archive.core.db import connect as connect_database
from mail_archive.core.explorer import UNDATED, Group, Mode, Position
from mail_archive.core.listing import SERVER, Row, Scope, Source
from mail_archive.core.state import Place, attach_vault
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
        return [f"{when.year}", f"{when.year}-{when.month:02d}", f"{when:%Y-%m-%d}"][level]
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
    """A retired account's folder lists each message on its own (D7), so by conversation each is
    a group of one; its other modes count its copies as its List lists them."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    retire_account(demo.vault_root, "work", host="imap.fennick.test", username="robin")
    path = demo.backends.data_dir / CACHE_FILE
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
                years = walk(cache, source, Scope.ALL, Mode.DATE, days=False, tz=UTC)
                assert sum(g.counts.emails for g in years if len(g.path) == 1) == len(rows)
                assert explorer.groups(cache, source, Scope.SERVER, Mode.DATE, tz=UTC) == []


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
