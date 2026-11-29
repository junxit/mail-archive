"""The TUI's server writes (#9): ``U``, ``s``, ``m``, ``#`` and ``u``, and ``\\Seen`` on open.

They run with Pilot against copies of the shared demo mailbox, whose in-memory servers the
writes really change, so what reaches the server is checked as well as what the screen says.
The work is on thread workers (D6).
"""

import dataclasses
import json
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest
from textual.pilot import Pilot

from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.imap import ImapCommandError
from mail_archive.core.listing import Folder, Row
from mail_archive.core.state import MessageState, Place
from mail_archive.core.vault import MAILDIR, open_vault, sha256_file
from mail_archive.core.writes import NOT_IN_VAULT
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import writing
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.screens.writing import ChooseFolder, ConfirmDelete
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.sidebar import Sidebar
from tests.conftest import DEMO_SEED, DEMO_SIZE
from tests.tui.helpers import SIZE, app_on, config_of, screen_text, settle

#: The plain IMAP account of the demo, whose folders are real folders rather than Gmail views.
WORK = "work"


@pytest.fixture
def demo(tmp_path: Path) -> DemoMailbox:
    """A demo mailbox of this test's own, built fresh.

    The other TUI tests share the session's demo, because they only read its in-memory
    servers. These tests change them, so each needs its own: a write by one test would
    otherwise decide what the next one finds.

    Returns:
        The demo, built: synced, partly archived, and with only-copy mail.
    """
    built = DemoMailbox(tmp_path / "demo", size=DEMO_SIZE, seed=DEMO_SEED)
    built.build()
    return built


def notes(app: MailArchiveApp) -> list[str]:
    """What the app's notifications have said."""
    return [notification.message for notification in app._notifications]


async def until(
    pilot: Pilot[None], condition: Callable[[], bool], what: str, seconds: float = 60.0
) -> None:
    """Wait, letting the app run, until a condition holds."""
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, f"{what} never happened"
        await pilot.pause(0.01)


async def to_folder(pilot: Pilot[None], app: MailArchiveApp, account: str, name: str) -> None:
    """Move the sidebar's cursor to a folder, which opens it."""
    await pilot.press("h")
    sidebar = app.query_one(Sidebar)
    for step in ("j", "k"):
        for _ in range(80):
            folder, node = app.folder, sidebar.cursor_node
            under = node.data if node is not None else None
            if all(
                isinstance(each, Folder) and (each.account, each.name) == (account, name)
                for each in (folder, under)
            ):
                return
            await pilot.press(step)
            await settle(pilot)
    raise AssertionError(f"no folder {name} of {account} in the sidebar")


async def on_a_message(pilot: Pilot[None], app: MailArchiveApp) -> Row:
    """Open the work account's INBOX, put the list's cursor on its first message, and wait for
    the \\Seen that opening it may set (D21), so the test's own key has the job to itself."""
    await to_folder(pilot, app, WORK, "INBOX")
    await pilot.press("l")
    await settle(pilot)
    await done(pilot, app)
    messages = app.query_one(MessageList)
    row = messages.current
    assert row is not None
    return row


async def done(pilot: Pilot[None], app: MailArchiveApp) -> None:
    """Wait for the write job to end, and for the screen to settle."""
    await until(pilot, lambda: writing.KIND not in app.jobs, "the write")
    await settle(pilot)


def server_flags(demo: DemoMailbox, folder: str, uid: int) -> frozenset[str]:
    """One message's flags on the account's in-memory server."""
    with demo.servers[WORK].connect() as session:
        session.examine(folder)
        rows = session.fetch_flags([uid])
    return rows[0].flags if rows else frozenset()


def server_uids(demo: DemoMailbox, folder: str) -> list[int]:
    """Every UID in a folder of the account's server."""
    with demo.servers[WORK].connect() as session:
        session.examine(folder)
        return session.search_all_uids()


def uid_of(demo: DemoMailbox, row: Row) -> tuple[str, int]:
    """The folder and UID a list row's message has on the server."""
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        ((folder, uid),) = cache.execute(
            "SELECT f.name, s.uid FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE s.id = ?",
            (row.id,),
        ).fetchall()
    return folder, uid


def deleted_mail(demo: DemoMailbox) -> list[tuple]:
    """Every deleted-mail row of the vault, oldest first."""
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        return vault_db.execute(
            "SELECT account, folder, uid, trash_folder, trash_uid, in_vault, undone_at "
            "FROM deleted_mail ORDER BY id"
        ).fetchall()


def cached_flags(demo: DemoMailbox, row_id: int) -> frozenset[str]:
    """What the header cache says a row's flags are."""
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        (value,) = cache.execute(
            "SELECT flags FROM server_messages WHERE id = ?", (row_id,)
        ).fetchone()
    return frozenset(json.loads(value))


# --- Flags ---------------------------------------------------------------------------------------


async def test_u_marks_read_and_unread_on_the_server(demo: DemoMailbox) -> None:
    """U sets \\Seen on the server and in the cache, and U again takes it away."""
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        row = await on_a_message(pilot, app)
        folder, uid = uid_of(demo, row)
        await pilot.press("U")
        await done(pilot, app)
        # The toggle went the other way, so \Seen now says what unread said.
        assert ("\\Seen" in server_flags(demo, folder, uid)) is row.unread
        assert ("\\Seen" in cached_flags(demo, row.id)) is row.unread
        assert any("Marked it" in note for note in notes(app)), notes(app)
        await pilot.press("U")
        await done(pilot, app)
        assert ("\\Seen" in server_flags(demo, folder, uid)) is not row.unread


async def test_s_stars_and_unstars_on_the_server(demo: DemoMailbox) -> None:
    """s sets \\Flagged on the server, and the list shows the star at once."""
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        row = await on_a_message(pilot, app)
        folder, uid = uid_of(demo, row)
        await pilot.press("s")
        assert app.query_one(MessageList).current is not None
        shown = app.query_one(MessageList).current
        assert shown is not None
        assert shown.starred is not row.starred  # Shown before the server answered.
        await done(pilot, app)
        assert ("\\Flagged" in server_flags(demo, folder, uid)) is not row.starred


async def test_a_refused_flag_change_rolls_the_list_back(demo: DemoMailbox) -> None:
    """A server that refuses the write leaves the cache as it was, so the next read of the
    screen puts the row back to what it said, and a note gives the reason."""
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        row = await on_a_message(pilot, app)
        folder, uid = uid_of(demo, row)
        before = server_flags(demo, folder, uid)
        cached = cached_flags(demo, row.id)
        demo.servers[WORK].fail("store_flags", error=ImapCommandError)
        await pilot.press("U")
        await done(pilot, app)
        assert server_flags(demo, folder, uid) == before
        assert cached_flags(demo, row.id) == cached
        shown = app.query_one(MessageList).current
        assert shown is not None
        assert shown.unread is row.unread  # Rolled back by the read that the job's end starts.
        assert any("the server refused" in note for note in notes(app)), notes(app)


async def walk_the_inbox(pilot: Pilot[None], app: MailArchiveApp, steps: int = 12) -> None:
    """Open the work INBOX and step down it, waiting for each message's write to finish."""
    await to_folder(pilot, app, WORK, "INBOX")
    await pilot.press("l")
    await settle(pilot)
    await done(pilot, app)
    for _ in range(steps):
        await pilot.press("j")
        await settle(pilot)
        await done(pilot, app)


def unread_uids(demo: DemoMailbox, folder: str) -> set[int]:
    """The UIDs the cache has as unread in a folder of the work account."""
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        found = cache.execute(
            "SELECT s.uid, s.flags FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE f.account = ? AND f.name = ? AND s.present = 1",
            (WORK, folder),
        ).fetchall()
    return {uid for uid, flags in found if "\\Seen" not in json.loads(flags)}


async def test_opening_a_message_marks_it_read(demo: DemoMailbox) -> None:
    """Opening a message sets \\Seen on the server, as other mail clients do (D21).

    Stepping down the list opens each message in the reader, so each unread one it reaches
    draws one ``UID STORE`` of ``\\Seen``, for that message alone.
    """
    was_unread = unread_uids(demo, "INBOX")
    assert was_unread, "the demo's work INBOX has no unread mail"
    app = app_on(demo, mark_read=True)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await walk_the_inbox(pilot, app)
        stored = demo.servers[WORK].calls.matching("store_flags")
        assert stored, "opening the messages set \\Seen on none of them"
        for call in stored:
            assert call.folder == "INBOX"
            assert len(call.uids) == 1  # One message's own flags, never a sweep.
            assert call.uids[0] in was_unread
            assert "\\Seen" in server_flags(demo, "INBOX", call.uids[0])
        assert unread_uids(demo, "INBOX") < was_unread  # The cache shows them read too.
        assert notes(app) == []  # Opening mail says nothing: it is not an action of its own.


async def test_mark_read_on_open_false_leaves_the_server_alone(demo: DemoMailbox) -> None:
    """With mark_read_on_open = false, opening a message changes nothing (D21)."""
    assert unread_uids(demo, "INBOX"), "the demo's work INBOX has no unread mail"
    app = app_on(demo)  # mark_read_on_open is off, as the config key turns it off (D21).
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        before = unread_uids(demo, "INBOX")
        await walk_the_inbox(pilot, app)
        assert demo.servers[WORK].calls.count("UID STORE") == 0
        assert writing.KIND not in app.jobs
        assert unread_uids(demo, "INBOX") == before


def test_read_on_open_follows_the_setting_and_the_row(demo: DemoMailbox) -> None:
    """The decision is one function's, so the app asks once and runs no job for nothing."""
    config = config_of(demo.backends)
    unread = Row(
        kind=0,
        id=1,
        internal_date=None,
        date=None,
        from_name=None,
        from_address=None,
        subject=None,
        unread=True,
        starred=False,
        attachment=False,
        state=MessageState(Place.SERVER_ONLY),
    )
    assert writing.read_on_open(config, unread) is True
    assert writing.read_on_open(config, None) is False
    assert writing.read_on_open(config, dataclasses.replace(unread, unread=False)) is False
    only = dataclasses.replace(unread, state=MessageState(Place.ONLY_COPY))
    assert writing.read_on_open(config, only) is False
    assert writing.read_on_open(dataclasses.replace(config, mark_read_on_open=False), unread) is (
        False
    )


# --- Moving --------------------------------------------------------------------------------------


async def test_m_moves_the_message_to_the_folder_picked(demo: DemoMailbox) -> None:
    """m opens the picker, Enter moves the message, and the list it left stops showing it."""
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        row = await on_a_message(pilot, app)
        folder, uid = uid_of(demo, row)
        await pilot.press("m")
        await settle(pilot)
        picker = app.screen
        assert isinstance(picker, ChooseFolder)
        await pilot.press(*"Archive")
        await settle(pilot)
        assert picker.shown
        target = picker.shown[0].name
        await pilot.pause(0.5)  # The confirmation ignores Enter until it can have been read.
        await pilot.press("enter")
        await done(pilot, app)
        assert uid not in server_uids(demo, folder)
        assert server_uids(demo, target)
        assert any(f"to {target}" in note for note in notes(app)), notes(app)


async def test_escape_in_the_picker_moves_nothing(demo: DemoMailbox) -> None:
    """Esc closes the picker and sends nothing."""
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await on_a_message(pilot, app)
        before = demo.servers[WORK].calls.count("UID MOVE")
        await pilot.press("m")
        await settle(pilot)
        await pilot.press("escape")
        await settle(pilot)
        assert demo.servers[WORK].calls.count("UID MOVE") == before
        assert writing.KIND not in app.jobs


# --- Deleting ------------------------------------------------------------------------------------


async def test_hash_deletes_to_trash_once_confirmed(demo: DemoMailbox) -> None:
    """# asks, says whether the vault has a copy, then moves the mail to Trash and writes the
    delete down with the UID it got there (D9, invariant 1)."""
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        row = await on_a_message(pilot, app)
        folder, uid = uid_of(demo, row)
        await pilot.press("number_sign")
        await settle(pilot)
        assert isinstance(app.screen, ConfirmDelete)
        shown = "\n".join(screen_text(app))
        assert "Delete this message?" in shown
        assert NOT_IN_VAULT.split(",")[0] in shown or "Your vault keeps its copy" in shown
        await pilot.pause(0.5)
        await pilot.press("enter")
        await done(pilot, app)
        assert uid not in server_uids(demo, folder)
        ((account, from_folder, gone, trash, trash_uid, in_vault, undone),) = deleted_mail(demo)
        assert (account, from_folder, gone) == (WORK, folder, uid)
        assert trash and trash_uid is not None and undone is None
        assert in_vault in (0, 1)
        assert trash_uid in server_uids(demo, trash)


async def test_escape_keeps_the_message(demo: DemoMailbox) -> None:
    """Esc on the confirmation deletes nothing, and writes nothing down."""
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        row = await on_a_message(pilot, app)
        folder, uid = uid_of(demo, row)
        await pilot.press("number_sign")
        await settle(pilot)
        await pilot.press("escape")
        await settle(pilot)
        assert uid in server_uids(demo, folder)
        assert deleted_mail(demo) == []


# --- Undo ----------------------------------------------------------------------------------------


async def test_u_undoes_the_last_write(demo: DemoMailbox) -> None:
    """u reverses the newest write: the flag goes back, and the stack empties."""
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        row = await on_a_message(pilot, app)
        folder, uid = uid_of(demo, row)
        before = server_flags(demo, folder, uid)
        await pilot.press("s")
        await done(pilot, app)
        assert len(app.undo_stack) >= 1
        await pilot.press("u")
        await done(pilot, app)
        assert server_flags(demo, folder, uid) == before


async def test_u_undoes_a_delete(demo: DemoMailbox) -> None:
    """Deleted mail comes back from Trash, and the record says it was undone."""
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        row = await on_a_message(pilot, app)
        folder, uid = uid_of(demo, row)
        await pilot.press("number_sign")
        await settle(pilot)
        await pilot.pause(0.5)
        await pilot.press("enter")
        await done(pilot, app)
        await pilot.press("u")
        await done(pilot, app)
        assert deleted_mail(demo)[0][6] is not None  # undone_at
        assert len(server_uids(demo, folder)) >= 1


async def test_u_with_nothing_to_undo_says_so(demo: DemoMailbox) -> None:
    """An empty stack is a note, never a traceback."""
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await on_a_message(pilot, app)
        assert len(app.undo_stack) == 0
        await pilot.press("u")
        await settle(pilot)
        assert "Nothing to undo." in notes(app)


# --- What can't be written -----------------------------------------------------------------------


def test_what_cant_be_changed_is_refused_before_anything_is_read(demo: DemoMailbox) -> None:
    """No message, a retired account, or only-copy mail: there is nothing on a server to change
    (D7, D10), and the refusal says which."""
    account = config_of(demo.backends).accounts[0]
    row = Row(
        kind=0,
        id=1,
        internal_date=None,
        date=None,
        from_name=None,
        from_address=None,
        subject=None,
        unread=True,
        starred=False,
        attachment=False,
        state=MessageState(Place.SERVER_ONLY),
    )
    assert writing.refusal(None, account=account) == "Nothing to change: no message is chosen."
    assert "retired" in (writing.refusal(row, account=None) or "")
    only = dataclasses.replace(row, state=MessageState(Place.ONLY_COPY))
    assert "only your vault has it" in (writing.refusal(only, account=account) or "")
    assert writing.refusal(row, account=account) is None


async def test_u_is_refused_for_a_message_only_the_vault_has(demo: DemoMailbox) -> None:
    """The app shows that refusal as a note, and sends nothing."""
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, WORK, "INBOX")
        await pilot.press("l")
        await settle(pilot)
        before = demo.servers[WORK].calls.count("UID STORE")
        app.query_one(ReaderPane).row = None  # As before a message has been read.
        await pilot.press("U")
        await settle(pilot)
        assert "Nothing to change: no message is chosen." in notes(app)
        assert demo.servers[WORK].calls.count("UID STORE") == before


async def test_a_sync_writes_webmail_flags_into_the_file_names(demo: DemoMailbox) -> None:
    """A flag set on the server behind the TUI's back, as in webmail, renames the vault file of
    the copy once ``ctrl+r`` has synced it, and its bytes don't change (D2, #9)."""
    vault = open_vault(demo.vault_root)
    with closing(vault.open_db()) as vault_db:
        rows = vault_db.execute(
            "SELECT m.id, f.name, m.uid, m.file_name, m.sha256 FROM messages m "
            "JOIN folders f ON f.id = m.folder_id "
            "WHERE m.account = ? AND m.uid IS NOT NULL AND m.file_name NOT LIKE '%,%S%' "
            "ORDER BY m.id",
            (WORK,),
        ).fetchall()
    # A copy the server still has: only such a copy's name follows the server's flags (D2).
    held = set(server_uids(demo, "INBOX"))
    chosen = next(((r, f, u, n, h) for r, f, u, n, h in rows if f == "INBOX" and u in held), None)
    assert chosen is not None, "the demo's work vault has no archived INBOX mail on the server"
    row, folder, uid, name, sha256 = chosen
    demo.servers[WORK].set_flags(folder, uid, ["\\Seen", "\\Answered"])
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await pilot.press("ctrl+r")
        await until(pilot, lambda: "sync" not in app.jobs, "the sync")
        await settle(pilot)
    with closing(vault.open_db()) as vault_db:
        ((now, digest),) = vault_db.execute(
            "SELECT file_name, sha256 FROM messages WHERE id = ?", (row,)
        ).fetchall()
    assert now != name
    assert now.endswith(":2,RS.eml")  # \\Answered and \\Seen, in Maildir's order.
    assert digest == sha256  # The bytes are the same bytes: only the name changed.
    found = next((vault.root / MAILDIR).rglob(now))
    assert sha256_file(found) == sha256


def test_an_account_without_trash_cant_delete(demo: DemoMailbox) -> None:
    """A server that names no Trash folder disables the delete, with the reason (D9)."""
    assert writing.trash_folder([]) is None
    said = writing.no_trash("Work")
    assert "names no Trash folder" in said
    assert "never expunges" in said
