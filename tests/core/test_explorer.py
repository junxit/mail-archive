"""Explorer's groups and counts (#11), against the demo mailbox.

Every level of every mode, in every scope, is checked against the List's own rows, each message
on its own (:func:`mail_archive.core.listing.page`): bucketed in Python, by INTERNALDATE in the
time zone, by the sender's address, or by thread, and counted from each row's state and flags.
So Explorer's counts are the List's for the same scope, and each group's rows, which the TUI
lists and archives, are the List's rows in it.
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
from mail_archive.core.db import CACHE, CACHE_FILE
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
    """A group's counts, every one known."""
    assert group.counts.in_vault is not None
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
    """Read every group of every level, top down, with all its counts.

    Returns:
        The groups, each level after its parent.
    """
    found: list[Group] = []
    parents: list[tuple[str, ...]] = [()]
    while parents:
        parent = parents.pop(0)
        level = explorer.groups(cache, source, scope, mode, parent, days=days, tz=tz)
        copies = explorer.in_vault(cache, source, scope, mode, parent, days=days, tz=tz)
        level = explorer.counted(level, copies)
        found += level
        parents += [group.path for group in level if not group.leaf]
    return found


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
            if mode is Mode.CONVERSATION:  # The List's conversations, each once.
                grouped = listing.size(cache, source, scope, conversations=True)
                assert len(top) == grouped.rows, source.name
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


def test_the_vault_scope_counts_everything_at_once(
    cache: sqlite3.Connection, sources: dict[tuple[str, str], Source]
) -> None:
    """In the Vault scope every message listed is a vault copy, so a level's first read knows
    how many are in the vault; in the others, a group with server rows waits for in_vault()."""
    source = sources["work", "INBOX"]
    for group in explorer.groups(cache, source, Scope.VAULT, Mode.DATE, tz=UTC):
        assert group.counts.in_vault == group.counts.emails
    first = explorer.groups(cache, source, Scope.ALL, Mode.DATE, tz=UTC)
    assert any(group.counts.in_vault is None for group in first)
    assert all((group.counts.in_vault is None) == (group.counts.server > 0) for group in first)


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
