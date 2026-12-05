"""Retired accounts in the TUI (#92): an account taken out of the config file while the vault
holds its mail is listed after the others, marked retired, with the folders the vault holds its
mail from, which opens from the vault alone (D7, docs/PLAN.md §6.1).

Each test works on a copy of the shared demo with ``work`` removed, as ``account remove`` does,
which retires its id and leaves the header cache as it was. The copy has no servers, and its
sessions are recorded, so a test can tell that nothing tried to log in to ``work``'s.
"""

import dataclasses
import hashlib
import itertools
import json
import re
from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import UTC
from functools import partial
from pathlib import Path

import pytest
from textual.pilot import Pilot
from textual.widgets.tree import TreeNode

from mail_archive.config import Account, remove_account
from mail_archive.core import listing
from mail_archive.core.db import CACHE, CACHE_FILE, VAULT, connect, transaction
from mail_archive.core.identity import normalize_address
from mail_archive.core.listing import SERVER as SERVER_ROW
from mail_archive.core.listing import VAULT as VAULT_ROW
from mail_archive.core.listing import Folder, Scope
from mail_archive.core.opening import Origin
from mail_archive.core.state import attach_vault
from mail_archive.core.sync import LOCK_DIR
from mail_archive.core.vault import (
    DB_FILE,
    RetiredAccount,
    open_vault,
    retire_account,
    retired_accounts,
)
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import archiving
from mail_archive.tui.app import SEARCH_LIMIT, MailArchiveApp
from mail_archive.tui.configuring import NewAccount, add
from mail_archive.tui.screens.view import ViewScreen
from mail_archive.tui.widgets.message_list import PAGE_ROWS, RETIRED_SERVER, MessageList
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.sidebar import NodeData, Sidebar
from mail_archive.tui.widgets.thread import ThreadView
from mail_archive.tui.work import Job
from tests.conftest import copy_demo
from tests.core.test_removal import twin_of
from tests.tui.helpers import NOW, SIZE, app_on, config_of, screen_text, settle
from tests.tui.test_actions import until

#: C0 and C1 controls but newline and tab, DEL, and the bidirectional controls U+202A to U+202E
#: and U+2066 to U+2069 (D20), written as code points, never literally.
_RANGES = ((0x00, 0x08), (0x0B, 0x1F), (0x7F, 0x9F), (0x202A, 0x202E), (0x2066, 0x2069))
CONTROLS = re.compile("[" + "".join(f"{chr(a)}-{chr(b)}" for a, b in _RANGES) + "]")


@dataclasses.dataclass
class Retired:
    """A demo copy with ``work`` retired, and the sessions opened on it.

    Attributes:
        demo: The copy.
        work: ``work``'s config entry, as it was removed.
        opened: The id of each account a session was opened for, in order.
    """

    demo: DemoMailbox
    work: Account
    opened: list[str]

    def app(self, *, live: bool = False) -> MailArchiveApp:
        """Make the app on the copy, with its sessions recorded."""
        real = self.demo.backends.open_session

        def open_session(account: Account, **options: object) -> object:
            self.opened.append(account.id)
            return real(account, **options)  # type: ignore[arg-type]

        backends = dataclasses.replace(self.demo.backends, open_session=open_session)
        return app_on(self.demo, backends=backends, live=live)


@pytest.fixture
def retired(demo_mailbox: DemoMailbox, tmp_path: Path) -> Retired:
    """A copy of the shared demo with ``work`` taken out of its config file, as ``account
    remove`` does: its mail stays in the vault, and its id is retired.

    Returns:
        The copy.
    """
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    backends = demo.backends
    work, retirement = remove_account(
        "work",
        backends.config_path,
        lock_dir=backends.data_dir / LOCK_DIR,
        default_vault=backends.default_vault,
        required=True,
    )
    assert retirement is not None and retirement.matches(work.host, work.username)
    return Retired(demo, work, [])


def vault_files(root: Path) -> dict[str, str]:
    """Every file in a vault, vault.db and the marker included, with its bytes' sha256."""
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def notes(app: MailArchiveApp) -> list[str]:
    """What the app's notifications said."""
    return [notification.message for notification in app._notifications]


def accounts_listed(app: MailArchiveApp) -> list[Account | RetiredAccount]:
    """The sidebar's accounts, top to bottom, after the views and All Inboxes (#12)."""
    data = [node.data for node in app.query_one(Sidebar).root.children]
    accounts = [one for one in data if isinstance(one, Account | RetiredAccount)]
    assert data[len(data) - len(accounts) :] == accounts
    assert [type(one).__name__ for one in data[: len(data) - len(accounts)]] == [
        "NoneType",  # The views' level.
        "AllInboxes",
    ]
    return accounts


def folder_node(app: MailArchiveApp, account: str, name: str) -> TreeNode[NodeData]:
    """A folder's node in the sidebar."""
    pending = list(app.query_one(Sidebar).root.children)
    while pending:
        node = pending.pop()
        data = node.data
        if isinstance(data, Folder) and (data.account, data.name) == (account, name):
            return node
        pending.extend(node.children)
    raise AssertionError(f"the sidebar has no folder {name!r} of {account!r}")


async def open_in_sidebar(pilot: Pilot[None], app: MailArchiveApp, account: str, name: str) -> None:
    """Go down the sidebar with j, from All Inboxes, until a folder opens with the cursor on it:
    as a person would. All Inboxes is below the saved views (#12), each of which runs a search,
    and the first search indexes the vault for search. The account's own row opens its last
    folder too, the cursor staying on the row."""
    await pilot.press("h")
    sidebar = app.query_one(Sidebar)
    assert sidebar._inboxes_node is not None
    sidebar.move_cursor(sidebar._inboxes_node)
    await settle(pilot)
    for _ in range(80):
        folder, node = app.folder, sidebar.cursor_node
        under = node.data if node is not None else None
        if all(
            isinstance(each, Folder) and (each.account, each.name) == (account, name)
            for each in (folder, under)
        ):
            return
        await pilot.press("j")
        await settle(pilot)
    raise AssertionError(f"j never opened {name!r} of {account!r}")


async def test_a_retired_account_is_listed_after_the_others_and_its_mail_opens(
    retired: Retired,
) -> None:
    """The sidebar lists ``work`` after ``personal``, marked retired, with its vault folders;
    its INBOX lists its conversations, from the vault copies from it, in All as in Vault, none
    in Server, and its first message opens from its vault file. Its header counts the copies,
    every one in the vault. Nothing logs in to its server, and the vault's files stay as they
    were, byte for byte."""
    before = vault_files(retired.demo.vault_root)
    with closing(connect(retired.demo.vault_root / DB_FILE, VAULT)) as vault:
        (copies,) = vault.execute(
            "SELECT count(*) FROM messages v JOIN folders vf ON vf.id = v.folder_id "
            "WHERE vf.account = 'work' AND vf.name = 'INBOX' AND v.missing_since IS NULL"
        ).fetchone()
    app = retired.app()
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        listed = accounts_listed(app)
        assert [type(one) for one in listed] == [Account, RetiredAccount]
        assert isinstance(listed[1], RetiredAccount) and listed[1].account == "work"
        text = "\n".join(screen_text(app))
        assert "○ work  retired" in text
        await open_in_sidebar(pilot, app, "work", "INBOX")
        folder = app.folder
        assert folder is not None and folder.source is not None and folder.source.retired
        messages = app.query_one(MessageList)
        count = messages.rows  # Its conversations, each once, of those copies (#116).
        assert 0 < count <= copies
        shown = [messages.row_at(n) for n in range(min(count, PAGE_ROWS))]
        assert all(row is not None and row.kind == VAULT_ROW for row in shown)
        lines = screen_text(app)
        assert any("INBOX · work (retired)" in line for line in lines)
        assert any(
            f"{copies:,} emails · in your vault {copies:,}/{copies:,}" in line for line in lines
        )
        assert any(" as of " in line for line in lines)
        await pilot.press("l")
        await settle(pilot)
        reader = app.query_one(ReaderPane)
        assert reader.row == messages.current
        assert reader.loaded is not None and reader.loaded.opened.origin is Origin.VAULT
        await pilot.press("z")  # Server: nothing of its server is listed.
        await settle(pilot)
        assert messages.rows == 0 and messages.note == RETIRED_SERVER
        assert any(RETIRED_SERVER in line for line in screen_text(app))
        await pilot.press("z")  # Vault: the same copies as All.
        await settle(pilot)
        assert messages.rows == count
        await pilot.press("z")
        await settle(pilot)
        assert messages.rows == count
    assert "work" not in retired.opened
    assert vault_files(retired.demo.vault_root) == before


async def test_nothing_archives_syncs_watches_or_logs_in_to_a_retired_account(
    retired: Retired,
) -> None:
    """With live updates on: ``e`` on a retired account, on its folder, or on its mail in the
    list archives nothing and says why; ``ctrl+r`` and the live updates sync and watch only the
    config file's accounts; nothing opens a session on ``work``'s server, and the vault's files
    stay as they were."""
    before = vault_files(retired.demo.vault_root)
    app = retired.app(live=True)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await open_in_sidebar(pilot, app, "work", "INBOX")
        await pilot.press("e")  # On the retired folder, in the sidebar.
        await pilot.press("k")  # Onto the retired account itself.
        await settle(pilot)
        await pilot.press("e")
        await pilot.press("l", "e")  # On its mail, in the list.
        await pilot.press("ctrl+r")
        await settle(pilot)
        said = notes(app)
        assert "Nothing to archive from INBOX · work: its account is retired." in said
        assert "Nothing to archive from work: it's retired." in said
        assert "Nothing to archive: your vault holds it already." in said
        assert "archive" not in app.jobs
        assert app.live is not None
        names = {thread.name for thread in app.live.threads()}  # Each watcher's own (#112).
        assert "live:personal" in names and "live:work" not in names
        assert "personal" in retired.opened  # Sync and live updates tried the configured one.
    assert "work" not in retired.opened
    assert vault_files(retired.demo.vault_root) == before


async def test_a_retired_copy_whose_file_cant_be_read_is_never_fetched(
    retired: Retired,
) -> None:
    """A retired account's copy whose vault file is gone says it can't be read: the reader
    never turns to its server for it."""
    app = retired.app()
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await open_in_sidebar(pilot, app, "work", "INBOX")
        reader = app.query_one(ReaderPane)
        row = reader.row
        assert row is not None and row.kind == VAULT_ROW
        with closing(connect(retired.demo.vault_root / DB_FILE, VAULT)) as vault:
            (path, name) = vault.execute(
                "SELECT vf.path, v.file_name FROM messages v "
                "JOIN folders vf ON vf.id = v.folder_id WHERE v.id = ?",
                (row.id,),
            ).fetchone()
        (retired.demo.vault_root / "Maildir" / "work" / path / "cur" / name).unlink()
        await pilot.press("j", "k")  # Away and back, to open it again.
        await settle(pilot)
        assert reader.row is not None and reader.row.id == row.id
        problem = reader.problem
        assert reader.loaded is None and problem is not None and not problem.offline
        assert problem.message.startswith("its vault file can't be read (")
        assert any("Can't open this message: its vault" in line for line in screen_text(app))
    assert "work" not in retired.opened


async def test_a_search_finds_a_retired_accounts_vault_copies_alone(retired: Retired) -> None:
    """Search lists a retired account's archived mail as its vault copies, which open from the
    vault; its mail only on its server, which nothing can open, doesn't show at all, so
    ``state:server`` finds none of it. Nothing logs in to its server (D7, #116)."""
    app = retired.app()
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)

        async def hits(query: str) -> tuple[MessageList, dict[tuple[int, int], tuple[str, str]]]:
            """Run a search, and give the list with where each hit is."""
            await pilot.press("slash", *query, "enter")
            await settle(pilot)
            search = app._search
            assert search is not None and search.found is not None
            return app.query_one(MessageList), search.found.places

        messages, places = await hits("state:server")
        rows = [messages.row_at(n) for n in range(messages.rows)]
        assert rows and all(row is not None for row in rows)
        assert not [row for row in rows if row and places[row.kind, row.id][0] == "work"]
        await pilot.press("escape")
        await settle(pilot)
        messages, places = await hits("state:vault")
        rows = [messages.row_at(n) for n in range(messages.rows)]
        work = [
            (n, row)
            for n, row in enumerate(rows)
            if row is not None and places[row.kind, row.id][0] == "work"
        ]
        assert work and all(row.kind == VAULT_ROW for _, row in work)
        messages.move_to(work[0][0])
        await settle(pilot)
        reader = app.query_one(ReaderPane)
        assert reader.problem is None
        assert reader.loaded is not None and reader.loaded.opened.origin is Origin.VAULT
    assert "work" not in retired.opened


def found_as_core_finds(demo: DemoMailbox, query: str, me: Iterable[str]) -> listing.Found:
    """What core's search finds, with ``work`` retired, as the TUI's search runs it, for some
    addresses as me."""
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            return listing.found(
                cache,
                query,
                retired=["work"],
                limit=SEARCH_LIMIT,
                tz=UTC,
                me=me,
                now=NOW,
                conversations=True,  # As the TUI's search gathers them (#289).
            )


def works(found: listing.Found) -> list[listing.Row]:
    """``work``'s rows among those a search found, each a vault copy (#116)."""
    rows = [row for row in found.rows if found.places[row.kind, row.id][0] == "work"]
    assert all(row.kind == VAULT_ROW for row in rows)
    return rows


async def test_a_retired_accounts_own_address_is_me_in_a_search_and_a_view(
    retired: Retired,
) -> None:
    """``work``'s address, which vault.db recorded as ``account remove`` retired it, is still me
    (#223): a search's ``to:me``, ``from:me`` and ``is:needs-reply`` find what core's search
    finds with it among my addresses, ``work``'s vault copies among them, of which it finds none
    without it; and so does a view saved from the last, in the list and in Explorer. Nothing
    logs in to its server."""
    work = normalize_address(retired.work.email)
    app = retired.app()
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        mine = app.config.addresses
        assert work is not None and work not in mine
        me = app._me()
        assert me == {*mine, work}
        for query in ("to:me", "from:me", "is:needs-reply"):
            await pilot.press("slash", *query, "enter")
            await settle(pilot)
            search = app._search
            assert search is not None and search.found is not None
            expected = found_as_core_finds(retired.demo, query, me)
            assert search.found.rows == expected.rows
            assert works(expected)
            assert not works(found_as_core_finds(retired.demo, query, mine))
            await pilot.press("escape")
            await settle(pilot)

        await pilot.press("slash", *"is:needs-reply", "enter")
        await settle(pilot)
        await pilot.press("N")  # Saved as a view, which opens and runs as views do (#12).
        await settle(pilot)
        assert isinstance(app.screen, ViewScreen)
        await pilot.press(*"waiting", "enter", "enter")
        await until(pilot, lambda: not isinstance(app.screen, ViewScreen), "the form to close")
        await settle(pilot)
        view = app._view_shown()
        assert view is not None and (view.name, view.query) == ("waiting", "is:needs-reply")
        search = app._search
        assert search is not None and search.view == view and search.found is not None
        expected = found_as_core_finds(retired.demo, view.query, me)
        assert search.found.rows == expected.rows and works(expected)
        explored = app._explored(view)
        assert isinstance(explored, listing.Matching) and explored.me == tuple(sorted(me))
    assert "work" not in retired.opened


async def test_a_retired_accounts_folder_lists_conversations_from_its_vault_copies(
    retired: Retired,
) -> None:
    """A retired account's INBOX lists each conversation once; the count a row shows is the
    number of messages the thread view stacks and the number the list shows when the row
    expands, and each of them is a vault copy. Nothing logs in to its server, and the vault's
    files keep their bytes (D7, #116)."""
    before = vault_files(retired.demo.vault_root)
    app = retired.app()
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await open_in_sidebar(pilot, app, "work", "INBOX")
        messages = app.query_one(MessageList)
        reader = app.query_one(ReaderPane)
        threads = 0
        for index in range(min(messages.rows, 12)):
            messages.move_to(index)
            await settle(pilot)
            row = messages.current
            assert row is not None and row.kind == VAULT_ROW
            if row.messages == 1:
                assert not reader.in_conversation
                continue
            threads += 1
            assert len(reader.members) == len(reader.query_one(ThreadView).rows) == row.messages
            assert all(kind == VAULT_ROW for kind, _ in row.keys)
            count = messages.rows
            assert messages.expand_conversation()
            await settle(pilot)
            assert messages.rows == count + row.messages
            below = [messages.row_at(n) for n in range(index + 1, index + 1 + row.messages)]
            assert all(each is not None and each.kind == VAULT_ROW for each in below)
            assert messages.collapse_conversation()
            await settle(pilot)
        assert threads  # Its INBOX holds conversations of more than one copy.
    assert "work" not in retired.opened
    assert vault_files(retired.demo.vault_root) == before


def twinned(demo: DemoMailbox) -> tuple[str, int, int, int]:
    """Give one of the retired INBOX's copies a twin in another of its folders, as a vault from
    before #90 may hold a message archived from both: a copy, with an identity, of a
    conversation of several messages that the folder holds none of, so that the twin is that
    conversation's row there (#224).

    Returns:
        The folder's name, the copy, its twin, and the twin's place in the folder's list.
    """
    vault = open_vault(demo.vault_root)
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with attach_vault(cache, vault):
            ((_, folders),) = listing.retired_folders(cache)
            sources = {each.name: each.source for each in folders if each.source is not None}
            listed = {
                name: listing.page(cache, source, Scope.ALL, conversations=True, limit=1000)
                for name, source in sources.items()
            }
            for row, name in itertools.product(listed["INBOX"], sorted(listed)):
                # Another folder, not one nested in another, which the sidebar may show folded,
                # that holds none of a conversation of several messages.
                if name == "INBOX" or "." in name or row.messages < 2:
                    continue
                if row.thread in {each.thread for each in listed[name]}:
                    continue
                copies = [
                    each.id
                    for each in listing.conversation_rows(cache, row.members)
                    if each.place == "INBOX"
                    and cache.execute(
                        "SELECT identity IS NOT NULL FROM vault.messages WHERE id = ?", (each.id,)
                    ).fetchone()[0]
                ]
                if copies:
                    break
            else:
                raise AssertionError("no conversation of the retired INBOX to twin")
        twin, _ = twin_of(vault, copies[0], name)
        with attach_vault(cache, vault):
            rows = listing.page(cache, sources[name], Scope.ALL, conversations=True, limit=1000)
    index = next(n for n, row in enumerate(rows) if (row.kind, row.id) == (VAULT_ROW, twin))
    return name, copies[0], twin, index


async def test_a_retired_folder_shows_its_own_copy_of_a_message_archived_from_two_folders(
    retired: Retired,
) -> None:
    """Where the vault holds a message twice, archived from INBOX and from another folder, as a
    vault from before #90 may, that folder's conversation shows its own copy of it: the copy
    its row in the list is, which the thread view shows in that folder, and not INBOX's copy,
    whose row id is the lower (#224). Nothing logs in to its server."""
    name, copy, twin, index = twinned(retired.demo)
    app = retired.app()
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await open_in_sidebar(pilot, app, "work", name)
        messages = app.query_one(MessageList)
        messages.move_to(index)
        await settle(pilot)
        row = messages.current
        assert row is not None and (row.kind, row.id) == (VAULT_ROW, twin) and row.messages > 1
        assert (VAULT_ROW, twin) in row.keys and (VAULT_ROW, copy) not in row.keys
        reader = app.query_one(ReaderPane)
        assert reader.in_conversation and reader.row is row
        shown = reader.query_one(ThreadView).rows
        assert [(each.kind, each.id) for each in shown] == [
            (each.kind, each.id) for each in reader.members
        ]
        assert len(shown) == row.messages
        places = {(each.kind, each.id): each.place for each in shown}
        assert places.get((VAULT_ROW, twin)) == name and (VAULT_ROW, copy) not in places
    assert "work" not in retired.opened


async def test_a_retired_id_the_config_lists_again_is_listed_once(retired: Retired) -> None:
    """An account added again under a retired id, while the TUI runs, is listed once, as a
    configured account, and its server's rows are back in its folders, its conversations and
    search (#116); so is one the config file lists while vault.db still says retired, as
    after a resume that didn't finish (D7)."""
    app = retired.app()
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert [type(one) for one in accounts_listed(app)] == [Account, RetiredAccount]
        new = NewAccount(retired.work, "typed")  # The add-account form's job, as its button runs.
        app.start_job(
            Job("account", "Adding the account"),
            partial(add, backends=app.backends, new=new),
        )
        for _ in range(500):
            if "account" not in app.jobs:
                break
            await pilot.pause(0.02)
        await settle(pilot)
        listed = accounts_listed(app)
        assert [one.id for one in listed if isinstance(one, Account)] == ["personal", "work"]
        assert len(listed) == 2
        # Its folders, their conversations and a search read its server's rows, as any other's.
        await open_in_sidebar(pilot, app, "work", "INBOX")
        folder = app.folder
        assert folder is not None and folder.source is not None and not folder.source.retired
        messages = app.query_one(MessageList)
        rows = [messages.row_at(n) for n in range(messages.rows)]
        assert any(row is not None and row.kind == SERVER_ROW for row in rows)
        assert any(
            edge.kind == SERVER_ROW for row in rows if row is not None for edge in row.members
        )
        await pilot.press("slash", *"state:server", "enter")
        await settle(pilot)
        search = app._search
        assert search is not None and search.found is not None
        assert any(row.account == "work" for row in search.found.rows)
    assert "work" not in retired_accounts(retired.demo.vault_root)
    # Retired again in vault.db, while the file lists it: still listed once, as the file's.
    retire_account(
        retired.demo.vault_root,
        "work",
        host=retired.work.host,
        username=retired.work.username,
    )
    assert [one.id for one in config_of(retired.demo.backends).accounts] == ["personal", "work"]
    app = retired.app()
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        listed = accounts_listed(app)
        assert [type(one) for one in listed] == [Account, Account]
        assert [one.id for one in listed if isinstance(one, Account)] == ["personal", "work"]


def test_the_main_screen_on_a_retired_accounts_inbox(
    retired: Retired, snap_compare: Callable[..., bool]
) -> None:
    """A snapshot: ``work`` retired, after ``personal`` in the sidebar; its INBOX's vault copies
    in the list, with the header's counts as of its last sweep, pinned to 9:00 AM; and the first
    in the reader, opened from the vault."""
    swept = int(NOW.timestamp()) - 3 * 3600
    cache_path = retired.demo.backends.data_dir / CACHE_FILE
    with closing(connect(cache_path, CACHE)) as cache, transaction(cache):
        cache.execute("UPDATE accounts SET last_complete_sweep = ? WHERE id = 'work'", (swept,))

    async def open_the_retired_inbox(pilot: Pilot[None]) -> None:
        await settle(pilot)
        app = pilot.app
        assert isinstance(app, MailArchiveApp)
        await open_in_sidebar(pilot, app, "work", "INBOX")
        await pilot.press("l")
        await settle(pilot)

    app = retired.app()
    assert snap_compare(app, terminal_size=SIZE, run_before=open_the_retired_inbox)


async def test_a_retired_accounts_folder_names_senders_and_subjects_are_drawn_safely(
    retired: Retired, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control and bidirectional characters in a retired account's folder name, senders and
    subjects never reach the screen, nor do the line breaks in them (D20): not in its folder,
    not in a conversation's row, its senders or the thread view, and not in a search's hits.
    Indexing is kept out of the way, so that what the header cache says of its mail, which
    this makes untrusted, is what the screen shows throughout."""
    monkeypatch.setattr(archiving, "index", lambda *args, **options: None)
    evil = "Evil" + chr(0x1B) + "]0;owned" + chr(0x07) + chr(0x202E) + "\nforged"
    subject = "Subject" + chr(0x1B) + "[31m" + chr(0x2066) + "\r\nforged"
    sender = "Sender" + chr(0x9B) + "2J" + chr(0x202D) + "\nforged"
    vault_path = retired.demo.vault_root / DB_FILE
    with closing(connect(vault_path, VAULT)) as vault, transaction(vault):
        (name,) = vault.execute(
            "SELECT vf.name FROM folders vf WHERE vf.account = 'work' AND vf.name != 'INBOX' "
            "AND EXISTS (SELECT 1 FROM messages v WHERE v.folder_id = vf.id) "
            "ORDER BY vf.name LIMIT 1"
        ).fetchone()
        vault.execute(
            "UPDATE folders SET name = ?, segments = ? WHERE account = 'work' AND name = ?",
            (evil, json.dumps([evil]), name),
        )
    cache_path = retired.demo.backends.data_dir / CACHE_FILE
    with closing(connect(cache_path, CACHE)) as cache, transaction(cache):
        cache.execute(
            "UPDATE folders SET name = ? WHERE account = 'work' AND name = ?", (evil, name)
        )
        for table in ("server_messages", "bodies"):
            cache.execute(
                f"UPDATE {table} SET subject = ?, from_name = ? WHERE account = 'work'",  # noqa: S608
                (subject, sender),
            )
    app = retired.app()
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await open_in_sidebar(pilot, app, "work", evil)
        await pilot.press("l")
        await settle(pilot)
        lines = screen_text(app)
        assert not any(CONTROLS.search(line) for line in lines)
        assert any("Evil]0;owned forged · work (retired)" in line for line in lines)
        assert any("Subject[31m forged" in line for line in lines)
        assert any("Sender2J forged" in line for line in lines)
        folder_node(app, "work", evil)  # Listed, under its safe label.
        # A conversation's row names its senders, and the thread view stacks its messages.
        await pilot.press("h")
        messages = app.query_one(MessageList)
        index = next(
            n
            for n in range(messages.rows)
            if (row := messages.row_at(n)) is not None and row.messages > 1
        )
        messages.move_to(index)
        await settle(pilot)
        row = messages.current
        assert row is not None and row.senders and all(name == sender for name, _ in row.senders)
        await pilot.press("right")
        await settle(pilot)
        lines = screen_text(app)
        assert not any(CONTROLS.search(line) for line in lines)
        assert any("Sender2J forged" in line for line in lines)
        assert not any(line.lstrip().startswith("forged") for line in lines)
        # And a search's hits: only its mail carries that sender, and only its vault copies
        # show, never the server rows the hits were found through (#116).
        await pilot.press("left")
        await settle(pilot)
        await pilot.press("slash", *"from:sender", "enter")
        await settle(pilot)
        search = app._search
        assert search is not None and search.found is not None
        hits = search.found.rows
        assert hits and all(each.account == "work" and each.kind == VAULT_ROW for each in hits)
        # Those the reader hasn't indexed show what the header cache says, untrusted.
        assert any(each.subject == subject and each.from_name == sender for each in hits)
        lines = screen_text(app)
        assert not any(CONTROLS.search(line) for line in lines)
        assert any("Sender2J forged" in line for line in lines)
        assert not any(line.lstrip().startswith("forged") for line in lines)
