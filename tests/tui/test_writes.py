"""The TUI's server writes (#9): ``U``, ``s``, ``m``, ``#`` and ``u``, and ``\\Seen`` on open.

They run with Pilot against copies of the shared demo mailbox, whose in-memory servers the
writes really change, so what reaches the server is checked as well as what the screen says.
The work is on thread workers (D6).

``\\Seen`` on open is sent once each time the reader comes to a message, not each time the list
reads the message's row again and shows it afresh, so ``U`` and ``u`` stick (#318).
"""

import asyncio
import dataclasses
import json
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import closing
from pathlib import Path

import pytest
from textual.pilot import Pilot

from mail_archive.core import writes
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.imap import ImapCommandError
from mail_archive.core.listing import SERVER as SERVER_ROW
from mail_archive.core.listing import Folder, Row
from mail_archive.core.models import MoveResult
from mail_archive.core.opening import Where, index_opened
from mail_archive.core.state import MessageState, Place
from mail_archive.core.sync import LOCK_DIR, sync_account
from mail_archive.core.vault import MAILDIR, open_vault, sha256_file, vault_lock
from mail_archive.core.writes import NOT_IN_VAULT
from mail_archive.demo.fake_server import FakeWritableImapSession
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import writing
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.screens.writing import ChooseFolder, ConfirmDelete
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import Loaded, Problem, ReaderPane
from mail_archive.tui.widgets.sidebar import Sidebar
from tests.conftest import DEMO_SEED, DEMO_SIZE
from tests.tui.helpers import SIZE, app_on, config_of, said, screen_text, settle

#: The plain IMAP account of the demo, whose folders are real folders rather than Gmail views.
WORK = "work"

#: The demo's Gmail account, whose INBOX and labels are views of All Mail (D2).
GMAIL = "personal"
ALL_MAIL = "[Gmail]/All Mail"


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


#: A server that names each message a ``.SILENT`` store changed with a MODSEQ, as Dovecot's
#: does, and one that sends no untagged FETCH for it, as RFC 7162 allows (#203) and Gmail does
#: (#311).
SILENT_FETCH = pytest.mark.parametrize(
    "silent_fetch", [True, False], ids=["a MODSEQ reply", "no reply"]
)


@SILENT_FETCH
async def test_u_marks_read_and_unread_on_the_server(demo: DemoMailbox, silent_fetch: bool) -> None:
    """U sets \\Seen on the server and in the cache, and U again takes it away. A server that
    sends nothing for a .SILENT store changes nothing here: a fetch shows the change instead,
    so the note says what U did, with no warning (#203)."""
    demo.servers[WORK].silent_fetch = silent_fetch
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
        assert notes(app) == [f"Marked it {'read' if row.unread else 'unread'}."], notes(app)
        await pilot.press("U")
        await done(pilot, app)
        assert ("\\Seen" in server_flags(demo, folder, uid)) is not row.unread
        assert ("\\Seen" in cached_flags(demo, row.id)) is not row.unread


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


@SILENT_FETCH
async def test_opening_a_message_marks_it_read(demo: DemoMailbox, silent_fetch: bool) -> None:
    """Opening a message sets \\Seen on the server, as other mail clients do (D21).

    Stepping down the list opens each message in the reader, so each unread one it reaches
    draws one ``UID STORE`` of ``\\Seen``, for that message alone. On a server that sends
    nothing for a ``.SILENT`` store a fetch shows each one, so none draws a warning (#203).
    """
    demo.servers[WORK].silent_fetch = silent_fetch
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


# --- The read mark: once each time the reader comes to a message (#318) -------------------------


async def go_to(pilot: Pilot[None], app: MailArchiveApp, wanted: Callable[[Row], bool]) -> Row:
    """Put the list's cursor on the first loaded row that is wanted, but the one it is on, and
    wait for the reader to open it, and for the write that opening it may start (D21).

    Returns:
        The row, as the list had it before the reader came to it.
    """
    messages = app.query_one(MessageList)
    for index in range(messages.rows):
        row = messages.row_at(index)
        if row is not None and index != messages.cursor and wanted(row):
            messages.move_to(index)
            await settle(pilot)
            await done(pilot, app)
            return row
    raise AssertionError("no such row in the list")


def marked_on_open(app: MailArchiveApp, row: Row) -> bool:
    """Whether a list row is one message alone that the reader's opening marks read (D21)."""
    return row.messages == 1 and writing.read_on_open(app.config, row)


def the_same(app: MailArchiveApp, row: Row) -> Row:
    """The list's cursor's row, which must be the same message as a row read before.

    Returns:
        The row, as the list has it now.
    """
    shown = app.query_one(MessageList).current
    assert shown is not None and (shown.kind, shown.id) == (row.kind, row.id)
    return shown


@pytest.mark.parametrize("conversation", [False, True], ids=["a message", "a conversation"])
@SILENT_FETCH
async def test_u_on_the_open_message_sticks_with_the_read_mark_on(
    demo: DemoMailbox, silent_fetch: bool, conversation: bool
) -> None:
    """With mark_read_on_open on, the reader comes to an unread message, which opening marks
    read, and U then marks it unread: once U's job has ended and read the list again, which shows
    the message again, it is unread on the server, in the cache and in the list. Nothing marks it
    read again: no other UID STORE follows, and the top of the undo stack is U's (#318). So for a
    message alone and for a conversation's current message, the row's own; on a server that
    names a .SILENT store's messages, and on one that sends nothing (#203)."""
    demo.servers[WORK].silent_fetch = silent_fetch
    app = app_on(demo, mark_read=True)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await on_a_message(pilot, app)
        row = await go_to(  # A conversation's row reads as its own message does: unread.
            pilot,
            app,
            lambda row: (
                (row.messages > 1) is conversation and writing.read_on_open(app.config, row)
            ),
        )
        folder, uid = uid_of(demo, row)
        assert "\\Seen" in server_flags(demo, folder, uid)  # Marked read as it opened (D21).
        stores = demo.servers[WORK].calls.count("UID STORE")
        await pilot.press("U")
        await done(pilot, app)
        assert "\\Seen" not in server_flags(demo, folder, uid)
        assert "\\Seen" not in cached_flags(demo, row.id)
        assert the_same(app, row).unread  # As U's job's end read it again from the cache.
        assert demo.servers[WORK].calls.count("UID STORE") == stores + 1  # U's alone.
        last = app.undo_stack.last
        assert last is not None and last.words == "Marked it unread"
        assert said(app) == ["Marked it unread."], said(app)  # The read mark says nothing.


async def test_u_after_a_read_mark_leaves_it_unread_and_a_second_u_reaches_the_write_before(
    demo: DemoMailbox,
) -> None:
    """With mark_read_on_open on: s stars one message, then the reader comes to an unread one,
    which opening marks read. u takes that read mark back, and the message stays unread, though
    the job's end reads the list again and the reader shows the message again; so a second u
    reaches s, and takes the first message's star off (#318)."""
    app = app_on(demo, mark_read=True)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await on_a_message(pilot, app)
        first = await go_to(
            pilot,
            app,
            lambda row: (
                row.messages == 1 and row.state.place is not Place.ONLY_COPY and not row.starred
            ),
        )
        starred = uid_of(demo, first)
        await pilot.press("s")
        await done(pilot, app)
        assert "\\Flagged" in server_flags(demo, *starred)
        second = await go_to(pilot, app, lambda row: marked_on_open(app, row))
        opened = uid_of(demo, second)
        assert "\\Seen" in server_flags(demo, *opened)  # Marked read as it opened (D21).
        await pilot.press("u")
        await done(pilot, app)
        assert "\\Seen" not in server_flags(demo, *opened)
        assert "\\Seen" not in cached_flags(demo, second.id)
        assert the_same(app, second).unread
        await pilot.press("u")
        await done(pilot, app)
        assert "\\Flagged" not in server_flags(demo, *starred)
        assert "\\Seen" not in server_flags(demo, *opened)


async def test_moving_off_a_message_and_back_marks_it_read_again(demo: DemoMailbox) -> None:
    """With mark_read_on_open on, U leaves the open message unread; moving to the next message
    and back is a new opening of it, which marks it read again, once (#318, D21)."""
    app = app_on(demo, mark_read=True)
    server = demo.servers[WORK]
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await on_a_message(pilot, app)
        row = await go_to(pilot, app, lambda row: marked_on_open(app, row))
        folder, uid = uid_of(demo, row)
        await pilot.press("U")
        await done(pilot, app)
        assert "\\Seen" not in server_flags(demo, folder, uid)
        server.calls.clear()
        for step in ("j", "k"):
            await pilot.press(step)
            await settle(pilot)
            await done(pilot, app)
        assert not the_same(app, row).unread
        assert "\\Seen" in server_flags(demo, folder, uid)
        marks = [call.uids for call in server.calls.matching("store_flags") if uid in call.uids]
        assert marks == [(uid,)]  # Its read mark, once.


def star_in_cache(demo: DemoMailbox, row_id: int) -> None:
    """Star a message in the header cache, as another process's sync does once another client
    has starred it on the server."""
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        (value,) = cache.execute(
            "SELECT flags FROM server_messages WHERE id = ?", (row_id,)
        ).fetchone()
        flags = json.dumps(sorted({*json.loads(value), "\\Flagged"}))
        with cache:
            cache.execute("UPDATE server_messages SET flags = ? WHERE id = ?", (flags, row_id))


@pytest.mark.parametrize("held", ["read", "indexed"])
async def test_an_opening_the_lists_own_read_cuts_short_still_marks_it_read_once(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    """The reader comes to an unread message, and its opening is held before its read mark: as
    the message is read, on its thread worker, or as the opening waits for it to be indexed for
    search. Meanwhile another client stars the message, and the list reads its row again and
    shows it afresh, which starts the opening again and cuts the first one short. The message is
    marked read all the same, once (#318, D21)."""
    app = app_on(demo, mark_read=True)
    armed = False
    reading, read_on = threading.Event(), threading.Event()  # Held on its thread worker.
    indexing, index_on = asyncio.Event(), asyncio.Event()  # Held in the opening's own wait.
    read, ask = app._read_message, app.data.call

    def held_read(where: Where, wanted: Callable[[], bool]) -> Loaded | Problem | None:
        result = read(where, wanted)
        if armed and held == "read" and not reading.is_set():
            reading.set()
            assert read_on.wait(30), "the test never let the read go"
        return result

    async def held_call(
        function: Callable[..., object], *args: object, wanted: Callable[[], bool] | None = None
    ) -> object:
        if function is index_opened and armed and held == "indexed" and not indexing.is_set():
            indexing.set()
            await index_on.wait()  # Cut short here, as the opening waits for the data thread.
        return await ask(function, *args, wanted=wanted)

    monkeypatch.setattr(app, "_read_message", held_read)
    monkeypatch.setattr(app.data, "call", held_call)
    reached = reading.is_set if held == "read" else indexing.is_set
    server = demo.servers[WORK]
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await on_a_message(pilot, app)
        reader, messages = app.query_one(ReaderPane), app.query_one(MessageList)
        index, row = next(
            (n, one)
            for n in range(messages.rows)
            if (one := messages.row_at(n)) is not None
            and one.state.place is Place.SERVER_ONLY  # Not indexed till it is opened.
            and marked_on_open(app, one)
        )
        folder, uid = uid_of(demo, row)
        server.calls.clear()
        armed = True
        messages.move_to(index)
        try:
            await until(pilot, reached, "the opening, held")
            first = reader.row
            star_in_cache(demo, row.id)  # Another client starred it; another process synced.
            app.refresh_mail()  # As the poll does once it finds that another process wrote.
            await until(
                pilot,
                lambda: reader.row is not first and reader.row is not None and reader.row.starred,
                "the row shown afresh",
            )
        finally:
            read_on.set()
            index_on.set()
        await settle(pilot)
        await done(pilot, app)
        assert "\\Seen" in server_flags(demo, folder, uid)
        assert [call.uids for call in server.calls.matching("store_flags")] == [(uid,)]


@pytest.mark.parametrize("unread", [False, True], ids=["read, then U", "unread, then U twice"])
async def test_u_before_the_opening_has_read_the_message_sticks(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch, unread: bool
) -> None:
    """The reader comes to a message, and each opening of it is held as it reads it, as a fetch
    from a slow server is; meanwhile U says how it reads: once, on a message that reads as read,
    or twice, on one that reads as unread. Once the openings have read it, nothing marks it read:
    it stays unread, as U left it, and the only UID STOREs are U's (#318)."""
    app = app_on(demo, mark_read=True)
    armed, target = False, ("", 0)
    reached, gate = threading.Event(), threading.Event()
    read = app._read_message

    def held_read(where: Where, wanted: Callable[[], bool]) -> Loaded | Problem | None:
        result = read(where, wanted)
        if armed and (where.folder, where.uid) == target:
            reached.set()
            assert gate.wait(30), "the test never let the reads go"
        return result

    monkeypatch.setattr(app, "_read_message", held_read)
    server = demo.servers[WORK]
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await on_a_message(pilot, app)
        reader, messages = app.query_one(ReaderPane), app.query_one(MessageList)
        index, row = next(
            (n, one)
            for n in range(messages.rows)
            if (one := messages.row_at(n)) is not None
            and n != messages.cursor
            and one.messages == 1
            and one.state.place is not Place.ONLY_COPY
            and one.unread is unread
        )
        target = uid_of(demo, row)
        server.calls.clear()
        armed = True
        messages.move_to(index)
        presses = 2 if unread else 1
        try:
            await until(pilot, reached.is_set, "the opening, held")
            for _ in range(presses):
                before = reader.row
                await pilot.press("U")
                await until(
                    pilot,
                    lambda before=before: writing.KIND not in app.jobs and reader.row is not before,
                    "U's job's end, and the row shown afresh",
                )
        finally:
            gate.set()
        await settle(pilot)
        await done(pilot, app)
        assert "\\Seen" not in server_flags(demo, *target)
        assert len(server.calls.matching("store_flags")) == presses  # U's alone.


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


def gmail_state(demo: DemoMailbox, uid: int) -> tuple[frozenset[str], frozenset[str]]:
    """One All Mail message's labels and flags on the Gmail account's in-memory server."""
    with demo.servers[GMAIL].connect() as session:
        session.examine(ALL_MAIL)
        (row,) = session.fetch_flags([uid])
    return frozenset(row.gm_labels or ()), row.flags


async def on_a_gmail_message(
    pilot: Pilot[None], app: MailArchiveApp, demo: DemoMailbox, where: str, *, without: str
) -> tuple[Row, int]:
    """Put the reader on a Gmail message listed under All Mail: a search's hit, or a row of All
    Mail opened in the sidebar; one message, not a conversation, whose labels lack one.

    Returns:
        The row, and the message's UID in All Mail.
    """
    places = None
    if where == "a search's hit":
        await pilot.press("slash", *"in:inbox", "enter")
        await settle(pilot)
        search = app._search
        assert search is not None and search.found is not None
        places = search.found.places
    else:
        await to_folder(pilot, app, GMAIL, ALL_MAIL)
        await pilot.press("l")
        await settle(pilot)
    messages = app.query_one(MessageList)
    for index in range(messages.rows):
        row = messages.row_at(index)
        if row is None or row.kind != SERVER_ROW or row.messages != 1:
            continue
        if places is not None and places.get((row.kind, row.id)) != (GMAIL, ALL_MAIL):
            continue
        folder, uid = uid_of(demo, row)
        if folder == ALL_MAIL and without not in gmail_state(demo, uid)[0]:
            messages.move_to(index)
            await settle(pilot)
            assert app.query_one(ReaderPane).row == row
            return row, uid
    raise AssertionError(f"no Gmail message without {without} listed under All Mail")


@pytest.mark.parametrize("where", ["a search's hit", "a row of All Mail"])
async def test_m_from_all_mail_on_gmail_labels_it_and_u_takes_the_label_off(
    demo: DemoMailbox, where: str
) -> None:
    """On Gmail a search's hit is listed under All Mail (D2), as is a row of All Mail opened in
    the sidebar, so m to a label adds the label and takes none away (#233): one UID STORE on
    All Mail, no UID MOVE or UID COPY, the message keeps every label it had, and the note says
    it was labeled. u takes that label off again, and nothing else."""
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        _, uid = await on_a_gmail_message(pilot, app, demo, where, without="Travel")
        labels, flags = before = gmail_state(demo, uid)
        server = demo.servers[GMAIL]
        server.calls.clear()
        await pilot.press("m")
        await settle(pilot)
        picker = app.screen
        assert isinstance(picker, ChooseFolder)
        await pilot.press(*"Travel")
        await settle(pilot)
        assert [folder.name for folder in picker.shown] == ["Travel"]
        await pilot.pause(0.5)  # The confirmation ignores Enter until it can have been read.
        await pilot.press("enter")
        await done(pilot, app)
        assert (server.calls.count("UID MOVE"), server.calls.count("UID COPY")) == (0, 0)
        (stored,) = server.calls.matching("UID STORE")
        assert (stored.method, stored.folder, stored.uids) == ("store_labels", ALL_MAIL, (uid,))
        assert gmail_state(demo, uid) == (labels | {"Travel"}, flags)
        assert any(note.startswith("Labeled it Travel: ") for note in notes(app)), notes(app)
        assert not any(note.startswith("Moved") for note in notes(app)), notes(app)
        await pilot.press("u")
        await done(pilot, app)
        assert gmail_state(demo, uid) == before
        assert "Took the Travel label off it." in notes(app), notes(app)
        assert (server.calls.count("UID MOVE"), server.calls.count("UID COPY")) == (0, 0)


def cached(demo: DemoMailbox, statement: str, *params: object) -> list[tuple]:
    """Read the header cache, as the app has written it."""
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        return cache.execute(statement, params).fetchall()


async def cursor_on(pilot: Pilot[None], app: MailArchiveApp, wanted: Callable[[Row], bool]) -> Row:
    """Put the list's cursor, and so the reader, on the first loaded row that is wanted."""
    messages = app.query_one(MessageList)
    for index in range(messages.rows):
        row = messages.row_at(index)
        if row is not None and wanted(row):
            messages.move_to(index)
            await settle(pilot)
            assert app.query_one(ReaderPane).row == row
            return row
    raise AssertionError("no such row in the list")


async def m_to(pilot: Pilot[None], app: MailArchiveApp, typed: str) -> None:
    """Press m, narrow the picker to the one folder whose name holds what is typed, take it,
    and wait for the move."""
    await pilot.press("m")
    await settle(pilot)
    picker = app.screen
    assert isinstance(picker, ChooseFolder)
    await pilot.press(*typed)
    await settle(pilot)
    assert len(picker.shown) == 1, [folder.name for folder in picker.shown]
    await pilot.pause(0.5)  # The confirmation ignores Enter until it can have been read.
    await pilot.press("enter")
    await done(pilot, app)


async def test_a_move_out_of_trash_into_inbox_leaves_no_undo_out_of_all_mail(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review's path to a UID MOVE out of All Mail into a view (#233): # on an INBOX
    message, then m from Trash to INBOX, a real move. That move writes a row in INBOX's own
    folder, which keeps the message on the server until the next sync drops it, and which a
    search finds, listed in INBOX; m from it to All Mail is a real move, out of INBOX's folder.
    u would then move the mail back out of All Mail into INBOX, so it refuses, with nothing
    sent, and says why."""
    sent: list[tuple[str | None, str]] = []
    real = FakeWritableImapSession.move

    def move(session: FakeWritableImapSession, uids: Iterable[int], folder: str) -> MoveResult:
        sent.append((session._selected, folder))
        return real(session, uids, folder)

    monkeypatch.setattr(FakeWritableImapSession, "move", move)
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, GMAIL, "INBOX")
        await pilot.press("l")
        await settle(pilot)
        row = await cursor_on(
            pilot,
            app,
            lambda r: r.kind == SERVER_ROW and r.messages == 1 and '"' not in (r.subject or '"'),
        )
        ((gm_msgid, subject),) = cached(
            demo, "SELECT gm_msgid, subject FROM server_messages WHERE id = ?", row.id
        )
        await pilot.press("number_sign")
        await settle(pilot)
        assert isinstance(app.screen, ConfirmDelete)
        await pilot.pause(0.5)
        await pilot.press("enter")
        await done(pilot, app)
        await to_folder(pilot, app, GMAIL, "[Gmail]/Trash")
        await pilot.press("l")
        await settle(pilot)
        trashed = cached(
            demo,
            "SELECT s.id FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE f.name = '[Gmail]/Trash' AND s.gm_msgid = ? AND s.present = 1",
            gm_msgid,
        )
        await cursor_on(pilot, app, lambda r: r.kind == SERVER_ROW and (r.id,) in trashed)
        await m_to(pilot, app, "INBOX")
        assert sent[-1] == ("[Gmail]/Trash", "INBOX")
        assert any(note.startswith("Moved it to INBOX: ") for note in notes(app)), notes(app)
        in_inbox = (
            "SELECT s.uid FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE f.account = ? AND f.name = 'INBOX' AND s.present = 1"
        )
        assert cached(demo, in_inbox, GMAIL) == [
            (demo.servers[GMAIL]._by_msgid[gm_msgid].uids["INBOX"],)
        ]
        await pilot.press("slash", *f'subject:"{subject}"', "enter")
        await settle(pilot)
        search = app._search
        assert search is not None and search.found is not None
        (stray,) = [key for key, place in search.found.places.items() if place == (GMAIL, "INBOX")]
        await cursor_on(pilot, app, lambda r: (r.kind, r.id) == stray)
        await m_to(pilot, app, "All")
        assert sent[-1] == ("INBOX", ALL_MAIL)  # Out of INBOX's folder: a move Gmail archives by.
        moved = len(sent)
        await pilot.press("u")
        await done(pilot, app)
        assert (
            "Didn't undo it: putting it back would move it out of [Gmail]/All Mail into INBOX, "
            "which mail-archive never does on Gmail; nothing was changed."
        ) in notes(app), notes(app)
        assert len(sent) == moved
        places = {ALL_MAIL, "[Gmail]/Trash", "[Gmail]/Spam"}
        assert [each for each in sent if each[0] == ALL_MAIL and each[1] not in places] == []


#: A Gmail label named with a space, a quote and an accented letter, and one whose name holds a
#: line break, which no session can send (#232).
SUIVI = 'Suivi "café"'
BROKEN = "Broken" + chr(10) + "label"


async def test_m_and_u_between_inbox_and_a_label_named_with_a_space_a_quote_and_an_accent(
    demo: DemoMailbox,
) -> None:
    """The owner's check, on the demo's Gmail account (#232): m a message from INBOX to a label
    named with a space, a quote and an accented letter, then u; m it there again, then from
    there back to INBOX, then u. Each m moves it and each u puts it back, on the server, and the
    notes say so. m to a label whose name no session can send is refused before anything is
    sent, with a note that says why, never one that says the job stopped."""
    server = demo.servers[GMAIL]
    server.add_folder(SUIVI)
    server.add_folder(BROKEN)
    with (
        closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache,
        server.connect() as reader,
    ):
        sync_account(reader, cache, GMAIL)  # So that the sidebar and the picker list them.
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, GMAIL, "INBOX")
        await pilot.press("l")
        await settle(pilot)
        row = await cursor_on(pilot, app, lambda r: r.kind == SERVER_ROW and r.messages == 1)
        _, uid = uid_of(demo, row)
        labels, _ = gmail_state(demo, uid)
        labeled = labels - {"\\Inbox"} | {SUIVI}

        def it(wanted: Row) -> bool:
            return (wanted.kind, wanted.id) == (row.kind, row.id)

        await m_to(pilot, app, "Suivi")
        assert gmail_state(demo, uid)[0] == labeled
        assert any(note.startswith(f"Moved it to {SUIVI}: ") for note in notes(app)), notes(app)
        await pilot.press("u")
        await done(pilot, app)
        assert gmail_state(demo, uid)[0] == labels
        assert notes(app)[-1] == "Moved it back to INBOX.", notes(app)
        await cursor_on(pilot, app, it)
        await m_to(pilot, app, "Suivi")
        assert gmail_state(demo, uid)[0] == labeled
        await to_folder(pilot, app, GMAIL, SUIVI)
        await pilot.press("l")
        await settle(pilot)
        await cursor_on(pilot, app, it)
        await m_to(pilot, app, "INBOX")
        assert gmail_state(demo, uid)[0] == labels
        assert notes(app)[-1].startswith("Moved it to INBOX: "), notes(app)
        await pilot.press("u")
        await done(pilot, app)
        assert gmail_state(demo, uid)[0] == labeled
        assert notes(app)[-1] == f"Moved it back to {SUIVI}.", notes(app)
        stores = server.calls.count("UID STORE")
        await cursor_on(pilot, app, it)
        await m_to(pilot, app, "Broken")
        assert notes(app)[-1] == (
            "Didn't move it: the label Broken label can't be sent to the server, since a "
            "label's name can't hold a control character, a line break or invalid Unicode; "
            "nothing was changed."
        ), notes(app)
        assert server.calls.count("UID STORE") == stores
        assert gmail_state(demo, uid)[0] == labeled
        assert not any("stopped" in note for note in notes(app)), notes(app)


async def test_m_and_u_on_a_gmail_that_names_nothing_under_silent(demo: DemoMailbox) -> None:
    """The owner's check of #311, on the demo's Gmail account standing in for Gmail, which sends
    no untagged FETCH for a .SILENT store of labels or flags: m a message from INBOX to a label,
    then u; the same into Starred. A fetch confirms each, so each note says the message moved,
    then that it went back, never that the server changed nothing, and the server agrees."""
    server = demo.servers[GMAIL]
    server.silent_fetch = False
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, GMAIL, "INBOX")
        await pilot.press("l")
        await settle(pilot)

        def plain(wanted: Row) -> bool:
            if wanted.kind != SERVER_ROW or wanted.messages != 1:
                return False
            labels, flags = gmail_state(demo, uid_of(demo, wanted)[1])
            return "Travel" not in labels and "\\Flagged" not in flags

        row = await cursor_on(pilot, app, plain)
        _, uid = uid_of(demo, row)
        before = gmail_state(demo, uid)

        def it(wanted: Row) -> bool:
            return (wanted.kind, wanted.id) == (row.kind, row.id)

        for typed, name, labels, flags in (
            ("Travel", "Travel", before[0] - {"\\Inbox"} | {"Travel"}, before[1]),
            ("Starred", "[Gmail]/Starred", before[0] - {"\\Inbox"}, before[1] | {"\\Flagged"}),
        ):
            await cursor_on(pilot, app, it)
            await m_to(pilot, app, typed)
            assert notes(app)[-1].startswith(f"Moved it to {name}: "), notes(app)
            assert gmail_state(demo, uid) == (labels, flags)
            await pilot.press("u")
            await done(pilot, app)
            assert notes(app)[-1] == "Moved it back to INBOX.", notes(app)
            assert gmail_state(demo, uid) == before
        assert not any("changed nothing" in note for note in notes(app)), notes(app)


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


@SILENT_FETCH
async def test_u_undoes_the_last_write(demo: DemoMailbox, silent_fetch: bool) -> None:
    """u reverses the newest write: the flag goes back, on the server and in the cache, and the
    stack empties; on a server that sends nothing for a ``.SILENT`` store too (#203)."""
    demo.servers[WORK].silent_fetch = silent_fetch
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
        assert cached_flags(demo, row.id) == before
        assert notes(app) == [
            f"{'Unstarred' if row.starred else 'Starred'} it.",
            f"{'Starred' if row.starred else 'Unstarred'} it.",
        ], notes(app)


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


def an_unread_copy_in_the_vault(demo: DemoMailbox) -> tuple[int, str, int, str, str]:
    """A copy of work's INBOX mail in the vault, named unread, that the server still has: only
    such a copy's name follows the server's flags (D2).

    Returns:
        Its row in ``vault.db``, its folder, its UID, its file's name and its sha256.
    """
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        rows = vault_db.execute(
            "SELECT m.id, f.name, m.uid, m.file_name, m.sha256 FROM messages m "
            "JOIN folders f ON f.id = m.folder_id "
            "WHERE m.account = ? AND m.uid IS NOT NULL AND m.file_name NOT LIKE '%,%S%' "
            "ORDER BY m.id",
            (WORK,),
        ).fetchall()
    held = set(server_uids(demo, "INBOX"))
    chosen = next(((r, f, u, n, h) for r, f, u, n, h in rows if f == "INBOX" and u in held), None)
    assert chosen is not None, "the demo's work vault has no archived INBOX mail on the server"
    return chosen


def file_of(demo: DemoMailbox, row: int) -> tuple[str, str]:
    """The name ``vault.db`` records for a vault row's file, and the sha256 of its bytes, after
    checking that the file of that name on disk has those bytes."""
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        ((name, digest),) = vault_db.execute(
            "SELECT file_name, sha256 FROM messages WHERE id = ?", (row,)
        ).fetchall()
    assert [sha256_file(found) for found in (demo.vault_root / MAILDIR).rglob(name)] == [digest]
    return name, digest


def owed_renames(demo: DemoMailbox) -> int:
    """How many vault files owe a rename for their flags (#420)."""
    ((count,),) = cached(demo, "SELECT count(*) FROM owed_renames")
    return count


async def test_a_sync_writes_webmail_flags_into_the_file_names(demo: DemoMailbox) -> None:
    """A flag set on the server behind the TUI's back, as in webmail, renames the vault file of
    the copy once ``ctrl+r`` has synced it, and its bytes don't change (D2, #9)."""
    row, folder, uid, name, sha256 = an_unread_copy_in_the_vault(demo)
    demo.servers[WORK].set_flags(folder, uid, ["\\Seen", "\\Answered"])
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await pilot.press("ctrl+r")
        await until(pilot, lambda: "sync" not in app.jobs, "the sync")
        await settle(pilot)
    now, digest = file_of(demo, row)
    assert now != name
    assert now.endswith(":2,RS.eml")  # \\Answered and \\Seen, in Maildir's order.
    assert digest == sha256  # The bytes are the same bytes: only the name changed.


async def owe_a_rename(pilot: Pilot[None], app: MailArchiveApp, demo: DemoMailbox) -> None:
    """Sync with ``ctrl+r`` while another command holds the vault, as an archive does for its
    whole run, so that the sync's rename is owed (#420); then let the vault go."""
    with vault_lock(demo.backends.data_dir / LOCK_DIR, open_vault(demo.vault_root)):
        await pilot.press("ctrl+r")
        await until(pilot, lambda: "sync" not in app.jobs, "the sync")
        await settle(pilot)
        assert owed_renames(demo) == 1


async def test_a_sync_that_finds_the_vault_held_owes_the_rename_and_the_next_sync_makes_it(
    demo: DemoMailbox,
) -> None:
    """``ctrl+r``'s sync of a flag set in webmail, while another command holds the vault, leaves
    the file's name, and owes its rename, rather than drop it. Once the vault is free, nothing
    has waited for it, so the name stays until the next ``ctrl+r``, which reads no change but
    makes the rename, to the flags the cache holds; the bytes don't change (D2, #420)."""
    row, folder, uid, name, sha256 = an_unread_copy_in_the_vault(demo)
    demo.servers[WORK].set_flags(folder, uid, ["\\Seen", "\\Answered"])
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await owe_a_rename(pilot, app, demo)
        assert file_of(demo, row) == (name, sha256)
        await pilot.press("ctrl+r")
        await until(pilot, lambda: "sync" not in app.jobs, "the next sync")
        await settle(pilot)
    assert file_of(demo, row) == (name.partition(":")[0] + ":2,RS.eml", sha256)
    assert owed_renames(demo) == 0


async def test_a_rename_a_sync_owes_is_made_as_the_next_job_ends(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no live updates, and no sync after it, a rename that a sync owes is made as the next
    job the app runs ends, here U's on another message, once the vault is free: a job that ends
    may be the one that held the vault, as a write or an archive does. Every rename, U's own
    and the one owed, runs on the job's thread, never the UI's (D6, #420)."""
    row, folder, uid, name, sha256 = an_unread_copy_in_the_vault(demo)
    demo.servers[WORK].set_flags(folder, uid, ["\\Seen", "\\Answered"])
    on_ui: list[bool] = []
    rename = writes.rename_for_flags

    def renaming(*args: object, **options: object) -> object:
        on_ui.append(threading.current_thread() is threading.main_thread())
        return rename(*args, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(writes, "rename_for_flags", renaming)
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await owe_a_rename(pilot, app, demo)
        assert file_of(demo, row) == (name, sha256)
        await to_folder(pilot, app, WORK, "INBOX")
        await pilot.press("l")
        await settle(pilot)
        other = await cursor_on(
            pilot,
            app,
            lambda r: r.kind == SERVER_ROW and r.messages == 1 and uid_of(demo, r) != (folder, uid),
        )
        await pilot.press("U")
        await done(pilot, app)
        # U went through: read now if it was unread, and unread if it was read.
        assert ("\\Seen" in server_flags(demo, *uid_of(demo, other))) == other.unread
    assert file_of(demo, row) == (name.partition(":")[0] + ":2,RS.eml", sha256)
    assert owed_renames(demo) == 0
    assert on_ui and not any(on_ui)


def test_an_account_without_trash_cant_delete(demo: DemoMailbox) -> None:
    """A server that names no Trash folder disables the delete, with the reason (D9)."""
    assert writing.trash_folder([]) is None
    said = writing.no_trash("Work")
    assert "names no Trash folder" in said
    assert "never expunges" in said
