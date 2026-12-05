"""Explorer over All Inboxes and a saved view (#163), against the demo mailbox.

All Inboxes is each account's INBOX listed as one (:class:`~mail_archive.core.listing.Unified`),
and a view's mail is what its search finds, listed as a folder is
(:class:`~mail_archive.core.listing.Matching`). Explorer reads both through a folder's own
statements, so they are checked as a folder is (``tests/core/test_explorer.py``): every level of
every mode, in every scope, against the List's own rows bucketed in Python; pages give what an
unpaged read gives; and a group's rows, its server rows and a search inside it are its own.

A view's mail is its search's: in the All scope the rows its search finds, each message once;
in the Server scope those of them on the server; and in the Vault scope every vault copy its
query matches, as a folder's Vault scope lists every copy of its own. A conversation, which is
its account's, says its account.
"""

import dataclasses
import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC

import pytest

from mail_archive.config import load_config
from mail_archive.core import explorer, listing
from mail_archive.core.db import CACHE, CACHE_FILE
from mail_archive.core.db import connect as connect_database
from mail_archive.core.explorer import Group, Mode
from mail_archive.core.listing import SERVER, Listed, Matching, Row, Scope, Unified
from mail_archive.core.search import parse_query
from mail_archive.core.state import attach_vault
from mail_archive.core.vault import open_vault
from mail_archive.demo.mailbox import DemoMailbox
from tests.core.test_explorer import (
    conversations_of,
    key_of,
    listed,
    paged,
    shown,
    tally,
    threads,
    walk,
)
from tests.tui.helpers import NOW

#: The demo's default views' queries, then some that look a word up, test a word too short to
#: look up, name a folder, rule a side out whole, and read my addresses.
QUERIES = (
    "is:needs-reply after:30d",
    "is:starred",
    "has:attachment",
    "the",
    "re",
    "in:inbox -is:read",
    "state:only",
    "state:server",
    "from:me",
)

#: The levels each mode is checked at: dates with days and without, senders, conversations.
MODES = ((Mode.DATE, True), (Mode.DATE, False), (Mode.SENDER, False), (Mode.CONVERSATION, False))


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
def me(demo_mailbox: DemoMailbox) -> tuple[str, ...]:
    """My addresses, as the demo's config gives them."""
    backends = demo_mailbox.backends
    config = load_config(backends.config_path, default_vault=backends.default_vault, required=True)
    return tuple(config.addresses)


@pytest.fixture(scope="module")
def inboxes(cache: sqlite3.Connection) -> Unified:
    """All Inboxes: each demo account's INBOX, listed as one."""
    return Unified(
        tuple(
            folder.source
            for account in ("personal", "work")
            for folder in listing.account_folders(cache, account)
            if folder.is_inbox and folder.source is not None
        )
    )


def matching(query: str, me: tuple[str, ...]) -> Matching:
    """A view's mail, as the TUI reads it: with my addresses and the tests' clock."""
    return Matching(parse_query(query), me=me, now=NOW, tz=UTC)


def found(cache: sqlite3.Connection, query: str, me: tuple[str, ...]) -> set[tuple[int, int]]:
    """What a view's search finds, every hit of it, by kind and id."""
    hits = listing.found(cache, query, limit=20_000, tz=UTC, me=me, now=NOW)
    assert not hits.more
    return {(row.kind, row.id) for row in hits.rows}


def keys(rows: list[Row]) -> list[tuple[int, int]]:
    """Rows by kind and id, in their order."""
    return [(row.kind, row.id) for row in rows]


def check_levels(cache: sqlite3.Connection, source: Listed, scope: Scope) -> Counter[Mode]:
    """Check that every group of every level of every mode counts what the List lists in it,
    that a group's rows are the List's rows in it, and that a level of conversations is the
    List's rows' conversations, each with its account, as a folder's are checked.

    Returns:
        How many groups of each mode were checked.
    """
    checked = Counter[Mode]()
    rows = listed(cache, source, scope)
    by_id = {(row.kind, row.id): row for row in rows}
    thread_of = threads(cache, rows)
    for mode, days in MODES:
        groups = walk(cache, source, scope, mode, days=days, tz=UTC)
        top = [group for group in groups if len(group.path) == 1]
        assert sum(group.counts.emails for group in top) == len(rows), (mode, scope)
        for group in groups:
            level = len(group.path) - 1
            members = [
                row
                for row in rows
                if all(
                    key_of(row, mode, depth, UTC, thread_of[row.kind, row.id], False)
                    == group.path[depth]
                    for depth in range(level + 1)
                )
            ]
            assert members and shown(group) == tally(members), (mode, group.path)
            within = explorer.within(mode, group.path, tz=UTC)
            kept = listed(cache, listing.kept_to(source, within), scope)
            assert keys(kept) == keys(members), (mode, group.path)
            assert all(by_id[row.kind, row.id].state == row.state for row in kept)
            if mode is Mode.CONVERSATION:  # Its account's, as each of its messages is.
                assert {row.account for row in members} == {group.account}, group.path
            else:
                assert group.account is None
            checked[mode] += 1
        if mode is Mode.CONVERSATION:
            expected = conversations_of(rows, thread_of, retired=False)
            assert [(g.key, g.newest, g.label) for g in top] == expected, scope
    return checked


@pytest.mark.parametrize("scope", list(Scope))
def test_all_inboxes_groups_every_inbox_as_a_folder_is_grouped(
    cache: sqlite3.Connection, inboxes: Unified, scope: Scope
) -> None:
    """Explorer browses All Inboxes as a folder: every level of every mode, in every scope,
    counts each account's INBOX rows the List lists in it, its groups' rows are theirs, and a
    level of conversations is theirs, each in its account; and its dates and senders add each
    INBOX's up, one group across the accounts."""
    assert len(inboxes.sources) == 2
    checked = check_levels(cache, inboxes, scope)
    assert all(checked[mode] for mode in Mode)
    for mode in (Mode.DATE, Mode.SENDER):
        level = explorer.groups(cache, inboxes, scope, mode, tz=UTC)
        added: dict[str, list[int]] = {}
        for source in inboxes.sources:
            for group in explorer.groups(cache, source, scope, mode, tz=UTC):
                held = added.setdefault(group.key, [0, 0, 0])
                for number, count in enumerate(shown(group)):
                    held[number] += count
        assert {group.key: list(shown(group)) for group in level} == added, mode
    conversations = explorer.groups(cache, inboxes, scope, Mode.CONVERSATION)
    assert {group.account for group in conversations} == {"personal", "work"}
    grouped = listing.size(cache, inboxes, scope, conversations=True)
    assert len(conversations) == grouped.rows  # The List's conversations, each once.


@pytest.mark.parametrize("query", QUERIES)
def test_a_views_rows_are_what_its_search_finds(
    cache: sqlite3.Connection, me: tuple[str, ...], query: str
) -> None:
    """A view's mail, as Explorer reads it, is what the view's search finds, each message once,
    in the All scope; the Server scope keeps its server rows; and the Vault scope has its vault
    copies the server has none of, and those it has too, each matching the query."""
    view = matching(query, me)
    hits = found(cache, query, me)
    every = keys(listed(cache, view, Scope.ALL))
    assert len(every) == len(set(every)) and set(every) == hits, query
    server = keys(listed(cache, view, Scope.SERVER))
    assert set(server) == {hit for hit in hits if hit[0] == SERVER}, query
    copies = set(keys(listed(cache, view, Scope.VAULT)))
    assert {hit for hit in hits if hit[0] != SERVER} <= copies, query
    sizes = [listing.size(cache, view, scope).rows for scope in Scope]
    assert sizes == [len(hits), len(server), len(copies)], query


@pytest.mark.parametrize("query", ["is:starred", "-is:starred"])
def test_a_views_vault_scope_has_every_copy_its_query_matches(
    cache: sqlite3.Connection, me: tuple[str, ...], query: str
) -> None:
    """In the Vault scope a view lists every vault copy its query matches, whether or not the
    server has it too, as the folders' Vault scopes list their own: here, by the starred flag
    in each copy's file name."""
    every = {
        (row.kind, row.id): row
        for account in ("personal", "work")
        for folder in listing.account_folders(cache, account)
        if folder.source is not None
        for row in listed(cache, folder.source, Scope.VAULT)
    }
    wanted = {key for key, row in every.items() if row.starred is not query.startswith("-")}
    view = listed(cache, matching(query, me), Scope.VAULT)
    assert wanted and set(keys(view)) == wanted
    assert all(row.place for row in view)  # Each says the folder it was archived from.


@pytest.mark.parametrize("scope", list(Scope))
@pytest.mark.parametrize("query", ["is:starred", "the", "in:inbox -is:read"])
def test_a_view_is_grouped_as_a_folder_is(
    cache: sqlite3.Connection, me: tuple[str, ...], query: str, scope: Scope
) -> None:
    """Explorer browses a view as a folder, in every scope: every level of every mode counts
    the view's rows the List lists in it, its groups' rows are theirs, and its conversations
    are theirs, each in its account."""
    view = matching(query, me)
    if not listed(cache, view, scope):
        pytest.skip(f"{query} lists nothing in the {scope} scope")
    checked = check_levels(cache, view, scope)
    assert all(checked[mode] for mode in Mode), query


@pytest.mark.parametrize("scope", list(Scope))
def test_pages_of_all_inboxes_and_a_view_give_their_unpaged_levels(
    cache: sqlite3.Connection, inboxes: Unified, me: tuple[str, ...], scope: Scope
) -> None:
    """Every level of every mode of All Inboxes and of a view, read a page at a time, each after
    the last group of the one before, gives the groups an unpaged read gives, in its order, with
    the same counts, labels, dates and accounts; and after its last group, a level has none."""
    checked = Counter[Mode]()
    for source in (inboxes, matching("the", me)):
        for mode, days in MODES:
            parents: list[tuple[str, ...]] = [()]
            while parents:
                parent = parents.pop()
                whole = explorer.groups(cache, source, scope, mode, parent, days=days, tz=UTC)
                for limit in (1, 3):
                    found_paged = paged(cache, source, scope, mode, parent, limit=limit, days=days)
                    assert found_paged == whole, (mode, parent, limit)
                if whole:
                    after = explorer.page(
                        cache, source, scope, mode, parent, after=whole[-1], days=days, tz=UTC
                    )
                    assert after == explorer.Page((), False)
                    checked[mode] += len(whole) > 3
                parents += [group.path for group in whole[:2] if not group.leaf]
    assert all(checked[mode] for mode in Mode), "each mode has a level of more than a page"


@pytest.mark.parametrize("scope", list(Scope))
def test_archiving_groups_of_all_inboxes_or_a_view_takes_their_server_rows_by_account(
    cache: sqlite3.Connection, inboxes: Unified, me: tuple[str, ...], scope: Scope
) -> None:
    """The server rows ``e`` archives from groups of All Inboxes or a view are the server rows
    the List lists in them, each once, by the account each is in; the Vault scope lists none."""
    for source in (inboxes, matching("-is:starred", me)):
        months = [
            group
            for year in explorer.groups(cache, source, scope, Mode.DATE, tz=UTC)
            for group in explorer.groups(cache, source, scope, Mode.DATE, year.path, tz=UTC)
        ]
        withins = [explorer.within(Mode.DATE, group.path, tz=UTC) for group in months[:2]]
        chosen = [within for within in withins if within is not None]
        found_rows = explorer.server_rows(cache, source, scope, [*chosen, chosen[0]])
        expected: dict[str, set[int]] = {}
        for within in chosen:
            for row in listed(cache, listing.kept_to(source, within), scope):
                if row.kind == SERVER and row.account is not None:
                    expected.setdefault(row.account, set()).add(row.id)
        assert found_rows == {account: sorted(ids) for account, ids in expected.items()}
        assert bool(found_rows) == (scope is not Scope.VAULT)
        if scope is Scope.ALL:
            assert set(found_rows) == {"personal", "work"}


def test_a_search_inside_all_inboxes_or_a_views_group_finds_only_its_mail(
    cache: sqlite3.Connection, inboxes: Unified, me: tuple[str, ...]
) -> None:
    """A search inside All Inboxes, or inside a view, or a group of either, finds what the same
    search finds across the mail, but only theirs, as the All scope lists them: inside a view,
    what the view's query and the search's both match."""
    view = matching("-is:starred", me)
    for source in (inboxes, view):
        (year, *_) = explorer.groups(cache, source, Scope.ALL, Mode.DATE, tz=UTC)
        within = explorer.within(Mode.DATE, year.path, tz=UTC)
        for kept in (source, listing.kept_to(source, within)):
            rows = set(keys(listed(cache, kept, Scope.ALL)))
            for query in ("is:unread", "the"):
                everywhere = listing.found(cache, query, limit=20_000, tz=UTC, me=me, now=NOW)
                inside = listing.found(
                    cache, query, limit=20_000, tz=UTC, me=me, now=NOW, source=kept
                )
                expected = [key for key in keys(everywhere.rows) if key in rows]
                assert keys(inside.rows) == expected, (query, kept)
                assert expected and not inside.more


def test_a_views_rows_say_their_folders(cache: sqlite3.Connection, me: tuple[str, ...]) -> None:
    """A view's rows each say the account and folder they are in, as its search's hits do, so
    that the reader names the right folder and a write goes to it."""
    query = "is:starred"
    hits = listing.found(cache, query, limit=20_000, tz=UTC, me=me, now=NOW)
    rows = listed(cache, matching(query, me), Scope.ALL)
    assert rows and {(row.kind, row.id): (row.account, row.place) for row in rows} == hits.places


def test_a_group_of_a_view_says_nothing_of_another_scope(
    cache: sqlite3.Connection, me: tuple[str, ...]
) -> None:
    """A view kept to a group is still the view's mail: its rows meet both the view's query and
    the group's condition, in each scope."""
    view = matching("is:starred", me)
    (year, *_) = explorer.groups(cache, view, Scope.ALL, Mode.DATE, tz=UTC)
    kept = listing.kept_to(view, explorer.within(Mode.DATE, year.path, tz=UTC))
    assert isinstance(kept, Matching) and kept.query == view.query
    rows = listed(cache, kept, Scope.ALL)
    assert rows and all(row.starred for row in rows)
    assert len(rows) == year.counts.emails
    assert dataclasses.replace(kept, within=None) == view


def test_a_view_that_matches_nothing_has_no_groups(
    cache: sqlite3.Connection, me: tuple[str, ...]
) -> None:
    """A view whose query rules both sides out lists nothing, and has no group in any mode."""
    view = matching("state:only state:server", me)
    for scope in Scope:
        assert listed(cache, view, scope) == []
        for mode in Mode:
            assert explorer.groups(cache, view, scope, mode, tz=UTC) == []


def test_a_group_of_all_inboxes_says_no_account_but_its_conversations_do(
    cache: sqlite3.Connection, inboxes: Unified
) -> None:
    """In All Inboxes a date or a sender is one group across the accounts, with no account of
    its own, while each conversation says its account; in a folder, none does."""
    years = explorer.groups(cache, inboxes, Scope.ALL, Mode.DATE, tz=UTC)
    assert all(group.account is None for group in years)
    senders = explorer.groups(cache, inboxes, Scope.ALL, Mode.SENDER, tz=UTC)
    assert all(group.account is None for group in senders)
    conversations: list[Group] = explorer.groups(cache, inboxes, Scope.ALL, Mode.CONVERSATION)
    assert {group.account for group in conversations} == {"personal", "work"}
    folder = explorer.groups(cache, inboxes.sources[0], Scope.ALL, Mode.CONVERSATION)
    assert folder and all(group.account is None for group in folder)
