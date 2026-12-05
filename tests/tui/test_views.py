"""All Inboxes, account colors, each account's last folder and saved views in the TUI (#12),
driven with Pilot on copies of the demo mailbox.

All Inboxes lists every account's INBOX as one, each row marked in its account's color; the
app comes back to the folder it was left in, and each account's row to its last folder, kept in
``cache.db``'s ``ui_state`` (D19); saved views, kept in ``vault.db``, run through the search
engine, run again after a sync, and survive a restart. Left in All Inboxes or a view, the app
opens there again (#132), with All Inboxes under a view opened over them (#225), and in the
last folder when the view is gone. With nothing under a view or a search, Esc shows the list
as it is with no folder (#225).
"""

import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from typing import Any

import pytest
from rich.segment import Segment
from textual.pilot import Pilot
from textual.widgets import Button, Input

from mail_archive.core import listing, ui_state, views
from mail_archive.core.db import CACHE, CACHE_FILE, connect, transaction
from mail_archive.core.listing import SERVER, VAULT, Folder, Unified
from mail_archive.core.state import attach_vault
from mail_archive.core.vault import open_vault
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import app as app_module
from mail_archive.tui.app import SEARCH_LIMIT, MailArchiveApp
from mail_archive.tui.screens.view import ViewScreen
from mail_archive.tui.widgets.list_header import ListHeader
from mail_archive.tui.widgets.message_list import PAGE_ROWS, ROW_HEIGHT, MessageList
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.sidebar import AllInboxes, Sidebar
from tests.messages import note
from tests.tui.helpers import NOW, SIZE, app_on, screen_text, settle
from tests.tui.test_actions import notes, until
from tests.tui.test_retired import Retired, retired  # noqa: F401 - the fixture
from tests.tui.test_ui_state import cache_of, kept


@contextmanager
def reading(demo: DemoMailbox) -> Iterator[sqlite3.Connection]:
    """Read a demo's header cache, with its vault.db attached, as another process would."""
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            yield cache


def shown_rows(messages: MessageList, count: int) -> list[listing.Row | None]:
    """The list's first rows, as it holds them."""
    return [messages.row_at(index) for index in range(count)]


def marks(messages: MessageList, count: int) -> list[str | None]:
    """The color of each of the list's first rows' account marks, under its state glyph: its
    subject line's second cell; None where it has none."""
    found = []
    for index in range(count):
        cells: list[Segment] = list(messages.render_line(index * ROW_HEIGHT + 1))
        mark = cells[1] if len(cells) > 1 and cells[1].text in ("●", "o") else None
        color = mark.style.color if mark is not None and mark.style is not None else None
        found.append(color.triplet.hex if color is not None and color.triplet else None)
    return found


async def test_all_inboxes_merges_every_inbox_and_marks_each_row_in_its_accounts_color(
    demo_mailbox: DemoMailbox,
) -> None:
    """g a opens All Inboxes: every account's INBOX in date order, each row as its own folder
    lists it, marked in its account's color, under the All Inboxes title; the sidebar has it
    above the accounts, with their unread mail added up."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("g", "a")
        await settle(pilot)
        inboxes = app.folder
        assert isinstance(inboxes, AllInboxes)
        assert [folder.account for folder in inboxes.inboxes] == ["personal", "work"]
        messages = app.query_one(MessageList)
        with reading(demo_mailbox) as cache:
            wanted = listing.page(
                cache, inboxes.source, app.scope, limit=PAGE_ROWS, conversations=True
            )
        assert shown_rows(messages, len(wanted)) == wanted
        assert {row.account for row in wanted} == {"personal", "work"}
        colors = {account.id: account.color for account in app.config.accounts}
        assert marks(messages, 12) == [colors[row.account or ""] for row in wanted[:12]]
        assert app.query_one("#list-pane").border_title == "All Inboxes"
        sidebar = app.query_one(Sidebar)
        node = sidebar.cursor_node
        assert node is not None and isinstance(node.data, AllInboxes)
        unread = sum(folder.unread for folder in inboxes.inboxes)
        assert unread and f"All Inboxes  {unread:,}" in "\n".join(screen_text(app))
        # A folder of one account has no marks.
        await pilot.press("g", "i")
        await settle(pilot)
        assert isinstance(app.folder, Folder)
        assert marks(messages, 3) == [None] * 3


async def test_a_retired_accounts_inbox_is_in_all_inboxes_from_the_vault_alone(
    retired: Retired,  # noqa: F811 - the fixture
) -> None:
    """A retired account's INBOX is in All Inboxes as its own folder lists it, its
    conversations once each from its vault copies alone (#116), marked muted; nothing logs in
    to its server, even as its mail opens (D7)."""
    app = retired.app()
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("g", "a", "l")
        await settle(pilot)
        inboxes = app.folder
        assert isinstance(inboxes, AllInboxes)
        sources = inboxes.source.sources
        assert [(source.account, source.retired) for source in sources] == [
            ("personal", False),
            ("work", True),
        ]
        messages = app.query_one(MessageList)
        with reading(retired.demo) as cache:
            every = listing.page(cache, inboxes.source, app.scope, limit=10_000, conversations=True)
            assert every == listing.page(
                cache, Unified(sources), app.scope, limit=10_000, conversations=True
            )
        work = [index for index, row in enumerate(every) if row.account == "work"]
        assert work and all(every[index].kind == VAULT for index in work)
        assert any(every[index].members for index in work)
        assert all(edge.kind == VAULT for index in work for edge in every[index].members)
        messages.move_to(work[0])
        await settle(pilot)
        assert messages.current is not None and messages.current.account == "work"
        assert marks(messages, work[0] + 1)[work[0]] is not None  # The muted mark.
        await pilot.press("h", "h")  # From the reader, the list, then the sidebar.
        await settle(pilot)
        assert isinstance(app.focused, Sidebar)  # e on All Inboxes: never the retired INBOX.
        asked = app._archive_requests()
        assert isinstance(asked, list) and [each.account.id for each in asked] == ["personal"]
    assert "work" not in retired.opened


async def test_e_in_all_inboxes_archives_each_inbox_and_each_message_in_its_account(
    demo_mailbox: DemoMailbox,
) -> None:
    """e with the sidebar's cursor on All Inboxes asks to archive each account's INBOX; in its
    list, a message is archived in its own account."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("g", "a", "h")
        await settle(pilot)
        node = app.query_one(Sidebar).cursor_node
        assert node is not None and isinstance(node.data, AllInboxes)
        asked = app._archive_requests()
        assert isinstance(asked, list)
        assert [(each.account.id, each.folder, each.view is not None) for each in asked] == [
            ("personal", None, True),  # Gmail's INBOX is a view of All Mail (D2).
            ("work", "INBOX", False),
        ]
        await pilot.press("l")
        messages = app.query_one(MessageList)
        for account in ("work", "personal"):
            on_server = [
                (index, row)
                for index in range(messages.rows)
                if (row := messages.row_at(index)) is not None
                and row.account == account
                and any(kind == SERVER for kind, _ in row.keys)
            ]
            assert on_server, f"no row of {account} on the server among those read"
            index, row = on_server[0]
            messages.move_to(index)
            await settle(pilot)
            asked = app._archive_requests()
            ids = tuple(sorted(row_id for kind, row_id in row.keys if kind == SERVER))
            assert isinstance(asked, list)
            assert [(each.account.id, each.ids) for each in asked] == [(account, ids)]


async def test_each_account_comes_back_to_the_folder_left_in_it(demo_mailbox: DemoMailbox) -> None:
    """The app opens in the folder it was left in; an account's own row in the sidebar opens
    the folder last used in it, the cursor staying on the row. Both are kept in ui_state."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        sidebar = app.query_one(Sidebar)
        await pilot.press("h")
        sidebar.move_cursor(sidebar._folder_nodes["work", "Sent"])
        await settle(pilot)
        sidebar.move_cursor(sidebar._folder_nodes["personal", "Family"])
        await settle(pilot)
        assert isinstance(app.folder, Folder) and app.folder.name == "Family"
    state = dict(kept(demo_mailbox))
    assert state["last_folder:work"] == "Sent"
    assert state["last_folder:personal"] == "Family"
    assert state["last_account"] == "personal"

    again = app_on(demo_mailbox)
    async with again.run_test(size=SIZE) as pilot:
        await settle(pilot)
        folder = again.folder
        assert isinstance(folder, Folder) and (folder.account, folder.name) == (
            "personal",
            "Family",
        )
        sidebar = again.query_one(Sidebar)
        await pilot.press("h")
        row = sidebar._account_nodes["work"]
        sidebar.move_cursor(row)
        await settle(pilot)
        folder = again.folder
        assert isinstance(folder, Folder) and (folder.account, folder.name) == ("work", "Sent")
        assert sidebar.cursor_node is row
        again.refresh_mail()  # As after a sync: the folder is read again, the cursor stays.
        await settle(pilot)
        assert sidebar.cursor_node is row
        await pilot.press("j")  # On to the account's first folder, which opens.
        await settle(pilot)
        assert isinstance(again.folder, Folder) and again.folder.name == "INBOX"
    assert dict(kept(demo_mailbox))["last_folder:work"] == "INBOX"


def view_named(app: MailArchiveApp, name: str) -> int:
    """The id of the view the app lists by a name."""
    found = [view.id for view in app._views if view.name == name]
    assert found, f"no view {name!r} among {[view.name for view in app._views]}"
    return found[0]


async def test_saved_views_run_through_search_and_again_after_a_sync(
    demo_mailbox: DemoMailbox,
) -> None:
    """The defaults are under Views; the cursor on one shows what its query finds, as a search
    does, under its name; and a sync that brings mail it finds shows it."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert [view.name for view in app._views] == ["Needs reply", "Starred", "Attachments"]
        text = "\n".join(screen_text(app))
        assert "Views" in text and "Needs reply" in text and "Attachments" in text
        sidebar = app.query_one(Sidebar)
        await pilot.press("h")
        sidebar.move_cursor(sidebar._view_nodes[view_named(app, "Starred")])
        await settle(pilot)
        view = app._view_shown()
        assert view is not None and view.query == "is:starred"
        assert app.query_one("#list-pane").border_title == "Starred"
        messages = app.query_one(MessageList)
        with reading(demo_mailbox) as cache:
            found = listing.found(
                cache,
                "is:starred",
                limit=SEARCH_LIMIT,
                me=app.config.addresses,
                now=NOW,
                conversations=True,  # As the TUI's search gathers them (#289).
            )
        assert found.rows and shown_rows(messages, len(found.rows)) == found.rows
        before = messages.rows

        demo_mailbox.servers["work"].add_message("INBOX", note(912), flags={"\\Flagged"})
        await pilot.press("ctrl+r")
        await until(pilot, lambda: "sync" not in app.jobs, "the sync")
        await until(pilot, lambda: messages.rows == before + 1, "the view to run again")
        await settle(pilot)
        first = messages.row_at(0)
        assert first is not None and first.subject == "Note 912" and first.starred
        assert app._view_shown() == view


async def test_views_are_saved_edited_and_deleted_and_survive_a_restart(
    demo_mailbox: DemoMailbox,
) -> None:
    """N saves the search shown as a view, which opens; it is listed again after a restart; E
    renames it, and deletes it once asked twice, which takes the list back to the folder."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await pilot.press("slash", *"from:me", "enter")
        await settle(pilot)
        await pilot.press("N")
        await settle(pilot)
        screen = app.screen
        assert isinstance(screen, ViewScreen)
        assert screen.query_one("#view-query", Input).value == "from:me"
        await pilot.press(*"mine", "enter", "enter")
        await until(pilot, lambda: not isinstance(app.screen, ViewScreen), "the form to close")
        await settle(pilot)
        view = app._view_shown()
        assert view is not None and (view.name, view.query) == ("mine", "from:me")
        assert "Saved the view mine." in notes(app)
        assert "mine" in "\n".join(screen_text(app))

    again = app_on(demo_mailbox)
    async with again.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        assert [view.name for view in again._views][-1] == "mine"
        sidebar = again.query_one(Sidebar)
        await pilot.press("h")
        sidebar.move_cursor(sidebar._view_nodes[view_named(again, "mine")])
        await settle(pilot)
        await pilot.press("E")
        await settle(pilot)
        screen = again.screen
        assert isinstance(screen, ViewScreen) and screen.view is not None
        screen.query_one("#view-name", Input).value = "ours"
        await pilot.press("enter", "enter")
        await until(pilot, lambda: not isinstance(again.screen, ViewScreen), "the form to close")
        await settle(pilot)
        assert [view.name for view in again._views][-1] == "ours"
        shown = again._view_shown()
        assert shown is not None and shown.name == "ours"

        await pilot.press("E")
        await settle(pilot)
        delete = again.screen.query_one("#view-delete", Button)
        await pilot.click("#view-delete")
        await settle(pilot)
        assert isinstance(again.screen, ViewScreen)  # Asked again first.
        # A button ignores a click while it still shows the last one, as a double click.
        await until(pilot, lambda: not delete.has_class("-active"), "the first press to end")
        await pilot.click("#view-delete")
        await until(pilot, lambda: not isinstance(again.screen, ViewScreen), "the form to close")
        await settle(pilot)
        assert "ours" not in [view.name for view in again._views]
        assert again._view_shown() is None and isinstance(again.folder, Folder)
    with closing(open_vault(demo_mailbox.vault_root).open_db()) as vault_db:
        names = [row[0] for row in vault_db.execute("SELECT name FROM views ORDER BY id")]
    assert names == ["Needs reply", "Starred", "Attachments"]


async def test_a_view_that_cant_be_saved_says_why_and_saves_nothing(
    demo_mailbox: DemoMailbox,
) -> None:
    """A query that doesn't read, or a name another view has, is said in the form, which stays
    open; Esc closes it, saving nothing."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("N")
        await settle(pilot)
        screen = app.screen
        assert isinstance(screen, ViewScreen)
        await pilot.press(*"odd", "enter", *"is:nonsense", "enter")
        await settle(pilot)
        said = "\n".join(screen_text(app))
        assert "Can't read the query: is: can't be" in said
        screen.query_one("#view-name", Input).value = "starred"
        screen.query_one("#view-query", Input).value = "is:unread"
        await pilot.press("enter")
        await until(
            pilot,
            lambda: 'There is a view called "starred" already' in "\n".join(screen_text(app)),
            "the clash to be said",
        )
        await pilot.press("escape")
        await settle(pilot)
        assert not isinstance(app.screen, ViewScreen)
        assert [view.name for view in app._views] == ["Needs reply", "Starred", "Attachments"]


async def test_a_view_from_elsewhere_is_edited_safely_and_kept_as_stored(
    demo_mailbox: DemoMailbox,
) -> None:
    """A vault.db from elsewhere can hold controls in a view's name and query (D20): the form
    shows both without them, and a field saved as shown keeps what vault.db holds."""
    controls = (chr(0x1B), chr(0x202E), chr(0x2066))
    escape, override, isolate = controls
    name = f"Odd{escape}[31m{override} one"
    query = f'subject:"{isolate}gift{override}" from:me'
    with closing(open_vault(demo_mailbox.vault_root).open_db()) as vault_db:
        with transaction(vault_db):
            vault_db.execute("INSERT INTO views (name, query) VALUES (?, ?)", (name, query))
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        sidebar = app.query_one(Sidebar)
        await pilot.press("h")
        sidebar.move_cursor(sidebar._view_nodes[view_named(app, name)])
        await settle(pilot)
        await pilot.press("E")
        await settle(pilot)
        screen = app.screen
        assert isinstance(screen, ViewScreen)
        fields = screen.query_one("#view-name", Input), screen.query_one("#view-query", Input)
        assert [field.value for field in fields] == ["Odd[31m one", 'subject:"gift" from:me']
        assert not [line for line in screen_text(app) if any(c in line for c in controls)]
        fields[0].value = "Odd one"
        await pilot.press("enter", "enter")
        await until(pilot, lambda: not isinstance(app.screen, ViewScreen), "the form to close")
    with closing(open_vault(demo_mailbox.vault_root).open_db()) as vault_db:
        saved = vault_db.execute("SELECT name, query FROM views ORDER BY id DESC").fetchone()
    assert saved == ("Odd one", query)


async def test_the_form_refuses_a_name_with_a_format_character_and_saves_nothing(
    demo_mailbox: DemoMailbox,
) -> None:
    """A name holding a format character, such as a left-to-right mark (U+200E), is refused
    when the form saves it, as a new view's and as a view's new name: the form says so, naming
    the character by its code point, and stays open; Esc closes it, saving nothing (#217)."""
    mark = chr(0x200E)
    said = "A view's name can't hold U+200E (LEFT-TO-RIGHT MARK), which may not show."
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("N")
        await settle(pilot)
        screen = app.screen
        assert isinstance(screen, ViewScreen)
        screen.query_one("#view-name", Input).value = f"Work{mark}"
        screen.query_one("#view-query", Input).value = "from:me"
        await pilot.press("enter", "enter")
        await until(pilot, lambda: said in "\n".join(screen_text(app)), "the refusal to be said")
        assert app.screen is screen
        await pilot.press("escape")
        await settle(pilot)

        sidebar = app.query_one(Sidebar)
        await pilot.press("h")
        sidebar.move_cursor(sidebar._view_nodes[view_named(app, "Starred")])
        await settle(pilot)
        await pilot.press("E")
        await settle(pilot)
        screen = app.screen
        assert isinstance(screen, ViewScreen) and screen.view is not None
        screen.query_one("#view-name", Input).value = f"Starred{mark}"
        await pilot.press("enter", "enter")
        await until(pilot, lambda: said in "\n".join(screen_text(app)), "the refusal to be said")
        assert app.screen is screen
        await pilot.press("escape")
        await settle(pilot)
        assert not isinstance(app.screen, ViewScreen)
        assert [view.name for view in app._views] == ["Needs reply", "Starred", "Attachments"]
    with closing(open_vault(demo_mailbox.vault_root).open_db()) as vault_db:
        names = [row[0] for row in vault_db.execute("SELECT name FROM views ORDER BY id")]
    assert names == ["Needs reply", "Starred", "Attachments"]


async def test_the_form_changes_the_query_of_a_view_whose_name_holds_a_format_character(
    demo_mailbox: DemoMailbox,
) -> None:
    """A view saved with a format character in its name (U+200E), as by an earlier release or
    in a vault.db made elsewhere, has its query changed in the form under that name, which is
    kept as stored (#217)."""
    name = f"Work{chr(0x200E)}"
    with closing(open_vault(demo_mailbox.vault_root).open_db()) as vault_db:
        with transaction(vault_db):
            vault_db.execute("INSERT INTO views (name, query) VALUES (?, ?)", (name, "from:me"))
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        sidebar = app.query_one(Sidebar)
        await pilot.press("h")
        sidebar.move_cursor(sidebar._view_nodes[view_named(app, name)])
        await settle(pilot)
        await pilot.press("E")
        await settle(pilot)
        screen = app.screen
        assert isinstance(screen, ViewScreen)
        fields = screen.query_one("#view-name", Input), screen.query_one("#view-query", Input)
        assert fields[0].value == name
        fields[1].value = "from:me after:1y"
        await pilot.press("enter", "enter")
        await until(pilot, lambda: not isinstance(app.screen, ViewScreen), "the form to close")
    with closing(open_vault(demo_mailbox.vault_root).open_db()) as vault_db:
        saved = vault_db.execute("SELECT name, query FROM views ORDER BY id DESC").fetchone()
    assert saved == (name, "from:me after:1y")


# --- Where the TUI was left: All Inboxes and views (#132) -------------------------------------


def folder_open(app: MailArchiveApp) -> tuple[str, str] | None:
    """The account and name of the folder the app has open, or gives back after a view."""
    folder = app.folder
    return (folder.account, folder.name) if isinstance(folder, Folder) else None


def finds(demo: DemoMailbox, app: MailArchiveApp, query: str) -> list[listing.Row]:
    """What a query finds, as the search engine reads it for the list: gathered into
    conversations (#289)."""
    with reading(demo) as cache:
        found = listing.found(
            cache,
            query,
            limit=SEARCH_LIMIT,
            me=app.config.addresses,
            now=NOW,
            conversations=True,
        )
    return found.rows


def view_id(demo: DemoMailbox, name: str) -> int:
    """The id of a view in a demo's vault.db, by its name."""
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        (found,) = vault_db.execute("SELECT id FROM views WHERE name = ?", (name,)).fetchone()
    return found


async def test_left_in_all_inboxes_the_tui_opens_in_it_at_the_next_launch(
    demo_mailbox: DemoMailbox,
) -> None:
    """g a keeps All Inboxes as where the TUI was left, beside the last folder: the next launch
    over the same cache.db opens in it, with the sidebar's cursor on it, and an account's own
    row still opens that account's last folder, which is then where the TUI is left."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        sidebar = app.query_one(Sidebar)
        await pilot.press("h")
        sidebar.move_cursor(sidebar._folder_nodes["work", "Sent"])
        await settle(pilot)
        await pilot.press("g", "a")
        await settle(pilot)
        assert isinstance(app.folder, AllInboxes)
    state = dict(kept(demo_mailbox))
    assert state["left_in"] == "all_inboxes"
    assert (state["last_account"], state["last_folder:work"]) == ("work", "Sent")

    again = app_on(demo_mailbox)
    async with again.run_test(size=SIZE) as pilot:
        await settle(pilot)
        inboxes = again.folder
        assert isinstance(inboxes, AllInboxes)
        assert [folder.account for folder in inboxes.inboxes] == ["personal", "work"]
        assert again.query_one("#list-pane").border_title == "All Inboxes"
        messages = again.query_one(MessageList)
        with reading(demo_mailbox) as cache:
            wanted = listing.page(
                cache, inboxes.source, again.scope, limit=PAGE_ROWS, conversations=True
            )
        assert wanted and shown_rows(messages, len(wanted)) == wanted
        sidebar = again.query_one(Sidebar)
        assert sidebar.cursor_node is sidebar._inboxes_node
        await pilot.press("h")
        row = sidebar._account_nodes["work"]
        sidebar.move_cursor(row)
        await settle(pilot)
        assert folder_open(again) == ("work", "Sent") and sidebar.cursor_node is row
    assert "left_in" not in dict(kept(demo_mailbox))


async def test_left_in_a_view_the_tui_opens_in_it_and_after_a_folder_in_that_folder(
    demo_mailbox: DemoMailbox,
) -> None:
    """A view the sidebar's cursor runs is kept as where the TUI was left, by its id alone: the
    next launch runs it, showing what it finds under its name, with the sidebar's cursor on it
    and the last folder to go back to. A folder opened after it is where the next launch opens.
    """
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        starred = view_named(app, "Starred")
        sidebar = app.query_one(Sidebar)
        await pilot.press("h")
        sidebar.move_cursor(sidebar._folder_nodes["work", "Sent"])
        await settle(pilot)
        sidebar.move_cursor(sidebar._view_nodes[starred])
        await settle(pilot)
        assert app._view_shown() is not None
    assert dict(kept(demo_mailbox))["left_in"] == f"view:{starred}"

    again = app_on(demo_mailbox)
    async with again.run_test(size=SIZE) as pilot:
        await settle(pilot)
        view = again._view_shown()
        assert view is not None and (view.id, view.name) == (starred, "Starred")
        assert again.query_one("#list-pane").border_title == "Starred"
        found = finds(demo_mailbox, again, "is:starred")
        assert found and shown_rows(again.query_one(MessageList), len(found)) == found
        sidebar = again.query_one(Sidebar)
        assert sidebar.cursor_node is sidebar._view_nodes[starred]
        assert folder_open(again) == ("work", "Sent")  # What Esc gives back.
        assert "back to Sent · Work" in "\n".join(screen_text(again))
        await pilot.press("h")
        sidebar.move_cursor(sidebar._folder_nodes["personal", "Family"])
        await settle(pilot)
        assert again._view_shown() is None and folder_open(again) == ("personal", "Family")
    state = dict(kept(demo_mailbox))
    assert "left_in" not in state
    assert (state["last_account"], state["last_folder:personal"]) == ("personal", "Family")

    third = app_on(demo_mailbox)
    async with third.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert third._view_shown() is None and folder_open(third) == ("personal", "Family")


async def test_esc_or_explorer_from_a_view_leaves_the_tui_where_it_goes_back_to(
    demo_mailbox: DemoMailbox,
) -> None:
    """Esc from a view gives back the folder or All Inboxes under it, which is then where the
    TUI is left. Started in a view opened over a folder, kept as #132's release kept it, Esc
    gives back that folder, the last. v browses the view itself in Explorer (#163), which is
    still where the TUI is left, and Esc there gives back the folder too."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        starred = view_named(app, "Starred")
        sidebar = app.query_one(Sidebar)
        await pilot.press("h")
        sidebar.move_cursor(sidebar._folder_nodes["work", "Sent"])
        await settle(pilot)
        sidebar.move_cursor(sidebar._view_nodes[starred])
        await settle(pilot)
        await pilot.press("escape")
        await settle(pilot)
        assert app._view_shown() is None and folder_open(app) == ("work", "Sent")
        assert "left_in" not in dict(kept(demo_mailbox))
        await pilot.press("g", "a", "h")
        await settle(pilot)
        sidebar.move_cursor(sidebar._view_nodes[starred])
        await settle(pilot)
        assert dict(kept(demo_mailbox))["left_in"] == f"view:{starred} over all_inboxes"
        await pilot.press("escape")
        await settle(pilot)
        assert app._view_shown() is None and isinstance(app.folder, AllInboxes)
        assert dict(kept(demo_mailbox))["left_in"] == "all_inboxes"
        await pilot.press("h")
        sidebar.move_cursor(sidebar._folder_nodes["work", "Sent"])
        await settle(pilot)
        sidebar.move_cursor(sidebar._view_nodes[starred])  # Left in the view, over the folder.
        await settle(pilot)
    assert dict(kept(demo_mailbox))["left_in"] == f"view:{starred}"

    again = app_on(demo_mailbox)
    async with again.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert again._view_shown() is not None
        await pilot.press("escape")
        await settle(pilot)
        assert again._view_shown() is None and folder_open(again) == ("work", "Sent")
        assert "left_in" not in dict(kept(demo_mailbox))
        sidebar = again.query_one(Sidebar)
        await pilot.press("h")
        sidebar.move_cursor(sidebar._view_nodes[starred])
        await settle(pilot)
        assert dict(kept(demo_mailbox))["left_in"] == f"view:{starred}"
        await pilot.press("v")
        await settle(pilot)
        view = again._view_shown()
        assert view is not None and view.id == starred and again._exploring()
        assert dict(kept(demo_mailbox))["left_in"] == f"view:{starred}"
        await pilot.press("escape")
        await settle(pilot)
        assert again._view_shown() is None and folder_open(again) == ("work", "Sent")
    assert "left_in" not in dict(kept(demo_mailbox))

    third = app_on(demo_mailbox)
    async with third.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert folder_open(third) == ("work", "Sent") and not third._exploring()


async def test_a_view_changed_since_opens_as_it_is_now_and_one_deleted_the_last_folder(
    demo_mailbox: DemoMailbox,
) -> None:
    """Only the view's id is kept, so a view renamed and changed since the TUI was left in it,
    as on another machine with a copy of the vault, opens as it is now: its new query, under
    its new name, drawn without the controls a vault.db from elsewhere can hold (D20). Deleted
    since, it opens the last folder, and no notification says a word."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        starred = view_named(app, "Starred")
        sidebar = app.query_one(Sidebar)
        await pilot.press("h")
        sidebar.move_cursor(sidebar._folder_nodes["personal", "Family"])
        await settle(pilot)
        sidebar.move_cursor(sidebar._view_nodes[starred])
        await settle(pilot)
    assert dict(kept(demo_mailbox))["left_in"] == f"view:{starred}"
    controls = (chr(0x1B), chr(0x202E))
    name = f"With{controls[0]}{controls[1]} files"
    with closing(open_vault(demo_mailbox.vault_root).open_db()) as vault_db:
        with transaction(vault_db):
            vault_db.execute(
                "UPDATE views SET name = ?, query = 'has:attachment' WHERE id = ?",
                (name, starred),
            )

    again = app_on(demo_mailbox)
    async with again.run_test(size=SIZE) as pilot:
        await settle(pilot)
        view = again._view_shown()
        assert view is not None and (view.id, view.query) == (starred, "has:attachment")
        assert again.query_one("#list-pane").border_title == "With files"
        found = finds(demo_mailbox, again, "has:attachment")
        assert found and shown_rows(again.query_one(MessageList), len(found)) == found
        assert not [line for line in screen_text(again) if any(c in line for c in controls)]
    with closing(open_vault(demo_mailbox.vault_root).open_db()) as vault_db:
        assert views.delete_view(vault_db, starred)

    third = app_on(demo_mailbox)
    async with third.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        assert [view.name for view in third._views] == ["Needs reply", "Attachments"]
        assert third._view_shown() is None and folder_open(third) == ("personal", "Family")
        sidebar = third.query_one(Sidebar)
        assert sidebar.cursor_node is sidebar._folder_nodes["personal", "Family"]
        assert notes(third) == []


def _kept_unknown(demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a place this app doesn't know, as a later release might."""
    with closing(cache_of(demo)) as cache:
        ui_state.put(cache, "left_in", "view:Starred")


def _unreadable(demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make reading the place fail, as a ui_state that can't be read does, though the last
    folders read."""

    def fail(cache: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    with closing(cache_of(demo)) as cache:
        ui_state.keep_left_in(cache, ui_state.ALL_INBOXES)
    monkeypatch.setattr(ui_state, "left_in", fail)


@pytest.mark.parametrize("change", [_kept_unknown, _unreadable], ids=["unknown", "unreadable"])
async def test_a_place_the_tui_doesnt_know_or_cant_read_opens_the_last_folder(
    demo_mailbox: DemoMailbox,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[DemoMailbox, pytest.MonkeyPatch], None],
) -> None:
    """A ui_state value for where the TUI was left that this app doesn't know reads as no
    entry, and one that can't be read as none either: the TUI opens in the last folder, and
    says nothing (D19)."""
    with closing(cache_of(demo_mailbox)) as cache:
        ui_state.keep_folder(cache, "personal", "Family")
    change(demo_mailbox, monkeypatch)
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        assert app._view_shown() is None and folder_open(app) == ("personal", "Family")
        assert notes(app) == []


async def test_left_in_a_view_whose_query_this_release_cant_read_the_last_folder_opens(
    demo_mailbox: DemoMailbox,
) -> None:
    """A view a later release changed to a query this one can't read says so at the start, as
    the sidebar's cursor on it would, and the TUI opens in the last folder instead."""
    starred = view_id(demo_mailbox, "Starred")
    with closing(open_vault(demo_mailbox.vault_root).open_db()) as vault_db:
        with transaction(vault_db):
            vault_db.execute("UPDATE views SET query = 'is:nonsense' WHERE id = ?", (starred,))
    with closing(cache_of(demo_mailbox)) as cache:
        ui_state.keep_folder(cache, "personal", "Family")
        ui_state.keep_left_in(cache, starred)
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        assert app._view_shown() is None and folder_open(app) == ("personal", "Family")
        said = notes(app)
        assert len(said) == 1 and said[0].startswith("Can't read the view Starred: ")
        sidebar = app.query_one(Sidebar)
        assert sidebar.cursor_node is sidebar._folder_nodes["personal", "Family"]


async def test_left_in_a_view_the_screen_is_painted_while_its_search_runs(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Started in a view, the TUI paints the sidebar, and the list saying it searches under the
    view's name, while the view's search is still running on the data thread (D6): the search
    doesn't hold up the first paint (D15). What it finds shows once read."""
    starred = view_id(demo_mailbox, "Starred")
    with closing(cache_of(demo_mailbox)) as cache:
        ui_state.keep_left_in(cache, starred)
    searching, go_on = threading.Event(), threading.Event()
    threads: list[threading.Thread] = []
    real = app_module._found

    def held(*args: Any) -> Any:
        threads.append(threading.current_thread())
        searching.set()
        go_on.wait(60)
        return real(*args)

    def painted() -> bool:
        return "Searching…" in "\n".join(screen_text(app))

    monkeypatch.setattr(app_module, "_found", held)
    app = app_on(demo_mailbox)
    try:
        async with app.run_test(size=SIZE) as pilot:
            await until(pilot, searching.is_set, "the view's search to start")
            await until(pilot, painted, "the screen to be painted")
            text = "\n".join(screen_text(app))
            assert "All Inboxes" in text and "Personal" in text and "Work" in text
            assert app.query_one("#list-pane").border_title == "Starred"
            assert app.query_one(MessageList).rows == 0
            go_on.set()
            await settle(pilot)
            found = finds(demo_mailbox, app, "is:starred")
            assert found and shown_rows(app.query_one(MessageList), len(found)) == found
    finally:
        go_on.set()
    assert threads and all(thread is not threading.main_thread() for thread in threads)


# --- What is under a view, and Esc with nothing under it (#225) ------------------------------


async def test_a_view_opened_over_all_inboxes_gives_them_back_on_esc_after_a_restart(
    demo_mailbox: DemoMailbox,
) -> None:
    """A view opened over All Inboxes is kept with them: the next launch over the same cache.db
    runs it with All Inboxes under it, not the last folder, and says so, writing nothing; Esc
    gives them back, as before the restart, and they are then where the TUI is left."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        starred = view_named(app, "Starred")
        sidebar = app.query_one(Sidebar)
        await pilot.press("h")
        sidebar.move_cursor(sidebar._folder_nodes["work", "Sent"])  # The last folder.
        await settle(pilot)
        await pilot.press("g", "a", "h")
        await settle(pilot)
        sidebar.move_cursor(sidebar._view_nodes[starred])
        await settle(pilot)
        assert app._view_shown() is not None and isinstance(app.folder, AllInboxes)
    assert dict(kept(demo_mailbox))["left_in"] == f"view:{starred} over all_inboxes"

    again = app_on(demo_mailbox)
    async with again.run_test(size=SIZE) as pilot:
        await settle(pilot)
        view = again._view_shown()
        assert view is not None and view.id == starred
        found = finds(demo_mailbox, again, "is:starred")
        assert found and shown_rows(again.query_one(MessageList), len(found)) == found
        assert isinstance(again.folder, AllInboxes)  # What Esc gives back.
        assert "back to All Inboxes" in "\n".join(screen_text(again))
        assert dict(kept(demo_mailbox))["left_in"] == f"view:{starred} over all_inboxes"
        await pilot.press("escape")
        await settle(pilot)
        inboxes = again.folder
        assert again._view_shown() is None and isinstance(inboxes, AllInboxes)
        assert again.query_one("#list-pane").border_title == "All Inboxes"
        with reading(demo_mailbox) as cache:
            wanted = listing.page(
                cache, inboxes.source, again.scope, limit=PAGE_ROWS, conversations=True
            )
        assert wanted and shown_rows(again.query_one(MessageList), len(wanted)) == wanted
        sidebar = again.query_one(Sidebar)
        assert sidebar.cursor_node is sidebar._inboxes_node
    assert dict(kept(demo_mailbox))["left_in"] == "all_inboxes"


def list_pane(app: MailArchiveApp) -> tuple[object, ...]:
    """What the list's pane shows: how many rows, what the list says in their place, the title
    above it, and the header's counts and note."""
    messages = app.query_one(MessageList)
    header = app.query_one(ListHeader)
    title = app.query_one("#list-pane").border_title
    return messages.rows, messages.note, title, header.header, header.note


async def leaves_nothing_of_it(
    pilot: Pilot[None], app: MailArchiveApp, with_no_folder: tuple[object, ...]
) -> None:
    """Check that a view or a search shows rows, with no folder under it; then that Esc leaves
    none of them on screen, in the list or the reader, nor its query or what it found in the
    header, and the list's pane as the start shows it with no folder."""
    assert app._search is not None and app.folder is None
    rows = shown_rows(app.query_one(MessageList), 5)
    subjects = [row.subject[:12] for row in rows if row is not None and row.subject]
    text = "\n".join(screen_text(app))
    assert subjects and all(subject in text for subject in subjects)
    assert "is:starred" in text and "found" in text
    await pilot.press("escape")
    await settle(pilot)
    assert app._search is None and list_pane(app) == with_no_folder
    assert app.query_one(ReaderPane).row is None
    text = "\n".join(screen_text(app))
    assert "Not synced yet" in text and "is:starred" not in text and "found" not in text
    assert not [subject for subject in subjects if subject in text]


async def test_with_no_folder_esc_from_a_view_or_a_search_shows_the_list_as_with_no_folder(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no folder at all, Esc from a view, and from a search, leaves nothing of either on
    screen: the list shows as the start shows it with no folder, its note, title and header.
    Here no account's folders are listed, as before a sync lists any, while the search engine
    still finds the demo's mail, so that both show rows. The TUI starts in the view, kept as
    #132's release kept it, with nothing to put under it."""
    monkeypatch.setattr(listing, "account_folders", lambda cache, account: [])
    first = app_on(demo_mailbox)
    async with first.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert first.folder is None and first._view_shown() is None
        with_no_folder = list_pane(first)
        assert with_no_folder == (0, first._no_folder(), None, None, None)
    with closing(cache_of(demo_mailbox)) as cache:
        ui_state.keep_left_in(cache, view_id(demo_mailbox, "Starred"))

    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert app._view_shown() is not None
        await leaves_nothing_of_it(pilot, app, with_no_folder)
        assert "left_in" not in dict(kept(demo_mailbox))
        await pilot.press("slash", *"is:starred", "enter")
        await settle(pilot)
        assert app._view_shown() is None
        await leaves_nothing_of_it(pilot, app, with_no_folder)


async def test_esc_with_nothing_under_a_view_opens_the_first_folder_a_sync_has_listed_since(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A view opened with no folder under it stays as a sync lists the folders, still with
    nothing under it; Esc then opens the first INBOX, as the TUI does on its own once the first
    sync lists one, rather than say the mail isn't synced. Opened on its own, it isn't kept as
    the account's last folder, and the view is no longer where the TUI is left."""
    listed = listing.account_folders
    monkeypatch.setattr(listing, "account_folders", lambda cache, account: [])
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        starred = view_named(app, "Starred")
        sidebar = app.query_one(Sidebar)
        await pilot.press("h")
        sidebar.move_cursor(sidebar._view_nodes[starred])
        await settle(pilot)
        assert app._view_shown() is not None and app.folder is None
        monkeypatch.setattr(listing, "account_folders", listed)  # As a sync lists them.
        app.refresh_mail()
        await settle(pilot)
        assert app._view_shown() is not None and app.folder is None
        await pilot.press("escape")
        await settle(pilot)
        assert app._view_shown() is None and folder_open(app) == ("personal", "INBOX")
        assert sidebar.cursor_node is sidebar._folder_nodes["personal", "INBOX"]
    state = dict(kept(demo_mailbox))
    assert "left_in" not in state and "last_folder:personal" not in state
