"""Explorer on All Inboxes and a saved view in the TUI (#163): ``v`` browses either as it browses
a folder, with the same levels, counts and keys; switching between them in the sidebar reads
the tree again, and the bar and the title say which it shows; a conversation, which is its
account's, says its account; and where Explorer was left in each survives a restart (D19).
"""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC
from pathlib import Path

import pytest
from textual.pilot import Pilot

from mail_archive.core import explorer, listing
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.explorer import Group, Mode, Position
from mail_archive.core.listing import SERVER, Listed, Matching, Scope
from mail_archive.core.search import parse_query
from mail_archive.core.state import Place, attach_vault
from mail_archive.core.vault import open_vault
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui.app import SEARCH_LIMIT, MailArchiveApp
from mail_archive.tui.widgets.explorer import ExplorerBar, ExplorerTree
from mail_archive.tui.widgets.list_header import ListHeader
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.sidebar import AllInboxes, Sidebar
from tests.tui.helpers import NOW, SIZE, app_on, screen_text, settle
from tests.tui.test_actions import notes, until, vault_rows, with_servers
from tests.tui.test_explorer import shown, to_group
from tests.tui.test_ui_state import kept
from tests.tui.test_views import view_named


@pytest.fixture
def served(demo_mailbox: DemoMailbox, tmp_path: Path) -> Iterator[DemoMailbox]:
    """A copy of the shared demo, with its servers, which archiving reads."""
    yield from with_servers(demo_mailbox, tmp_path / "served")


@pytest.fixture
def cache(demo_mailbox: DemoMailbox) -> Iterator[sqlite3.Connection]:
    """The demo's header cache, with its vault attached, as another process would read it.

    Yields:
        The connection.
    """
    with closing(connect(demo_mailbox.backends.data_dir / CACHE_FILE, CACHE)) as connection:
        with attach_vault(connection, open_vault(demo_mailbox.vault_root)):
            yield connection


def starred(app: MailArchiveApp) -> Matching:
    """The Starred view's mail, as the app reads it: with my addresses and its clock."""
    return Matching(parse_query("is:starred"), me=tuple(app.config.addresses), now=NOW, tz=UTC)


def levels(cache: sqlite3.Connection, source: Listed, scope: Scope, mode: Mode) -> list[Group]:
    """A level's groups as core counts them, unpaged."""
    return explorer.groups(cache, source, scope, mode, tz=UTC)


def crumbs(app: MailArchiveApp) -> list[str]:
    """The bar's breadcrumbs."""
    return app.query_one(ExplorerBar).crumbs


def title(app: MailArchiveApp) -> str:
    """The title above the list's pane."""
    return str(app.query_one("#list-pane").border_title)


async def to_view(pilot: Pilot[None], app: MailArchiveApp, name: str) -> None:
    """Move the sidebar's cursor onto a saved view, which shows it."""
    sidebar = app.query_one(Sidebar)
    await pilot.press("h")
    sidebar.move_cursor(sidebar._view_nodes[view_named(app, name)])
    await settle(pilot)


async def to_inboxes(pilot: Pilot[None], app: MailArchiveApp) -> None:
    """Move the sidebar's cursor onto All Inboxes, which shows them."""
    sidebar = app.query_one(Sidebar)
    await pilot.press("h")
    sidebar.move_cursor(sidebar._inboxes_node)
    await settle(pilot)


async def test_v_shows_all_inboxes_as_a_tree_of_every_inbox(
    demo_mailbox: DemoMailbox, cache: sqlite3.Connection
) -> None:
    """``v`` on All Inboxes shows them in Explorer: its levels are every account's INBOX rows,
    grouped as a folder's are, adding up to what their List lists; a month's messages are the
    INBOXes' rows of that month, from each account; by conversation, each says its account; and
    ``v`` again brings back their List."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("g", "a")
        await settle(pilot)
        inboxes = app.folder
        assert isinstance(inboxes, AllInboxes)
        await pilot.press("v")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        assert tree.display and app.focused is tree and not app.query_one("#reader").display
        years = levels(cache, inboxes.source, Scope.ALL, Mode.DATE)
        assert shown(tree) == years
        total = listing.size(cache, inboxes.source, Scope.ALL).rows
        assert total == sum(
            listing.size(cache, folder.source, Scope.ALL).rows
            for folder in inboxes.inboxes
            if folder.source is not None
        )
        assert sum(group.counts.emails for group in years) == total
        assert title(app) == "All Inboxes · Explorer" and crumbs(app)[0] == "All Inboxes"
        assert any("S search inboxes" in line for line in screen_text(app))
        await pilot.press("enter")
        await settle(pilot)
        month = shown(tree)[1]
        await pilot.press("j", "enter")
        await settle(pilot)
        messages = app.query_one(MessageList)
        within = explorer.within(Mode.DATE, month.path, tz=UTC)
        rows = listing.page(cache, listing.kept_to(inboxes.source, within), Scope.ALL, limit=1000)
        assert messages.display and messages.rows == len(rows) == month.counts.emails
        assert messages.current == rows[0]
        assert {row.account for row in rows} == {"personal", "work"}
        for keys in (["backspace"], ["b"], ["b"]):  # Each once its level is read (#245).
            await pilot.press(*keys)
            await settle(pilot)
        conversations = levels(cache, inboxes.source, Scope.ALL, Mode.CONVERSATION)
        assert shown(tree) == conversations[: tree.lines]
        names = {"personal": "Personal", "work": "Work"}
        for y, group in enumerate(shown(tree)[:10]):  # Each line names its account.
            line = "".join(segment.text for segment in tree.render_line(y))
            assert group.account is not None and names[group.account] in line, line
        await pilot.press("v")
        await settle(pilot)
        assert not tree.display and messages.display and title(app) == "All Inboxes"


async def test_explorer_browses_a_view_by_what_its_query_finds(
    demo_mailbox: DemoMailbox, cache: sqlite3.Connection
) -> None:
    """``S`` in a view's List searches inside the view, and the header's hint and Esc both give
    the view back. ``v`` on a view shows it in Explorer, the view still shown: its levels are
    the rows its query finds, adding up to what its search finds; a month's messages are its
    rows of that month, each matching its query; ``/`` searches inside the month, and the hint
    and Esc give the view's tree back; Esc then gives back the folder under the view."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        under = app.folder
        await to_view(pilot, app, "Starred")
        await pilot.press("S", *"-is:unread", "enter")
        await settle(pilot)
        note = app.query_one(ListHeader).note
        assert note is not None and "-is:unread  in Starred" in note.plain
        assert "back to Starred" in note.plain, note.plain
        await pilot.press("escape")
        await settle(pilot)
        view = app._view_shown()
        assert view is not None and view.name == "Starred" and not app._exploring()
        await pilot.press("v")
        await settle(pilot)
        view = app._view_shown()
        tree = app.query_one(ExplorerTree)
        assert view is not None and view.name == "Starred" and tree.display
        mail = starred(app)
        years = levels(cache, mail, Scope.ALL, Mode.DATE)
        assert shown(tree) == years
        hits = listing.found(
            cache, "is:starred", limit=SEARCH_LIMIT, me=app.config.addresses, now=NOW
        )
        assert not hits.more
        assert sum(group.counts.emails for group in years) == len(hits.rows)
        assert title(app) == "Starred · Explorer" and crumbs(app)[0] == "Starred"
        await pilot.press("l", "enter")
        await settle(pilot)
        month = shown(tree)[1]
        assert month.path[:1] == years[0].path
        await to_group(pilot, tree, month.path)
        await pilot.press("enter")
        await settle(pilot)
        messages = app.query_one(MessageList)
        within = explorer.within(Mode.DATE, month.path, tz=UTC)
        rows = listing.page(cache, listing.kept_to(mail, within), Scope.ALL, limit=1000)
        assert messages.display and messages.rows == len(rows) == month.counts.emails
        assert all(row.starred for row in rows) and messages.current == rows[0]
        assert crumbs(app)[:1] == ["Starred"] and crumbs(app)[-1] == month.label
        await pilot.press("slash", *"-is:unread", "enter")
        await settle(pilot)
        found = app._search.found if app._search is not None else None
        assert found is not None and found.rows
        inside = {(row.kind, row.id) for row in rows}
        assert all((row.kind, row.id) in inside and not row.unread for row in found.rows)
        note = app.query_one(ListHeader).note
        assert note is not None and f"in Starred › {month.path[0]} › {month.label}" in note.plain
        assert "back to Starred" in note.plain, note.plain
        await pilot.press("escape")
        await settle(pilot)
        shown_view = app._view_shown()
        assert shown_view is not None and shown_view.id == view.id and app._exploring()
        assert app._group is not None and app._group.path == month.path  # As it was left.
        assert messages.rows == len(rows)
        await pilot.press("escape")
        await settle(pilot)
        assert app._view_shown() is None and app.folder == under and not app._exploring()


async def test_switching_scope_reads_the_tree_again_and_says_which_it_shows(
    demo_mailbox: DemoMailbox, cache: sqlite3.Connection
) -> None:
    """With a folder, All Inboxes and a view each left in Explorer, the sidebar's cursor moving
    from one to the next reads the tree again for it, and the title and the bar's breadcrumbs
    say which it shows; the scope switch reads it again in the new scope, a view's too. Each
    one's place is kept (D19), so the next launch opens the view it was left in, in Explorer."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        folder = app.folder
        assert folder is not None and folder.source is not None
        await pilot.press("v")
        await settle(pilot)
        await to_inboxes(pilot, app)
        inboxes = app.folder
        assert isinstance(inboxes, AllInboxes)
        await pilot.press("v")
        await settle(pilot)
        await to_view(pilot, app, "Starred")
        await pilot.press("v")
        await settle(pilot)
        mail = starred(app)
        tree = app.query_one(ExplorerTree)
        sidebar = app.query_one(Sidebar)
        visits = [
            (sidebar._folder_nodes["personal", "INBOX"], folder.source, "INBOX · Personal"),
            (sidebar._inboxes_node, inboxes.source, "All Inboxes"),
            (sidebar._view_nodes[view_named(app, "Starred")], mail, "Starred"),
        ]
        for node, source, named in visits * 2:
            sidebar.move_cursor(node)
            await settle(pilot)
            assert tree.display, named
            assert shown(tree) == levels(cache, source, Scope.ALL, Mode.DATE), named
            assert title(app) == f"{named} · Explorer"
            first = named.split(" · ")[-1] if " · " in named else named
            assert crumbs(app)[0] == first
        await pilot.press("z", "z")
        await settle(pilot)
        assert app.scope is Scope.VAULT
        assert shown(tree) == levels(cache, mail, Scope.VAULT, Mode.DATE)
        assert (
            sum(group.counts.emails for group in shown(tree))
            == listing.size(cache, mail, Scope.VAULT).rows
        )
    state = dict(kept(demo_mailbox))
    view = view_named(app, "Starred")
    assert Position.loads(state["explorer_in:all_inboxes"]).shown
    assert Position.loads(state[f"explorer_in:view:{view}"]).shown
    assert state["left_in"] == f"view:{view} over all_inboxes"  # The last move's.

    again = app_on(demo_mailbox)
    async with again.run_test(size=SIZE) as pilot:
        await settle(pilot)
        shown_view = again._view_shown()
        assert shown_view is not None and shown_view.id == view and again._exploring()
        tree = again.query_one(ExplorerTree)
        assert shown(tree) == levels(cache, starred(again), Scope.VAULT, Mode.DATE)
        assert title(again) == "Starred · Explorer"


async def test_e_on_a_month_of_all_inboxes_archives_it_in_each_account(
    served: DemoMailbox,
) -> None:
    """``x`` selects a month of All Inboxes and ``e`` archives it: every message the month lists
    on either account's server is in the vault after, through one request for each account, and
    nothing else was archived."""
    app = app_on(served)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await pilot.press("g", "a")
        await settle(pilot)
        inboxes = app.folder
        assert isinstance(inboxes, AllInboxes)
        path = served.backends.data_dir / CACHE_FILE
        with (
            closing(connect(path, CACHE)) as cache,
            attach_vault(cache, open_vault(served.vault_root)),
        ):
            waiting: dict[str, set[tuple[int, int]]] = {}
            for year in levels(cache, inboxes.source, Scope.ALL, Mode.DATE):
                for month in explorer.groups(
                    cache, inboxes.source, Scope.ALL, Mode.DATE, year.path, tz=UTC
                ):
                    within = explorer.within(Mode.DATE, month.path, tz=UTC)
                    kept_to = listing.kept_to(inboxes.source, within)
                    waiting = {}
                    for row in listing.page(cache, kept_to, Scope.ALL, limit=1000):
                        if row.kind == SERVER and row.state.place is Place.SERVER_ONLY:
                            (uidvalidity, uid) = cache.execute(
                                "SELECT uidvalidity, uid FROM server_messages WHERE id = ?",
                                (row.id,),
                            ).fetchone()
                            waiting.setdefault(row.account or "", set()).add((uidvalidity, uid))
                    if len(waiting) == 2:
                        break
                if len(waiting) == 2:
                    break
        assert set(waiting) == {"personal", "work"}, "a month with mail to archive in each"
        before = {
            account: {(uidvalidity, uid) for _, uidvalidity, uid, _ in vault_rows(served, account)}
            for account in waiting
        }
        await pilot.press("l", "v")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        await to_group(pilot, tree, month.path)
        await pilot.press("x", "e")
        await until(
            pilot,
            lambda: any(note.startswith(("Archived ", "Nothing", "Can't")) for note in notes(app)),
            "the archive of the month",
        )
        await until(pilot, lambda: "archive" not in app.jobs, "the archive to end")
        await settle(pilot)
        assert not any(note.startswith(("Nothing", "Can't")) for note in notes(app)), notes(app)
        for account, rows in waiting.items():
            after = {(uidvalidity, uid) for _, uidvalidity, uid, _ in vault_rows(served, account)}
            assert after - before[account] == rows, account
        assert tree.selected == set()
