"""A search or a view of unread mail with the read mark on (D21, #404).

Opening a message marks it read, once each time the reader comes to it (#318). In a list whose
rows depend on ``\\Seen``, as an ``is:unread`` or ``-is:read`` search's, or a saved view's of
one, the read mark's job's end runs the search again, which no longer finds the message. Before
#404 the next hit slid under the cursor, the reader came to it, and it was marked read too, one
after another, with no key pressed: 55 ``UID STORE``s on the TUI tests' demo. Now the message
the reader shows stays listed, under the cursor, while the search, run again, no longer finds it
only because its flags changed, until the cursor leaves it or the user runs the search again; a
message that left the list's mail (``#``, ``m``, a sync that finds it gone) goes as before, and
the row that takes its place is come to, with its one read mark, which sets off no other.

In a folder's list, a re-read that can't put the cursor back on its row, though the folder still
lists its message, as when a new message takes an expanded conversation off the pages it reads
(#382), leaves the cursor on another row, which the reader shows but doesn't come to: no read
mark is sent for it.
"""

import dataclasses
from contextlib import closing
from datetime import UTC, timedelta
from pathlib import Path

import pytest
from textual.pilot import Pilot

from mail_archive.backends import Backends
from mail_archive.core import listing
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.listing import Row
from mail_archive.core.state import attach_vault
from mail_archive.core.sync import sync_account
from mail_archive.core.vault import MARKER, open_vault
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import writing
from mail_archive.tui.app import SEARCH_LIMIT, MailArchiveApp
from mail_archive.tui.screens.writing import ConfirmDelete
from mail_archive.tui.widgets.explorer import ExplorerTree
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.sidebar import Sidebar
from tests.conftest import DEMO_SEED, DEMO_SIZE
from tests.messages import crlf
from tests.tui.helpers import NOW, SIZE, app_on, config_of, said, settle
from tests.tui.test_conversations import (
    LENGTH,
    START,
    app_of,
    garden_server,
    made_backends,
    message,
    single,
)
from tests.tui.test_explorer import shown
from tests.tui.test_search_conversations import saved_view
from tests.tui.test_writes import done, to_folder, until

#: A list row's message, by its kind and id.
type Key = tuple[int, int]


@pytest.fixture
def demo(tmp_path: Path) -> DemoMailbox:
    """The TUI tests' demo, of this test's own, whose servers its read marks change.

    Returns:
        The demo, built: synced, partly archived, and with only-copy mail.
    """
    built = DemoMailbox(tmp_path / "demo", size=DEMO_SIZE, seed=DEMO_SEED)
    built.build()
    return built


def stores(demo: DemoMailbox) -> list[tuple[str, str | None, tuple[int, ...]]]:
    """Each UID STORE of flags the demo's servers have taken, by account, folder and UIDs."""
    return [
        (account, call.folder, call.uids)
        for account, server in demo.servers.items()
        for call in server.calls.matching("store_flags")
    ]


def forget_calls(demo: DemoMailbox) -> None:
    """Forget what the demo's servers have been asked, so far."""
    for server in demo.servers.values():
        server.calls.clear()


def found_now(backends: Backends, query: str) -> set[Key]:
    """What a search finds in the header cache now, each hit by its row, as another process
    would read it."""
    root = config_of(backends).vault
    vault = open_vault(root) if (root / MARKER).is_file() else None
    with closing(connect(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with attach_vault(cache, vault):
            found = listing.found(cache, query, limit=SEARCH_LIMIT, now=NOW, tz=UTC)
    return {(row.kind, row.id) for row in found.rows}


def rows_of(app: MailArchiveApp) -> list[Row | None]:
    """The list's rows, top to bottom."""
    messages = app.query_one(MessageList)
    return [messages.row_at(index) for index in range(messages.rows)]


def markable(app: MailArchiveApp, row: Row | None) -> bool:
    """Whether a list row is one message alone that the reader's coming to marks read (D21)."""
    return row is not None and row.messages == 1 and writing.read_on_open(app.config, row)


def shown_key(app: MailArchiveApp) -> Key | None:
    """The message the reader shows alone, by its row."""
    row = app.query_one(ReaderPane).row
    return None if row is None else (row.kind, row.id)


async def no_key(pilot: Pilot[None], app: MailArchiveApp) -> None:
    """Wait as a user who presses no key: until the app has done all it set off, and a while
    more, in which a read mark's end could set off another."""
    for _ in range(3):
        await settle(pilot, seconds=60)
        await done(pilot, app)
        await pilot.pause(0.3)
    await settle(pilot, seconds=60)


async def to_view(pilot: Pilot[None], app: MailArchiveApp, view_id: int) -> None:
    """Move the sidebar's cursor onto a saved view, which shows it, as a user does."""
    await pilot.press("h")
    sidebar = app.query_one(Sidebar)
    sidebar.move_cursor(sidebar._view_nodes[view_id])
    await settle(pilot, seconds=30)
    shown_view = app._view_shown()
    assert shown_view is not None and shown_view.id == view_id
    await pilot.press("l")


@pytest.mark.parametrize(
    "how",
    ["a search of is:unread", "a search of -is:read", "a view of is:unread"],
)
async def test_unread_mail_listed_with_no_key_pressed_marks_only_the_hit_shown_first(
    demo: DemoMailbox, how: str
) -> None:
    """With mark_read_on_open on, an is:unread search typed in the TUI, a -is:read one, or a
    saved view of is:unread opened from the sidebar, then no key: at most one UID STORE, the
    first hit's, which the reader shows; every other hit stays unread on the server, in the
    header cache and in the list. On main, before #404, the search ran on through the hits, 55
    UID STOREs on this demo, stopping at a hit only the vault holds (#404)."""
    query = "-is:read" if "-is:read" in how else "is:unread"
    before = found_now(demo.backends, query)
    assert len(before) > 10, "the demo has too little unread mail for the test"
    view = saved_view(demo.backends, "Unread", "is:unread") if "view" in how else None
    app = app_on(demo, mark_read=True)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        forget_calls(demo)
        if view is None:
            await pilot.press("slash", *query, "enter")
        else:
            await to_view(pilot, app, view.id)
        await no_key(pilot, app)
        made = stores(demo)
        assert len(made) <= 1, f"{len(made)} read marks with no key pressed: {made}"
        first = shown_key(app)
        assert first is not None
        left = found_now(demo.backends, query)
        assert before - left <= {first} and len(left) >= len(before) - 1
        others = [row for row in rows_of(app) if row is not None and (row.kind, row.id) != first]
        assert others and all(row.unread for row in others)
        search = app._search
        assert search is not None and search.found is not None
        assert search.found.matches == len(left)  # The header counts what the search finds.
        if made:  # The first hit's read mark: the reader's message, read, listed under the cursor.
            current = app.query_one(MessageList).current
            assert current is not None and (current.kind, current.id) == first
            assert not current.unread and first not in left
            assert current.matches is False and first not in search.found.places


async def search_unread(pilot: Pilot[None], app: MailArchiveApp) -> None:
    """Type an is:unread search, and wait for it and the read mark of the hit it shows first."""
    await pilot.press("slash", *"is:unread", "enter")
    await no_key(pilot, app)


async def test_j_marks_the_hit_it_moves_to_once_and_u_leaves_the_hit_shown_unread(
    demo: DemoMailbox,
) -> None:
    """In an is:unread search, with mark_read_on_open on, the reader comes to a hit that opening
    marks read, and j to the next, which opening marks read too: one UID STORE each, for that
    message alone, and no other. U on the hit then shown marks it unread, on the server, in the
    header cache and in the list, where it stays a hit under the cursor; and no read mark follows
    (#404)."""
    app = app_on(demo, mark_read=True)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await search_unread(pilot, app)
        messages = app.query_one(MessageList)
        rows = rows_of(app)
        index = next(
            n
            for n in range(1, len(rows) - 1)
            if markable(app, rows[n]) and markable(app, rows[n + 1])
        )
        first, second = rows[index], rows[index + 1]
        assert first is not None and second is not None
        forget_calls(demo)
        messages.move_to(index)  # The reader comes to it, as a click would bring it.
        await no_key(pilot, app)
        assert len(stores(demo)) == 1 and shown_key(app) == (first.kind, first.id)
        await pilot.press("j")
        await no_key(pilot, app)
        assert len(stores(demo)) == 2 and shown_key(app) == (second.kind, second.id)
        key = (second.kind, second.id)
        assert key not in found_now(demo.backends, "is:unread")
        current = messages.current
        assert current is not None and (current.kind, current.id) == key and not current.unread
        listed_now = {(row.kind, row.id) for row in rows_of(app) if row is not None}
        assert (first.kind, first.id) not in listed_now  # The cursor left it: no longer kept.
        await pilot.press("x")  # Kept, it isn't a hit: x and e pass it over, saying why.
        await pilot.press("e")
        await settle(pilot)
        assert said(app)[-2:] == [
            "This message doesn't match the search, so it can't be selected.",
            "Nothing to archive: this message doesn't match the search.",
        ]
        assert messages.selected == set() and "archive" not in app.jobs
        await pilot.press("U")
        await no_key(pilot, app)
        assert len(stores(demo)) == 3  # U's own, and nothing after it.
        assert key in found_now(demo.backends, "is:unread")  # Unread in the cache, as U left it.
        current = messages.current
        assert current is not None and (current.kind, current.id) == key and current.unread
        assert shown_key(app) == key


async def test_hash_on_a_hit_marks_at_most_the_hit_that_takes_its_place(demo: DemoMailbox) -> None:
    """In an is:unread search, with mark_read_on_open on, # deletes the hit the reader shows,
    which its read mark left listed under the cursor: the row that takes its place is come to,
    and marked read, once, and no other read mark follows (#404)."""
    app = app_on(demo, mark_read=True)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await search_unread(pilot, app)
        messages = app.query_one(MessageList)
        rows = rows_of(app)
        index = next(
            n
            for n in range(1, len(rows) - 1)
            if markable(app, rows[n]) and markable(app, rows[n + 1])
        )
        messages.move_to(index)
        await no_key(pilot, app)
        deleted = shown_key(app)
        forget_calls(demo)
        await pilot.press("number_sign")
        await settle(pilot)
        assert isinstance(app.screen, ConfirmDelete)
        await pilot.pause(0.5)  # The confirmation ignores Enter until it can have been read.
        await pilot.press("enter")
        await no_key(pilot, app)
        made = stores(demo)
        assert len(made) <= 1, made
        taken = shown_key(app)
        assert taken is not None and taken != deleted
        if made:
            assert taken not in found_now(demo.backends, "is:unread")  # Its own read mark.
        others = [row for row in rows_of(app) if row is not None and (row.kind, row.id) != taken]
        assert all(row.unread for row in others)


def marking_app(backends: Backends) -> MailArchiveApp:
    """The app on a made mailbox, with mark_read_on_open on."""
    app = app_of(backends)
    app.config = dataclasses.replace(app.config, mark_read_on_open=True)
    return app


def garden_stores(server: object) -> list[tuple[str | None, tuple[int, ...]]]:
    """Each UID STORE of flags a made mailbox's server has taken, by folder and UIDs."""
    return [(call.folder, call.uids) for call in server.calls.matching("store_flags")]  # type: ignore[attr-defined]


async def test_an_unread_searchs_conversation_marks_only_the_message_its_thread_view_shows(
    tmp_path: Path,
) -> None:
    """An is:unread search on the made mailbox gathers the conversation's unread messages into
    one row, its first, whose thread view opens at its newest hit and marks that one read, with
    mark_read_on_open on. With no key, nothing else is marked: the search, run again as the read
    mark ends, keeps the conversation's row as the reader came to it, and the thread view on
    the message it shows, rather than open it afresh at the next hit and mark that one too, and
    so on (#404)."""
    server = garden_server()
    backends = made_backends(tmp_path / "garden", server)
    app = marking_app(backends)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await done(pilot, app)  # INBOX's thread view marked its newest message read.
        server.calls.clear()
        unread = found_now(backends, "is:unread")
        await pilot.press("slash", *"is:unread", "enter")
        await no_key(pilot, app)
        reader = app.query_one(ReaderPane)
        assert reader.in_conversation and reader.current is not None
        made = garden_stores(server)
        assert len(made) == 1, made  # The thread view's current message's alone.
        current = reader.current
        assert found_now(backends, "is:unread") == unread - {(current.kind, current.id)}
        row = app.query_one(MessageList).current
        assert row is not None and row.thread == reader.row.thread  # type: ignore[union-attr]


async def test_x_and_e_take_a_kept_conversations_hits_and_the_reader_names_their_folder(
    tmp_path: Path,
) -> None:
    """An is:unread search typed in Sent finds the made conversation's unread messages, all in
    INBOX, and its thread view marks the newest read, kept among the row's hits. x selects every
    hit the row stands for, the kept one too, and e archives the same, none left out as of no
    account; and the reader says the row is in INBOX, where its messages are, not in Sent, where
    the search was typed (#404, review)."""
    server = garden_server(length=8)
    backends = made_backends(tmp_path / "kept", server)
    app = marking_app(backends)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await done(pilot, app)
        await to_folder(pilot, app, "work", "Sent")
        await no_key(pilot, app)
        await pilot.press("l")
        await pilot.press("slash", *"is:unread", "enter")
        await no_key(pilot, app)
        messages = app.query_one(MessageList)
        row = messages.current
        search = app._search
        assert row is not None and row.messages > 1 and search is not None
        assert search.found is not None and (row.kind, row.id) not in search.found.places
        hits = sorted(edge.id for edge in row.hits)
        requests = app._archive_requests()
        assert not isinstance(requests, str)
        assert [(each.account.id, each.ids) for each in requests] == [("work", tuple(hits))]
        assert app._folder_label(row) == "INBOX · Work"
        messages.toggle_selection()
        assert sorted(row_id for _, row_id in messages.selected) == hits


def reader_shows(app: MailArchiveApp) -> Key | None:
    """The message the reader shows: the thread view's current one, else the one shown."""
    reader = app.query_one(ReaderPane)
    row = reader.current if reader.in_conversation else reader.row
    return None if row is None else (row.kind, row.id)


@pytest.mark.parametrize(
    "shape", ["a conversation below", "a message at the top", "a conversation at the top"]
)
async def test_a_reply_to_the_conversation_under_the_cursor_marks_nothing(
    tmp_path: Path, shape: str
) -> None:
    """In an is:unread search, with mark_read_on_open on, the reader shows a hit that its read
    mark has made read, kept listed under the cursor: a conversation's row, below newer hits or
    the search's first, or a message alone, the first. A reply in that conversation comes in,
    synced by another connection, and the search runs again, with no key pressed. The reply
    makes the conversation the newest, and its row a new one: the cursor stays with it, and the
    reader keeps the message it shows, rather than come to the reply, or to the row that slid
    into the cursor's place, and mark that read. No UID STORE (#404, review)."""
    server = FakeImapServer()
    server.add_folder("Sent", special_use="\\Sent")
    for part in range(2):  # The conversation, unread.
        server.add_message("INBOX", bake_sale(part), internal_date=START + timedelta(minutes=part))
    newer = {"a conversation below": 3, "a message at the top": 0, "a conversation at the top": 1}
    for number in range(newer[shape]):  # Newer notes: the folder's first is marked at the start.
        when = START + timedelta(hours=1 + number)
        server.add_message("INBOX", single(20 + number), internal_date=when)
    for number in range(3):  # Older notes.
        when = START - timedelta(days=1 + number)
        server.add_message("INBOX", single(30 + number), internal_date=when)
    backends = made_backends(tmp_path / "reply", server)
    app = marking_app(backends)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await done(pilot, app)
        await pilot.press("slash", *"is:unread", "enter")
        await no_key(pilot, app)
        messages = app.query_one(MessageList)
        if shape == "a conversation below":
            rows = rows_of(app)
            messages.move_to(next(n for n, row in enumerate(rows) if row and row.messages > 1))
            await no_key(pilot, app)
        row = messages.current
        assert row is not None and (row.messages > 1) is (shape != "a message at the top")
        showing = reader_shows(app)
        assert showing is not None
        server.calls.clear()
        server.add_message("INBOX", bake_sale(2), internal_date=START + timedelta(hours=10))
        with closing(connect(backends.data_dir / CACHE_FILE, CACHE)) as cache:
            with server.connect() as session:
                assert sync_account(session, cache, "work").swept
        app.refresh_mail()
        await no_key(pilot, app)
        assert garden_stores(server) == []
        assert reader_shows(app) == showing
        current = messages.current
        assert current is not None and current.thread == row.thread


async def test_an_unread_view_in_explorer_marks_only_the_message_shown(demo: DemoMailbox) -> None:
    """A saved view of is:unread, shown in Explorer, lists a month's unread mail: the reader
    comes to one of its messages, and marks it read; with no key, nothing else is marked, as
    the view's list, read again as the read mark ends, keeps that message listed under the
    cursor (#404, #163). The read mark is turned on only once the month's messages show, so
    that what the view's List does first marks nothing."""
    view = saved_view(demo.backends, "Unread", "is:unread")
    app = app_on(demo)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await to_view(pilot, app, view.id)
        await no_key(pilot, app)
        await pilot.press("v")  # Explorer, by date.
        await settle(pilot, seconds=30)
        tree = app.query_one(ExplorerTree)
        assert tree.display
        tree.move_to(0)
        assert tree.expand()  # The newest year's months.
        await settle(pilot, seconds=30)
        months = [group for group in shown(tree) if len(group.path) == 2]
        month = max(months, key=lambda group: group.counts.emails)
        tree.move_to(next(n for n, group in enumerate(shown(tree)) if group.path == month.path))
        await settle(pilot)
        await pilot.press("enter")
        await no_key(pilot, app)
        messages = app.query_one(MessageList)
        assert messages.display and app._group is not None
        app.config = dataclasses.replace(app.config, mark_read_on_open=True)
        rows = rows_of(app)
        index = next(n for n in range(1, len(rows)) if markable(app, rows[n]))
        assert stores(demo) == []
        messages.move_to(index)
        await no_key(pilot, app)
        made = stores(demo)
        assert len(made) == 1, f"{len(made)} read marks with no key pressed: {made}"
        key = shown_key(app)
        current = messages.current
        assert current is not None and (current.kind, current.id) == key
        others = [row for row in rows_of(app) if row is not None and (row.kind, row.id) != key]
        assert others and all(row.unread for row in others)


#: How many rows, newer than the made conversation, list above it in INBOX: enough that the
#: list's read of the pages in view, far down the folder, doesn't read its first page.
NOTES = 200


def bake_sale(part: int) -> bytes:
    """A message of a conversation apart from the made one: its first, then each a reply to the
    one before."""
    lines = [
        f"Date: Tue, 01 Sep 2026 0{part}:00:00 +0000",
        "From: Lena Park <lena@example.com>",
        "To: tobias@example.org",
        f"Subject: {'Re: ' if part else ''}Bake sale",
        f"Message-ID: <bake-sale-{part}@example.com>",
    ]
    if part:
        earlier = " ".join(f"<bake-sale-{number}@example.com>" for number in range(part))
        lines += [f"References: {earlier}", f"In-Reply-To: <bake-sale-{part - 1}@example.com>"]
    lines += ["MIME-Version: 1.0", "Content-Type: text/plain; charset=utf-8", "", "Cakes.", ""]
    return crlf("\n".join(lines))


@pytest.mark.parametrize("onto", ["a note", "a conversation"])
async def test_a_reread_that_takes_the_expanded_conversation_off_the_pages_read_marks_nothing(
    tmp_path: Path, onto: str
) -> None:
    """In a folder's list, with the made conversation expanded far down INBOX and the cursor on
    its row, a new message of it, synced by another connection, takes the row to the top,
    off the pages the list reads again: the list shows it collapsed and the cursor lands on the
    row that moved into its place, as before (#382, in Later), a note or a conversation of two.
    The reader shows it, a conversation in its thread view, but sends no read mark for it, nor
    for the conversation's message the thread view shows, with mark_read_on_open on: the user
    didn't come to it (#404)."""
    server = garden_server()
    notes = NOTES - 1 if onto == "a conversation" else NOTES
    for number in range(notes):  # Newer than the conversations, so listed above them.
        when = START + timedelta(hours=LENGTH + 2 + number)
        server.add_message("INBOX", single(10 + number), internal_date=when)
    if onto == "a conversation":  # Newer than the made conversation, older than the notes.
        for part in range(2):
            when = START + timedelta(hours=LENGTH, minutes=10 * part)
            server.add_message("INBOX", bake_sale(part), internal_date=when)
    backends = made_backends(tmp_path / "far", server)
    app = marking_app(backends)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await done(pilot, app)
        messages = app.query_one(MessageList)
        messages.move_to(NOTES)  # The conversation, below the notes, on the list's fifth page.
        await settle(pilot, seconds=30)
        await done(pilot, app)
        row = messages.current
        assert row is not None and row.messages == LENGTH
        await pilot.press("right")
        await settle(pilot, seconds=30)
        await done(pilot, app)
        row = messages.current
        assert row is not None and messages.opened is row
        server.calls.clear()
        arrived = START + timedelta(hours=LENGTH + 2 + NOTES)  # The folder's newest now.
        server.add_message("INBOX", message(LENGTH), internal_date=arrived)
        with closing(connect(backends.data_dir / CACHE_FILE, CACHE)) as cache:
            with server.connect() as session:
                assert sync_account(session, cache, "work").swept
        app.refresh_mail()
        await settle(pilot, seconds=30)
        await done(pilot, app)
        landed = messages.current
        assert landed is not None and messages.opened is None
        assert landed.messages == (2 if onto == "a conversation" else 1)
        assert landed.unread  # Not come to, so not marked read: as the cache has it.
        reader = app.query_one(ReaderPane)
        assert reader.row is not None and (reader.row.kind, reader.row.id) == (
            landed.kind,
            landed.id,
        )
        if onto == "a conversation":
            await until(
                pilot, lambda: reader.loaded is not None, "the thread view's message, opened"
            )
            await settle(pilot, seconds=30)
            await done(pilot, app)
            assert reader.in_conversation and reader.current is not None
            assert reader.current.unread
        assert garden_stores(server) == []
