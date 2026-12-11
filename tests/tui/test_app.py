"""The TUI (#7): its panes, the message list, the keys and their overrides, and the demo's
header, driven with Textual's Pilot against the demo mailbox."""

import asyncio
import dataclasses
import gc
import os
import re
import signal
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from textual.command import CommandPalette
from textual.containers import VerticalScroll
from textual.widgets import Header, Static

from mail_archive.core import listing
from mail_archive.core.db import CACHE, CACHE_FILE, cache_transaction, connect, transaction
from mail_archive.core.listing import SERVER, VAULT, Scope
from mail_archive.core.state import Place, attach_vault
from mail_archive.core.vault import open_vault
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import data as data_module
from mail_archive.tui import keys as keys_module
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.commands import ActionCommands
from mail_archive.tui.data import DataUnavailable
from mail_archive.tui.keys import ACTIONS, CHORD_TIMEOUT
from mail_archive.tui.screens.help import HelpScreen
from mail_archive.tui.widgets.list_header import ListHeader
from mail_archive.tui.widgets.message_list import MAX_PAGES, MessageList
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.sidebar import ScopeSwitch, Sidebar
from mail_archive.tui.widgets.status_bar import StatusBar
from tests.conftest import copy_demo, write_fstab
from tests.tui.helpers import NOW, SIZE, add_keys, app_on, screen_text, settle

#: Control characters a subject or name could carry, none of which may reach the terminal:
#: C0 but tab and newline, DEL, C1, and the bidirectional controls U+202A to U+202E and U+2066
#: to U+2069 (D20), written as code points, never literally.
_RANGES = ((0x00, 0x08), (0x0B, 0x1F), (0x7F, 0x9F), (0x202A, 0x202E), (0x2066, 0x2069))
CONTROLS = re.compile("[" + "".join(f"{chr(a)}-{chr(b)}" for a, b in _RANGES) + "]")


async def test_the_main_screen_has_three_panes_and_the_status_bar(
    demo_mailbox: DemoMailbox,
) -> None:
    """The sidebar, the list and the reader are side by side, between the header and the
    status bar, and the list has the focus."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        panes = [app.query_one(f"#{name}") for name in ("sidebar-pane", "list-pane", "reader")]
        lefts = [pane.region.x for pane in panes]
        assert lefts == sorted(lefts) and all(pane.region.width > 0 for pane in panes)
        assert app.query_one(Header).region.y == 0
        assert app.query_one(StatusBar).region.y == SIZE[1] - 1
        assert isinstance(app.focused, MessageList)


async def test_a_demo_run_shows_demo_in_the_header(demo_mailbox: DemoMailbox) -> None:
    """Demo runs say DEMO in the header; runs on your own mail don't."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert app.sub_title == "DEMO"
        assert "mail-archive — DEMO" in screen_text(app)[0]
    own = app_on(demo_mailbox, backends=dataclasses.replace(demo_mailbox.backends, demo=False))
    async with own.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert "DEMO" not in screen_text(own)[0]


async def test_the_first_inbox_opens_with_its_counts_and_first_message(
    demo_mailbox: DemoMailbox,
) -> None:
    """At start, the first account's INBOX is open: the list shows its rows, a conversation
    once each (#10), the header its counts, and the reader its newest row: here a
    conversation, its messages stacked."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert app.folder is not None and app.folder.source is not None
        assert (app.folder.account, app.folder.name) == ("personal", "INBOX")
        messages = app.query_one(MessageList)
        header = app.query_one(ListHeader).header
        assert header is not None
        with closing(connect(demo_mailbox.backends.data_dir / CACHE_FILE, CACHE)) as cache:
            with attach_vault(cache, open_vault(demo_mailbox.vault_root)):
                grouped = listing.size(cache, app.folder.source, Scope.ALL, conversations=True)
                rows = listing.page(
                    cache, app.folder.source, Scope.ALL, limit=1_000, conversations=True
                )
        assert messages.rows == grouped.rows < header.counts.messages + header.counts.only_copy
        reader = app.query_one(ReaderPane)
        assert reader.row is not None and reader.row == messages.current
        assert reader.row.messages > 1 and reader.in_conversation
        text = "\n".join(screen_text(app))
        assert f"{header.counts.messages:,} emails · in your vault " in text
        assert "INBOX · Personal" in text
        said = str(reader.query_one("#reader-headers", Static).content)
        assert f"{reader.row.messages} messages in this conversation" in said
        assert len(reader.members) == reader.row.messages
        single = sum(row.messages for row in rows)
        assert single >= header.counts.messages  # Each conversation holds its folder's rows.


async def test_j_k_and_the_arrows_move_the_cursor_and_the_reader_follows(
    demo_mailbox: DemoMailbox,
) -> None:
    """j and ↓ move down, k and ↑ up, never past either end, and the reader shows the row."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)
        for key, cursor in (("j", 1), ("down", 2), ("k", 1), ("up", 0), ("k", 0)):
            await pilot.press(key)
            await settle(pilot)
            assert messages.cursor == cursor, key
            assert app.query_one(ReaderPane).row == messages.current
        await pilot.press("end")
        await settle(pilot)
        assert messages.cursor == messages.rows - 1
        await pilot.press("j")
        assert messages.cursor == messages.rows - 1
        await pilot.press("home")
        await pilot.press("pagedown")
        await settle(pilot)
        assert messages.cursor == messages.size.height // 2
        await pilot.press("pageup")
        assert messages.cursor == 0


async def test_x_and_space_select_and_escape_clears(demo_mailbox: DemoMailbox) -> None:
    """x and space select or deselect the cursor's message, or every message of the cursor's
    conversation (#10); the status bar counts them, and Esc clears the selection."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)
        await pilot.press("x", "j", "space", "j", "x", "k", "x")
        await settle(pilot)
        first, third = messages.row_at(0), messages.row_at(2)
        assert first is not None and third is not None
        wanted = {*first.keys, *third.keys}
        assert messages.selected == wanted and len(wanted) > 2
        assert f"{len(wanted)} selected" in screen_text(app)[-1]
        await pilot.press("escape")
        await settle(pilot)
        assert messages.selected == set()
        assert "selected" not in screen_text(app)[-1]


async def test_space_selects_only_in_the_list(demo_mailbox: DemoMailbox) -> None:
    """Keys are scoped to the pane (D11): in the sidebar, space folds a folder instead."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("h")
        assert isinstance(app.focused, Sidebar)
        await pilot.press("space", "x")
        await settle(pilot)
        assert app.query_one(MessageList).selected == set()


async def test_z_steps_the_scope_and_the_list_shows_the_rows_of_each(
    demo_mailbox: DemoMailbox,
) -> None:
    """z steps All, Server, Vault, then All again. All shows the three states, Server none
    that is only copy, and Vault none that is server only (the core tests check every row)."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)
        seen = {}
        for scope in (Scope.ALL, Scope.SERVER, Scope.VAULT):
            assert app.scope is scope and app.query_one(ScopeSwitch).scope is scope
            rows = []
            await pilot.press("home")
            for _ in range(messages.rows):
                await settle(pilot)
                rows.append(messages.current)
                await pilot.press("j")
            seen[scope] = rows
            await pilot.press("z")
            await settle(pilot)
        assert app.scope is Scope.ALL
        places = {scope: {row.state.place for row in rows} for scope, rows in seen.items()}
        assert places[Scope.ALL] == set(Place)
        assert places[Scope.SERVER] == {Place.SERVER_ONLY, Place.IN_VAULT}
        assert places[Scope.VAULT] == {Place.IN_VAULT, Place.ONLY_COPY}
        assert {row.kind for row in seen[Scope.SERVER]} == {SERVER}
        assert {row.kind for row in seen[Scope.VAULT]} == {VAULT}
        assert len(seen[Scope.ALL]) == len(seen[Scope.SERVER]) + sum(
            row.state.place is Place.ONLY_COPY for row in seen[Scope.ALL]
        )
        text = "\n".join(screen_text(app))
        assert "[All]" in text


async def test_chords_go_to_the_accounts_inbox_sent_and_drafts(
    demo_mailbox: DemoMailbox,
) -> None:
    """g s, g d and g i open the current account's Sent, Drafts and INBOX: on Gmail, views of
    All Mail; on IMAP, the SPECIAL-USE folders."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        opened = []
        for keys in (("g", "s"), ("g", "d"), ("g", "i")):
            await pilot.press(*keys)
            await settle(pilot)
            assert app.folder is not None
            opened.append(app.folder.name)
        assert opened == ["[Gmail]/Sent Mail", "[Gmail]/Drafts", "INBOX"]
        sidebar = app.query_one(Sidebar)
        node = sidebar.cursor_node
        assert node is not None and node.data is app.folder
        await pilot.press("h")
        for _ in range(40):  # Down the sidebar to the work account's INBOX.
            await pilot.press("j")
            await settle(pilot)
            if app.folder is not None and app.folder.account == "work":
                break
        await pilot.press("g", "s")
        await settle(pilot)
        assert app.folder is not None and (app.folder.account, app.folder.name) == ("work", "Sent")


async def test_a_pending_chord_shows_in_the_status_bar_until_it_times_out(
    demo_mailbox: DemoMailbox,
) -> None:
    """After g, the status bar shows the pending g until the second key, or for a second; a key
    that finishes no chord cancels it, and does nothing else."""
    assert CHORD_TIMEOUT == 1.0
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("g")
        await pilot.pause()
        assert app.pending_chord == "g"
        assert " g … " in screen_text(app)[-1]
        await pilot.pause(CHORD_TIMEOUT + 0.2)
        assert app.pending_chord is None
        assert "…" not in screen_text(app)[-1]
        await pilot.press("i")  # Too late: i alone does nothing.
        await settle(pilot)
        folder = app.folder
        await pilot.press("g", "j")  # Not a chord: cancelled, and j doesn't move the cursor.
        await settle(pilot)
        assert app.pending_chord is None and app.folder is folder
        assert app.query_one(MessageList).cursor == 0


async def test_tab_h_and_l_move_between_the_panes(demo_mailbox: DemoMailbox) -> None:
    """tab and shift+tab go round the panes; h and l go left and right, stopping at the ends."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        order = []
        for key in ("tab", "tab", "tab", "shift+tab", "h", "h", "h", "l", "l", "l"):
            await pilot.press(key)
            order.append(type(app.focused).__name__)
        assert order == [
            "ReaderPane",
            "Sidebar",
            "MessageList",
            "Sidebar",
            "Sidebar",
            "Sidebar",
            "Sidebar",
            "MessageList",
            "ReaderPane",
            "ReaderPane",
        ]


async def test_j_and_k_in_the_sidebar_open_the_folders_they_land_on(
    demo_mailbox: DemoMailbox,
) -> None:
    """In the sidebar, j and k move through the folders, and each one opens as it is reached."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("h", "j")
        await settle(pilot)
        assert app.folder is not None and app.folder.name == "Family"
        await pilot.press("k")
        await settle(pilot)
        assert app.folder is not None and app.folder.name == "INBOX"


async def test_question_mark_lists_the_keys_in_effect(demo_mailbox: DemoMailbox) -> None:
    """? shows every action with its keys, scrolling when they don't all fit, and Esc closes
    it."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("question_mark")
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen)
        text = "\n".join(screen_text(app))
        scroll = app.screen.query_one(VerticalScroll)
        while scroll.scroll_y < scroll.max_scroll_y:  # A page at a time, to the end.
            scroll.scroll_page_down(animate=False)
            await pilot.pause()
            text += "\n" + "\n".join(screen_text(app))
        for action in ACTIONS:
            assert action.description in text, action.name
        assert re.search(r"j, ↓ +Next message", text)
        assert re.search(r"g i +Go to Inbox", text)
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, HelpScreen)


async def test_an_override_in_config_toml_takes_effect(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """[keys] in config.toml replaces an action's keys, everywhere: the binding, the help
    screen and the status bar's hints; a chord can be rebound, and a key alone made a chord."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    add_keys(demo, 'next_message = "n"\nscope = "s"\ngo_to_sent = "g t"\nhelp = "f1"')
    app = app_on(demo)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)
        await pilot.press("j", "down")
        await settle(pilot)
        assert messages.cursor == 0  # Its default keys are gone.
        await pilot.press("n")
        await settle(pilot)
        assert messages.cursor == 1
        await pilot.press("s")
        await settle(pilot)
        assert app.scope is Scope.SERVER
        await pilot.press("g", "t")
        await settle(pilot)
        assert app.folder is not None and app.folder.name == "[Gmail]/Sent Mail"
        assert "s scope" in screen_text(app)[-1] and "f1 keys" in screen_text(app)[-1]
        await pilot.press("f1")
        await pilot.pause()
        text = "\n".join(screen_text(app))
        assert re.search(r" n +Next message", text)
        assert re.search(r"g t +Go to Sent", text)


async def test_overrides_that_cant_apply_are_told(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """An action that doesn't exist, or a key that can't be read, is said in a notification;
    the defaults stand."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    add_keys(demo, 'compose = "c"\nquit = "ctrl+nonsense"')
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        said = [notification.message for notification in app._notifications]
        assert any("keys.compose: no such action" in message for message in said)
        assert any("keys.quit: can't read" in message for message in said)
        await pilot.press("q")
    assert app.return_code == 0


async def test_the_command_palette_offers_every_action(demo_mailbox: DemoMailbox) -> None:
    """ctrl+p opens the palette, which lists every action but itself, with its keys, and runs
    the one chosen."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        provider = ActionCommands(app.screen)
        found = [hit async for hit in provider.discover()]
        names = [action.description for action in ACTIONS if action.name != "command_palette"]
        assert [hit.display for hit in found] == names
        assert all(hit.help for hit in found)
        await pilot.press("ctrl+p")
        await pilot.pause()
        assert isinstance(app.screen, CommandPalette)
        await pilot.press(*"scope: all")
        await pilot.pause(0.5)
        await pilot.press("enter")
        await settle(pilot)
        assert app.scope is Scope.SERVER


async def test_q_quits(demo_mailbox: DemoMailbox) -> None:
    """q exits the app, with return code 0 and no signal."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("q")
    assert app.return_code == 0
    assert app.signalled is None


async def test_mail_text_reaches_the_screen_inert(demo_mailbox: DemoMailbox) -> None:
    """Escape sequences, control characters and bidirectional controls in subjects and names,
    as the generator's control-characters mail carries, never reach the screen (D20)."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)
        found = False
        for _ in range(messages.rows):
            row = messages.current
            assert row is not None
            if row.subject and CONTROLS.search(row.subject):
                found = True
                for line in screen_text(app):
                    assert not CONTROLS.search(line), line
            await pilot.press("j")
            await settle(pilot)
        assert found, "no subject with control characters in the demo's INBOX"


async def test_the_header_says_how_old_stale_states_are(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """A folder whose last sync failed shows "as of" its last good one; fresh states say
    nothing of their age (docs/PLAN.md §5.4)."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert not any(" as of " in line for line in screen_text(app))
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    synced = int(NOW.timestamp()) - 3 * 3600
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with transaction(cache):
            cache.execute(
                "UPDATE folders SET stale = 1, last_complete_sweep = ? WHERE swept = 1", (synced,)
            )
    app = app_on(demo)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        header = app.query_one(ListHeader).header
        assert header is not None and header.stale
        assert any("as of 9:00 AM" in line for line in screen_text(app))


async def test_an_error_reaches_the_screen_inert(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder that can't be read says why in the list, on one line, without the control
    characters its error carries (D20)."""
    error = "no such folder" + chr(0x1B) + "]0;owned" + chr(0x07) + chr(0x202E) + "\nforged"

    def fail(*args: object, **options: object) -> None:
        raise sqlite3.OperationalError(error)

    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        monkeypatch.setattr("mail_archive.core.listing.size", fail)
        await pilot.press("z")
        await settle(pilot)
        lines = screen_text(app)
        assert any("Can't read this folder: no such folder]0;" in line for line in lines)
        assert not any(CONTROLS.search(line) for line in lines)
        note = app.query_one(MessageList).note
        assert note is not None and "\n" not in note and note.endswith(" forged")


async def test_a_date_python_cant_show_is_drawn_as_dashes(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """A row dated after year 9999, as a far-future Date header can make a restored copy, is
    drawn with dashes for its date, and the list and the reader carry on (#86's known limit)."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    app = app_on(demo)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        first = app.query_one(MessageList).current
    assert first is not None and first.kind == SERVER
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with transaction(cache):
            cache.execute(
                "UPDATE server_messages SET internal_date = ? WHERE id = ?", (10**12, first.id)
            )
    app = app_on(demo)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)
        assert messages.current is not None and messages.current.id == first.id
        top = screen_text(app)[messages.region.y]
        assert re.search(r"▶. .* -- +│", top), top  # The date column, then the list's border.
        await pilot.press("j", "k")
        await settle(pilot)
        assert app.query_one(ReaderPane).row == messages.current
    assert app.return_code in (None, 0)


@pytest.mark.parametrize("local_zone", ["America/Chicago"], indirect=True)
async def test_a_row_the_local_zone_dates_9999_12_31_is_drawn_with_that_day(
    demo_mailbox: DemoMailbox, tmp_path: Path, local_zone: str
) -> None:
    """In the local zone, as the app runs, a row the zone dates 9999-12-31 is drawn with that
    day, at the day's last minute too, which six hours west of UTC is in year 10000 at UTC; and
    its card in the reader's thread view says when it was received (#374). Both used to be
    drawn with dashes."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    app = app_on(demo)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        first = app.query_one(MessageList).current
    assert first is not None and first.kind == SERVER
    last = int(datetime(9999, 12, 31, 23, 59, tzinfo=ZoneInfo(local_zone)).timestamp())
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with transaction(cache):
            cache.execute(
                "UPDATE server_messages SET internal_date = ? WHERE id = ?", (last, first.id)
            )
    app = app_on(demo, tz=None)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)
        assert messages.current is not None and messages.current.id == first.id
        lines = screen_text(app)
        top = lines[messages.region.y]
        assert re.search(r"▶. .* Dec 31, 9999 *│", top), top
        assert any(" · Fri, Dec 31, 9999," in line for line in lines), "\n".join(lines)


async def test_memory_holds_a_few_pages_however_far_the_list_scrolls(
    demo_mailbox: DemoMailbox,
) -> None:
    """Scrolling all of All Mail, row by row, keeps at most a few pages of rows."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("h")
        for _ in range(30):
            await pilot.press("j")
            await settle(pilot)
            if app.folder is not None and app.folder.name == "[Gmail]/All Mail":
                break
        await pilot.press("l")
        messages = app.query_one(MessageList)
        most = 0
        for _ in range(messages.rows):
            await pilot.press("j")
            await settle(pilot)
            most = max(most, messages.cached_rows)
        assert messages.cursor == messages.rows - 1
        assert most <= MAX_PAGES * 50


async def test_no_accounts_says_how_to_add_one(tmp_path: Path) -> None:
    """With no accounts, the list says how to add one, and nothing is read from a server."""
    from mail_archive.backends import Backends
    from mail_archive.config import Config
    from mail_archive.demo.mailbox import MemoryPasswords

    def no_session(account: object, **_: object) -> object:
        raise AssertionError("the TUI opened a session")

    backends = Backends(
        config_path=tmp_path / "config.toml",
        default_vault=tmp_path / "vault",
        config_required=False,
        data_dir=tmp_path / "data",
        open_session=no_session,  # type: ignore[arg-type]
        open_writable_session=no_session,  # type: ignore[arg-type]
        read_password=no_session,  # type: ignore[arg-type]
        describe_server=str,  # type: ignore[arg-type]
        passwords=MemoryPasswords(),
    )
    config = Config(path=backends.config_path, vault=backends.default_vault)
    app = MailArchiveApp(backends, config)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert any("No accounts yet" in line for line in screen_text(app))


async def test_mail_that_cant_be_read_is_said_never_shown_as_a_traceback(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """When the cache can't be opened, the list and a notification say why; the app runs on."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    broken = tmp_path / "not-a-directory"
    broken.write_text("")
    backends = dataclasses.replace(demo.backends, data_dir=broken)
    app = app_on(demo, backends=backends)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        assert any("Can't read the mail" in line for line in screen_text(app))
        await pilot.press("q")
    assert app.return_code == 0


async def test_the_tui_checks_the_vaults_drive_unless_the_backends_are_the_demos(
    demo_mailbox: DemoMailbox, tmp_path: Path, fstab: Path, mounted: set[Path]
) -> None:
    """The TUI opens the vault as search does: with the check on, as for a vault of your own, a
    vault where /etc/fstab mounts a drive, with nothing mounted there, can't be read, and the
    list says so rather than show archived mail as server only (#66). The demo's own backends
    skip the check, so the same files show (#89)."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    write_fstab(fstab, Path("/"), demo.vault_root)  # Nothing is mounted there.
    checked = app_on(demo, backends=dataclasses.replace(demo.backends, check_mounts=True))
    async with checked.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert any("Can't read the mail" in line for line in screen_text(checked))
        with pytest.raises(DataUnavailable) as caught:
            await checked.data.ready()
    assert str(caught.value) == (
        f"can't read the vault at {demo.vault_root}: {fstab} mounts its drive at "
        f"{demo.vault_root}, and nothing is mounted there; mount the drive"
    )

    skipped = app_on(demo)
    async with skipped.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert skipped.query_one(MessageList).rows > 0


async def test_sigterm_and_sighup_ask_the_app_to_exit(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While it runs, SIGHUP asks the app to exit and is recorded; a second SIGHUP, as zsh
    sends, changes nothing; a second SIGTERM would end the run at once (the real one is
    patched out here, since it would end pytest). The handlers come back afterwards."""
    raised: list[int] = []
    monkeypatch.setattr("mail_archive.tui.app.signal.raise_signal", raised.append)
    signals = (signal.SIGTERM, signal.SIGHUP)
    before = {signum: signal.getsignal(signum) for signum in signals}
    for signum in signals:  # As a terminal leaves them: a CI job may ignore SIGHUP.
        signal.signal(signum, signal.SIG_DFL)
    try:
        app = app_on(demo_mailbox)
        async with app.run_test(size=SIZE) as pilot:
            await settle(pilot)
            app._take_signals()
            os.kill(os.getpid(), signal.SIGHUP)
            await pilot.pause(0.1)
            os.kill(os.getpid(), signal.SIGHUP)
            await pilot.pause(0.1)
            assert app.signalled == signal.SIGHUP
            assert raised == []
            app._on_signal(signal.SIGTERM)
            assert raised == [signal.SIGTERM]
            app._give_back_signals()
        assert all(signal.getsignal(signum) is signal.SIG_DFL for signum in signals)
    finally:
        for signum, handler in before.items():
            signal.signal(signum, handler)


def test_the_app_keeps_its_backends_and_config(demo_mailbox: DemoMailbox) -> None:
    """The app reaches what it works on through the backends and the config it was given."""
    app = app_on(demo_mailbox)
    assert app.backends is demo_mailbox.backends
    assert app.data.data_dir == demo_mailbox.backends.data_dir
    assert app.data.vault_root == app.config.vault == demo_mailbox.vault_root


async def test_a_thread_of_its_own_checkpoints_what_the_data_thread_writes(
    demo_mailbox: DemoMailbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The data thread's commits never checkpoint ``cache.db``'s log, which a thread of its own
    does now and then (#439): a write on the data thread reaches the database file itself, and
    the checkpoint that takes it there isn't taken for another connection's write."""
    monkeypatch.setattr(data_module, "CHECKPOINT_SECONDS", 0.05)
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    path = demo.backends.data_dir / CACHE_FILE

    def checkpoints(cache: sqlite3.Connection) -> int:
        return cache.execute("PRAGMA wal_autocheckpoint").fetchone()[0]

    def write(cache: sqlite3.Connection) -> None:
        with cache_transaction(cache):
            cache.execute("INSERT INTO ui_state (key, value) VALUES ('#439', 'written')")

    def in_the_file() -> bool:
        """Whether the database file holds the write, read without its log."""
        try:
            with closing(sqlite3.connect(f"file:{path}?immutable=1", uri=True)) as file:
                return (
                    file.execute("SELECT 1 FROM ui_state WHERE key = '#439'").fetchone() is not None
                )
        except sqlite3.Error:  # Read while a checkpoint wrote it.
            return False

    app = app_on(demo)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert await app.data.call(checkpoints) == 0
        await app.data.call(app.data.changed)  # Whatever came before.
        await app.data.call(write)
        deadline = asyncio.get_running_loop().time() + 10
        while not in_the_file():
            assert asyncio.get_running_loop().time() < deadline, "no checkpoint took the write"
            await asyncio.sleep(0.02)
        assert not await app.data.call(app.data.changed)


async def test_the_app_freezes_its_widgets_for_the_collector_and_none_of_the_mail(
    demo_mailbox: DemoMailbox,
) -> None:
    """Once its panes are laid out, the app freezes what is left, so that the garbage
    collector's full collections skip it (#115): its widgets, but nothing it reads from the
    mail, such as the list's rows, which can become garbage that a frozen collector would
    never free. As it ends, it unfreezes them all."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert gc.get_freeze_count() > 0
        walked = {id(each) for each in gc.get_objects()}  # What the collector doesn't skip.
        messages = app.query_one(MessageList)
        row = messages.current
        assert id(messages) not in walked and id(app.query_one(ReaderPane)) not in walked
        assert row is not None and gc.is_tracked(row) and id(row) in walked
    assert gc.get_freeze_count() == 0


def test_the_key_table_lists_each_action_once() -> None:
    """Every action has a name, a description and default keys, and two share a key only when
    they work in different panes (D11): space selects in the list, and enter reads the message
    from it (#30); both fold in the reader."""
    names = [action.name for action in ACTIONS]
    assert len(names) == len(set(names))
    panes: dict[str, list[set[str]]] = {}
    for key, name in keys_module.KeyTable.from_config({}).singles:
        where = keys_module.BY_NAME[name].where.lower()
        panes.setdefault(key, []).append(
            {"anywhere"} if where == "anywhere" else set(where.split(", "))
        )
    for key, wheres in panes.items():
        for number, one in enumerate(wheres):
            for other in wheres[number + 1 :]:
                assert "anywhere" not in one | other and not one & other, key
    assert [key for key, wheres in panes.items() if len(wheres) > 1] == ["space", "enter"]
    assert all(action.description and action.keys for action in ACTIONS)
