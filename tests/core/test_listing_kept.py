"""What a list keeps showing though a search, or a view's query, no longer finds it (#404).

The TUI keeps listed the message the reader shows, once its read mark has made it read, while
an ``is:unread`` search runs again: so no other hit slides under the cursor, to be come to and
marked read in turn. These tests run against a copy of the demo mailbox, whose header cache they
change as a read mark would.
"""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from mail_archive.core import listing
from mail_archive.core.db import CACHE, CACHE_FILE
from mail_archive.core.db import connect as connect_database
from mail_archive.core.listing import SERVER, Matching, Scope, Source, account_folders
from mail_archive.core.search import hits_of, parse_query
from mail_archive.core.state import attach_vault
from mail_archive.core.vault import open_vault
from mail_archive.demo.mailbox import DemoMailbox
from tests.conftest import copy_demo

#: A list row's message, by its kind and id.
type Key = tuple[int, int]


@pytest.fixture
def cache(demo_mailbox: DemoMailbox, tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """A copy of the demo's header cache, with its vault.db attached, for a test that marks
    messages read in it as a read mark's write does.

    Yields:
        The connection.
    """
    copy = copy_demo(demo_mailbox, tmp_path / "copy")
    path = copy.backends.data_dir / CACHE_FILE
    with closing(connect_database(path, CACHE)) as connection:
        with attach_vault(connection, open_vault(copy.vault_root)):
            yield connection


def mark_read(cache: sqlite3.Connection, key: Key) -> None:
    """Set ``\\Seen`` on a header cache row, as a read mark's write does."""
    assert key[0] == SERVER
    (flags,) = cache.execute("SELECT flags FROM server_messages WHERE id = ?", (key[1],)).fetchone()
    seen = json.dumps(sorted({*json.loads(flags or "[]"), "\\Seen"}))
    with cache:
        cache.execute("UPDATE server_messages SET flags = ? WHERE id = ?", (seen, key[1]))


def gone(cache: sqlite3.Connection, key: Key) -> None:
    """Take a header cache row off the server's present rows, as a move or a delete does."""
    with cache:
        cache.execute("UPDATE server_messages SET present = 0 WHERE id = ?", (key[1],))


def keys(rows: list[listing.Row]) -> list[Key]:
    """Each row's message, in order."""
    return [(row.kind, row.id) for row in rows]


def a_hit_on_the_server(found: listing.Found) -> Key:
    """A hit of a search alone on its row, a header cache row, not its first."""
    return next(
        (row.kind, row.id)
        for row in found.rows[1:]
        if row.kind == SERVER and row.messages == 1 and not row.hits
    )


@pytest.mark.parametrize("conversations", [False, True], ids=["alone", "gathered"])
def test_found_keeps_a_message_it_no_longer_finds_in_its_place_uncounted(
    cache: sqlite3.Connection, conversations: bool
) -> None:
    """A message of an is:unread search, once read, isn't found again; kept, it is listed where
    it was, said not to match and to be in its folder, so that x and e never take it, and isn't
    counted among the matches nor the conversations. Gone from the server, it isn't kept."""
    before = listing.found(cache, "is:unread", limit=400, conversations=conversations)
    key = a_hit_on_the_server(before)
    folder = before.places[key][1]
    mark_read(cache, key)
    plain = listing.found(cache, "is:unread", limit=400, conversations=conversations)
    assert key not in keys(plain.rows) and plain.matches == before.matches - 1
    kept = listing.found(cache, "is:unread", limit=400, conversations=conversations, kept=[key])
    assert keys(kept.rows) == keys(before.rows)  # Where it was: the search's order.
    assert (kept.matches, kept.conversations, kept.places) == (
        plain.matches,
        plain.conversations,
        plain.places,
    )
    row = next(row for row in kept.rows if (row.kind, row.id) == key)
    assert (row.matches, row.keys, row.place, row.unread) == (False, (), folder, False)
    assert kept.kept_places == {key: before.places[key]} and key not in kept.places
    assert kept.place_of(key) == before.places[key] and plain.place_of(key) is None
    assert all(each.matches is None for each in kept.rows if (each.kind, each.id) != key)
    found_one = listing.found(cache, "is:unread", limit=400, conversations=conversations)
    assert keys(found_one.rows) == keys(plain.rows)  # Asked for nothing kept, nothing is.
    gone(cache, key)
    after = listing.found(cache, "is:unread", limit=400, conversations=conversations, kept=[key])
    assert keys(after.rows) == keys(plain.rows)


def test_found_keeps_nothing_for_a_message_it_still_finds(cache: sqlite3.Connection) -> None:
    """A kept message the search still finds is a hit as any other: listed once, counted, and
    not told apart."""
    before = listing.found(cache, "is:unread", limit=400, conversations=True)
    key = a_hit_on_the_server(before)
    kept = listing.found(cache, "is:unread", limit=400, conversations=True, kept=[key, key])
    assert keys(kept.rows) == keys(before.rows) and kept.matches == before.matches
    assert all(row.matches is None for row in kept.rows)


@pytest.mark.parametrize("which", ["newest", "oldest"])
def test_found_keeps_a_message_alone_apart_from_its_conversations_other_hits(
    cache: sqlite3.Connection, which: str
) -> None:
    """found(alone=) keeps a message the search would gather into its conversation's row on a
    row of its own, as the list keeps the message alone under its cursor once a reply has come
    in (#404): the conversation's other hits gather without it, the rows in the search's order;
    nothing is counted twice, and a message alone already is left as it is."""
    before = listing.found(cache, "in:inbox", limit=400, conversations=True)
    row = next(each for each in before.rows if len(each.hits) >= 2)
    edge = row.hits[0] if which == "newest" else row.hits[-1]
    alone = (edge.kind, edge.id)
    apart = listing.found(cache, "in:inbox", limit=400, conversations=True, alone=alone)
    assert (apart.matches, apart.conversations) == (before.matches, before.conversations)
    assert len(apart.rows) == len(before.rows) + 1
    own = next(each for each in apart.rows if (each.kind, each.id) == alone)
    assert own.hits == () and own.messages == 1 and own.matches is None
    rest = tuple(each for each in row.hits if (each.kind, each.id) != alone)
    others = [each for each in apart.rows if set(each.keys) & {(e.kind, e.id) for e in rest}]
    assert len(others) == 1 and set(others[0].keys) == {(e.kind, e.id) for e in rest}
    dates = [(each.internal_date is None, -(each.internal_date or 0)) for each in apart.rows]
    assert dates == sorted(dates)  # Newest first, each row at its newest hit.
    single = next(each for each in before.rows if not each.hits)
    unchanged = listing.found(
        cache, "in:inbox", limit=400, conversations=True, alone=(single.kind, single.id)
    )
    assert keys(unchanged.rows) == keys(before.rows)


def test_hits_of_reads_messages_as_a_searchs_hits_and_leaves_out_those_gone(
    cache: sqlite3.Connection,
) -> None:
    """hits_of() reads messages as a search's hits, in the order asked, whatever a query finds,
    and leaves out one no longer on the server (#404)."""
    found = listing.found(cache, "is:unread", limit=10)
    first, second = found.rows[0], found.rows[1]
    hits = hits_of(cache, [(second.kind, second.id), (first.kind, first.id)])
    assert [(hit.id, hit.account, hit.folder) for hit in hits] == [
        (second.id, *found.places[second.kind, second.id]),
        (first.id, *found.places[first.kind, first.id]),
    ]
    key = a_hit_on_the_server(found)
    gone(cache, key)
    assert hits_of(cache, [key]) == []


@pytest.mark.parametrize("scope", [Scope.ALL, Scope.SERVER])
def test_a_views_mail_keeps_a_row_its_query_no_longer_matches(
    cache: sqlite3.Connection, scope: Scope
) -> None:
    """A view's mail of is:unread, as Explorer lists a group of it, keeps a row it is asked to
    keep once it is read: listed and counted where it was, said not to match; and a kept row
    the query still matches is as any other. Gone from the server, it isn't kept."""
    mail = Matching(parse_query("is:unread"))
    before = listing.page(cache, mail, scope, limit=1000)
    key = next((row.kind, row.id) for row in before[1:] if row.kind == SERVER)
    still = listing.page(cache, Matching(mail.query, kept=(key,)), scope, limit=1000)
    assert still == before  # Unread still: matched, and so not told apart.
    mark_read(cache, key)
    kept = Matching(mail.query, kept=(key,))
    rows = listing.page(cache, kept, scope, limit=1000)
    assert keys(rows) == keys(before)
    row = next(row for row in rows if (row.kind, row.id) == key)
    assert (row.matches, row.unread) == (False, False)
    assert listing.size(cache, kept, scope).rows == len(before)
    assert listing.size(cache, mail, scope).rows == len(before) - 1
    assert listing.last_page(cache, kept, scope, limit=1000) == rows
    gone(cache, key)
    assert key not in keys(listing.page(cache, kept, scope, limit=1000))


def test_holds_says_whether_a_folder_still_lists_a_message(cache: sqlite3.Connection) -> None:
    """holds() says whether a folder lists a message in a scope, as a row or as one of the
    messages of a conversation's row: an INBOX row, though it isn't its conversation's newest;
    not a row of another folder, nor one gone from the server, nor a server row in the Vault
    scope (#404)."""
    folders = {folder.name: folder for folder in account_folders(cache, "work")}
    inbox = folders["INBOX"].source
    archive = folders["Archive"].source
    assert isinstance(inbox, Source) and isinstance(archive, Source)
    rows = listing.page(cache, inbox, Scope.ALL, limit=1000, conversations=True)
    server_rows = [row for row in rows if row.kind == SERVER]
    assert server_rows
    every = {(row.kind, row.id) for row in listing.page(cache, inbox, Scope.SERVER, limit=1000)}
    listed = {(row.kind, row.id) for row in server_rows}
    hidden = sorted(every - listed)  # A conversation's older message, under its row.
    assert hidden, "the demo's work INBOX has no conversation of two messages there"
    for key in [*sorted(listed)[:10], *hidden[:10]]:
        assert listing.holds(cache, inbox, Scope.ALL, key)
        assert not listing.holds(cache, archive, Scope.ALL, key)
        assert not listing.holds(cache, inbox, Scope.VAULT, key)
    key = (server_rows[0].kind, server_rows[0].id)
    gone(cache, key)
    assert not listing.holds(cache, inbox, Scope.ALL, key)
