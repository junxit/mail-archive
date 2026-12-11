"""Live updates in the TUI (#13): new mail shows up in the open list without a key, after a
dropped connection too, a stalled server never stalls the screen, and the periodic sync and the
sweep after mail leaves run on their own, for an account added while the app runs too (#30).
A flag changed behind the TUI's back, or left to the next sync by a move into Starred, renames
the vault file once the watcher has read it (#400); while another command holds the vault, the
rename is owed, and a later sync, a job's end or the next run makes it (#420).
An account whose login was refused is passed over until ctrl+r or a new password, and the
watchers' threads are their own, so that jobs and opening mail always have one (#112). A login
mail-archive can't send, as the server offers no way to, is said to be the server's
configuration, not a wrong password, and the status bar tells it from a refused one, as a
snapshot of each shows (#153), and so it tells one whose password holds a control character or a
NUL, which mail-archive can't send (#271). A server that can't check logins just now, as it says
[UNAVAILABLE], is said once a spell, and named in the status bar after a refused login, as a
snapshot shows too (#154), while its account's watcher logs in again on its own (#326). An
account whose watcher waits for its password is named there after a refused one and before the
rest, as a snapshot shows as well (#221).

Each test builds a small demo of its own, whose in-memory servers it changes as another client
would, and runs the app with live updates on and short timings.
"""

import asyncio
import dataclasses
import inspect
import logging
import signal
import socket
import sqlite3
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from functools import partial
from pathlib import Path
from types import FrameType
from typing import NoReturn

import pytest
from textual.pilot import Pilot

from mail_archive import cli
from mail_archive.backends import Backends
from mail_archive.config import Account, add_account, make_account, remove_account
from mail_archive.core import imap_adapter, writes
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.imap import (
    ImapCommandError,
    ImapConnectionError,
    ImapLoginError,
    ImapLoginNotOffered,
    ImapLoginUnsendable,
    ImapSession,
    WritableSession,
)
from mail_archive.core.imap_adapter import GuardedIMAPClient, PasswordLogin, _log_in
from mail_archive.core.listing import SERVER
from mail_archive.core.live import (
    Ended,
    FolderSynced,
    LoginsDown,
    NoPassword,
    Offline,
    Refused,
    Watching,
)
from mail_archive.core.logins import REREAD_AFTER
from mail_archive.core.opening import Origin
from mail_archive.core.state import Place
from mail_archive.core.sync import LOCK_DIR, SyncAlreadyRunning, account_lock
from mail_archive.core.vault import (
    MAILDIR,
    flag_letters,
    open_vault,
    parse_file_name,
    sha256_file,
    vault_lock,
)
from mail_archive.credentials import CredentialError
from mail_archive.demo import MIN_SIZE
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import configuring, syncing, writing
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.configuring import NewAccount
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.status_bar import StatusBar
from mail_archive.tui.work import Job
from tests.conftest import DEMO_SEED, DEMO_SIZE
from tests.core.test_logins import Clock, candidates, watched
from tests.messages import note
from tests.scripted_imap import CAPABILITIES, NON_ASCII_PASSWORD, PASSWORD, ScriptedServer
from tests.tui.helpers import SIZE, app_on, screen_text, settle
from tests.tui.test_writes import cursor_on, done, m_to, to_folder


@pytest.fixture
def demo(tmp_path: Path) -> DemoMailbox:
    """A small demo of the test's own, whose servers it may change.

    Returns:
        The demo, built.
    """
    built = DemoMailbox(tmp_path / "demo", size=MIN_SIZE, seed=DEMO_SEED)
    built.build()
    return built


def live_app(
    demo: DemoMailbox,
    *,
    sync_seconds: float = 3600.0,
    backends: Backends | None = None,
    mark_read: bool = False,
) -> MailArchiveApp:
    """The app on a demo, with live updates and short timings.

    Args:
        demo: The demo.
        sync_seconds: How often the periodic sync runs; by default, not during a test.
        backends: Other backends to use, such as ones whose logins a test stands in.
        mark_read: Mark each message read on the server as it opens (D21), as a run of your
            own does; off by default, as ``app_on()`` has it.

    Returns:
        The app, not yet running.
    """
    app = app_on(demo, backends=backends, live=True, mark_read=mark_read)
    app.sync_seconds = sync_seconds
    assert app.live is not None
    app.live.first_backoff = 0.3
    app.live.retry_seconds = 0.2
    app.live.sweep_delay = 0.2
    return app


async def until(condition: Callable[[], bool], what: str, seconds: float = 10.0) -> float:
    """Wait, letting the app run, until a condition holds.

    Returns:
        How long it took, in seconds.

    Raises:
        AssertionError: If it doesn't within ``seconds``.
    """
    started = time.monotonic()
    while not condition():
        assert time.monotonic() - started < seconds, f"timed out waiting for {what}"
        await asyncio.sleep(0.02)
    return time.monotonic() - started


async def started(pilot: Pilot[None], app: MailArchiveApp) -> None:
    """Wait until the app shows its first folder, every account is watched, and the first sync
    has ended."""
    status = app.query_one(StatusBar)
    await until(lambda: app.query_one(MessageList).rows > 0, "the first folder")
    await until(lambda: status.live == "live", "every account watched")
    await until(lambda: "sync" not in app.jobs, "the first sync")
    await pilot.pause()


def shown(app: MailArchiveApp, text: str) -> int:
    """How many lines of the screen hold a text."""
    return sum(text in line for line in screen_text(app))


def notes(app: MailArchiveApp) -> list[str]:
    """What the app's notifications have said."""
    return [notification.message for notification in app._notifications]


async def test_new_mail_shows_in_the_open_list_without_a_key(demo: DemoMailbox) -> None:
    """Mail delivered to INBOX while the app is open is in the list within seconds, with no key
    pressed, and the status bar says the mail is live. The first sync, as the app starts,
    says nothing when all goes well."""
    app = live_app(demo)
    async with app.run_test(size=SIZE) as pilot:
        await started(pilot, app)
        assert app.folder is not None and app.folder.name == "INBOX"
        demo.servers[app.folder.account].add_message("INBOX", note(901))
        took = await until(lambda: shown(app, "Note 901") == 1, "the new mail in the list")
        assert took < 5
        assert notes(app) == []


async def test_a_dropped_connection_comes_back_without_a_key_or_duplicate_rows(
    demo: DemoMailbox,
) -> None:
    """When the watcher's connection drops, the status bar says the account is offline while it
    waits, then live again once it has reconnected on its own; the mail that came meanwhile, and
    after, shows once each."""
    app = live_app(demo)
    async with app.run_test(size=SIZE) as pilot:
        await started(pilot, app)
        await settle(pilot)  # The list reads the first sync's new mail once its job ends (#245).
        assert app.folder is not None
        server = demo.servers[app.folder.account]
        rows = app.query_one(MessageList).rows
        server.before("idle", lambda: server.add_message("INBOX", note(902)))
        server.fail("idle")
        server.add_message("INBOX", note(901))  # Ends the IDLE under way; the next one drops.
        status = app.query_one(StatusBar)
        await until(lambda: status.live_warning, "the account offline")
        assert status.live == "Personal offline"
        assert shown(app, "Personal offline") == 1 and shown(app, "q quit") == 1
        await until(lambda: status.live == "live", "live again")
        await until(lambda: shown(app, "Note 902") == 1, "the mail from meanwhile")
        server.add_message("INBOX", note(903))
        await until(lambda: shown(app, "Note 903") == 1, "the mail after")
        await pilot.pause(0.5)
        assert [shown(app, f"Note {n}") for n in (901, 902, 903)] == [1, 1, 1]
        assert app.query_one(MessageList).rows == rows + 3


async def test_a_stalled_server_never_stalls_the_screen(demo: DemoMailbox) -> None:
    """While the server holds the watcher's next call, keys still answer at once, and once it
    lets go the new mail shows."""
    app = live_app(demo)
    async with app.run_test(size=SIZE) as pilot:
        await started(pilot, app)
        assert app.folder is not None
        server = demo.servers[app.folder.account]
        reached, opened = threading.Event(), threading.Event()

        def stall() -> None:
            reached.set()
            assert opened.wait(30), "the test never let the server go"

        server.before("examine", stall)
        server.add_message("INBOX", note(901))
        await until(reached.is_set, "the stalled call")
        messages = app.query_one(MessageList)
        try:
            for step in ("j", "j", "k"):
                cursor = messages.cursor
                pressed = time.monotonic()
                await pilot.press(step)
                await until(lambda c=cursor: messages.cursor != c, f"{step} to move")
                assert time.monotonic() - pressed < 1
        finally:
            opened.set()
        await until(lambda: shown(app, "Note 901") == 1, "the new mail")


async def test_the_periodic_sync_brings_in_mail_from_other_folders(demo: DemoMailbox) -> None:
    """Mail in a folder that isn't watched arrives with the periodic sync, quietly."""
    app = live_app(demo, sync_seconds=0.5)
    async with app.run_test(size=SIZE) as pilot:
        await started(pilot, app)
        demo.servers["work"].add_message("Archive", note(904))
        cache_path = demo.backends.data_dir / CACHE_FILE
        await until(lambda: "Note 904" in subjects(cache_path, "work", "Archive"), "the sync")
        assert notes(app) == []


async def test_an_automatic_sync_says_a_problem_once(demo: DemoMailbox) -> None:
    """A folder that fails each periodic sync is said once, not every few minutes."""
    server = demo.servers["work"]
    for nth in (1, 2, 3):
        server.fail("status", folder="Archive", nth=nth, error=ImapCommandError)
    app = live_app(demo, sync_seconds=0.3)
    async with app.run_test(size=SIZE) as pilot:
        await until(lambda: not server._rules, "three syncs that fail the folder")
        await until(lambda: "sync" not in app.jobs, "the last of them")
        await pilot.pause()
        said = [text for text in notes(app) if "Archive" in text]
        assert said == ["Couldn't sync Work's Archive: injected failure in status"]


async def test_mail_leaving_inbox_brings_a_sweep_soon(demo: DemoMailbox) -> None:
    """When mail leaves INBOX, "only copy" can't be shown until the account is swept again
    (D9, invariant 3), so a sweep follows on its own, and completes."""
    app = live_app(demo)
    async with app.run_test(size=SIZE) as pilot:
        await started(pilot, app)
        cache_path = demo.backends.data_dir / CACHE_FILE
        server = demo.servers["work"]
        sweeps = server.calls.count("status", folder="Archive")  # Only a sweep looks there.
        session = server.connect()
        session.examine("INBOX")
        first = session.search_all_uids()[0]
        session.logout()
        server.expunge("INBOX", [first])
        await until(lambda: server.calls.count("status", folder="Archive") > sweeps, "a sweep")
        await until(lambda: "sync" not in app.jobs, "the sweep's end")
        assert account_row(cache_path, "work")["dirty"] == 0


def remove(demo: DemoMailbox, *account_ids: str) -> list[Account]:
    """Take accounts out of a demo's config file before a run, as ``account remove`` does.

    Returns:
        The accounts, as the file had them.
    """
    backends = demo.backends
    return [
        remove_account(
            account_id,
            backends.config_path,
            lock_dir=backends.data_dir / LOCK_DIR,
            default_vault=backends.default_vault,
            required=True,
        )[0]
        for account_id in account_ids
    ]


async def add(app: MailArchiveApp, account: Account) -> None:
    """Add an account while the app runs, with the job the add-account form's button starts."""
    body = partial(configuring.add, backends=app.backends, new=NewAccount(account, "typed"))
    app.start_job(Job("account", "Adding the account"), body)
    await until(lambda: "account" not in app.jobs, "the add")
    assert [one.id for one in app.config.accounts][-1] == account.id


async def test_an_account_added_while_the_app_runs_is_watched_at_once(demo: DemoMailbox) -> None:
    """An account added in the TUI is watched from then on, not from the next start: mail that
    reaches its INBOX after comes in without a key, long before a periodic sync."""
    (work,) = remove(demo, "work")
    app = live_app(demo)
    async with app.run_test(size=SIZE) as pilot:
        await started(pilot, app)
        await add(app, work)
        demo.servers["work"].add_message("INBOX", note(901))
        cache_path = demo.backends.data_dir / CACHE_FILE
        await until(lambda: "Note 901" in subjects(cache_path, "work", "INBOX"), "the new mail")
        await until(lambda: app.query_one(StatusBar).live == "live", "both accounts watched")


async def test_the_first_account_added_starts_the_periodic_sync(demo: DemoMailbox) -> None:
    """In a run that began with no accounts, the first one added is watched, and synced every
    ``sync_minutes``: mail in a folder no watcher looks at comes in on its own."""
    _, work = remove(demo, "personal", "work")
    app = live_app(demo, sync_seconds=0.3)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)  # Nothing to watch or sync yet.
        await add(app, work)
        demo.servers["work"].add_message("Archive", note(904))
        cache_path = demo.backends.data_dir / CACHE_FILE
        await until(lambda: "Note 904" in subjects(cache_path, "work", "Archive"), "a sync")
        await until(lambda: app.query_one(StatusBar).live == "live", "the account watched")


# --- Flags into the vault's names (#400) ---------------------------------------------------------

#: The demo's Gmail account, and the folder its watcher waits in, of which INBOX is a view (D2).
GMAIL = "personal"
ALL_MAIL = "[Gmail]/All Mail"


def archived(demo: DemoMailbox, account: str, folder: str) -> list[tuple[int, int, str, str]]:
    """The mail of a folder that the demo archived and its server still has, by UID: each copy's
    row in ``vault.db``, its UID, its file's name, and the sha256 recorded of its bytes."""
    with demo.servers[account].connect() as session:
        session.examine(folder)
        held = set(session.search_all_uids())
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        rows = vault_db.execute(
            "SELECT m.id, m.uid, m.file_name, m.sha256 FROM messages m "
            "JOIN folders f ON f.id = m.folder_id "
            "WHERE m.account = ? AND f.name = ? AND m.uid IS NOT NULL ORDER BY m.uid",
            (account, folder),
        ).fetchall()
    return [(row, uid, name, sha256) for row, uid, name, sha256 in rows if uid in held]


def vault_file(demo: DemoMailbox, row: int) -> tuple[str, str]:
    """The name ``vault.db`` records for a vault row's file, and the sha256 of its bytes."""
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        (found,) = vault_db.execute(
            "SELECT file_name, sha256 FROM messages WHERE id = ?", (row,)
        ).fetchall()
    return found


def letters(demo: DemoMailbox, row: int) -> str:
    """The flag letters in the name of a vault row's file (D2)."""
    parsed = parse_file_name(vault_file(demo, row)[0])
    assert parsed is not None
    return parsed.letters


def gmail_copies(demo: DemoMailbox) -> dict[int, int]:
    """The Gmail account's archived mail that its server still has: each copy's row in
    ``vault.db``, by the id of its All Mail row in the header cache, which the list's rows
    carry."""
    copies = {uid: row for row, uid, _, _ in archived(demo, GMAIL, ALL_MAIL)}
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        return {
            listed: copies[uid]
            for listed, uid in cache.execute(
                "SELECT s.id, s.uid FROM server_messages s JOIN folders f ON f.id = s.folder_id "
                "WHERE f.account = ? AND f.name = ? AND s.present = 1",
                (GMAIL, ALL_MAIL),
            )
            if uid in copies
        }


def gmail_uid(demo: DemoMailbox, listed: int) -> int:
    """The UID in All Mail of the message an All Mail row of the header cache stands for."""
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        (uid,) = cache.execute("SELECT uid FROM server_messages WHERE id = ?", (listed,)).fetchone()
    return uid


def gmail_flags(demo: DemoMailbox, listed: int) -> frozenset[str]:
    """The flags on the Gmail account's server of the message an All Mail row of the header
    cache stands for, by the row's id."""
    with demo.servers[GMAIL].connect() as session:
        session.examine(ALL_MAIL)
        (found,) = session.fetch_flags([gmail_uid(demo, listed)])
    return found.flags


def shown_unread(messages: MessageList, listed: int) -> bool:
    """Whether the list shows a server row, by its id, as unread."""
    rows = (messages.row_at(index) for index in range(messages.rows))
    return any(row is not None and row.id == listed and row.unread for row in rows)


def taken(held: ExitStack, demo: DemoMailbox, account: str) -> bool:
    """Take an account's sync lock into a stack, unless a sync holds it now, as a watcher does
    until its renames are done (#400).

    Returns:
        Whether it was taken.
    """
    try:
        held.enter_context(account_lock(demo.backends.data_dir / LOCK_DIR, account))
    except SyncAlreadyRunning:
        return False
    return True


def owed(demo: DemoMailbox) -> list[int]:
    """The header cache rows whose messages' vault files owe a rename for their flags (#420)."""
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        return [row for (row,) in cache.execute("SELECT message FROM owed_renames ORDER BY 1")]


def renames_on_the_ui_thread(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Watch every rename of a vault file for its flags, a write's and a sync's alike, and say
    for each, in order, whether it ran on the UI thread, the test's main one (D6)."""
    on_ui: list[bool] = []
    rename = writes.rename_for_flags

    def renaming(*args: object, **options: object) -> object:
        on_ui.append(threading.current_thread() is threading.main_thread())
        return rename(*args, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(writes, "rename_for_flags", renaming)
    return on_ui


async def test_a_flag_set_behind_the_tuis_back_renames_the_file_once_the_watcher_reads_it(
    demo: DemoMailbox,
) -> None:
    """Flags set on the server behind the TUI's back, as in webmail, on an archived INBOX copy
    the server still has, rename its vault file once the watcher's sync of INBOX has read them,
    with no key pressed and no sweep: the name takes the server's flags, and the bytes, and the
    sha256 vault.db records, stay as they were (D2, #400)."""
    row, uid, name, sha256 = archived(demo, "work", "INBOX")[0]
    server = demo.servers["work"]
    app = live_app(demo)
    async with app.run_test(size=SIZE) as pilot:
        await started(pilot, app)
        sweeps = server.calls.count("status", folder="Archive")  # Only a sweep looks there.
        server.set_flags("INBOX", uid, ["\\Seen", "\\Answered", "\\Flagged"])
        await until(lambda: vault_file(demo, row)[0] != name, "the rename")
        assert server.calls.count("status", folder="Archive") == sweeps
    now, digest = vault_file(demo, row)
    assert now == name.partition(":")[0] + ":2,FRS.eml"  # In Maildir's order.
    assert digest == sha256
    files = demo.vault_root / MAILDIR
    assert [sha256_file(found) for found in files.rglob(now)] == [sha256]
    assert list(files.rglob(name)) == []


async def test_m_into_starred_on_gmail_puts_f_in_the_name_and_u_takes_it_out(
    demo: DemoMailbox,
) -> None:
    """On Gmail, m of an archived message from INBOX into Starred stores its \\Flagged, which
    the move leaves to the next sync (PLAN §5.6): the watcher's sync of All Mail reads it, and
    the vault file's name takes an F, with no sweep; u takes the flag off, and the watcher's
    next sync takes the F out (D2, #400). Another sync holds the account while u runs, so the
    watcher reads the undo's flag once the undo has let the vault go: read while it holds it,
    the rename would be owed, and made as the undo's job ends, as a test below shows (#420)."""
    listed = gmail_copies(demo)
    server = demo.servers[GMAIL]
    app = live_app(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await started(pilot, app)
        await to_folder(pilot, app, GMAIL, "INBOX")
        await pilot.press("l")
        await settle(pilot)
        chosen = await cursor_on(
            pilot, app, lambda r: r.kind == SERVER and r.messages == 1 and r.id in listed
        )
        row = listed[chosen.id]
        assert "F" not in letters(demo, row)
        sweeps = server.calls.count("status", folder="[Gmail]/Trash")  # Only a sweep looks there.
        await m_to(pilot, app, "Starred")
        await until(lambda: "F" in letters(demo, row), "the F in the name")
        with ExitStack() as held:
            await until(partial(taken, held, demo, GMAIL), "the account's lock")
            await pilot.press("u")
            await done(pilot, app)
        await until(lambda: "F" not in letters(demo, row), "the F out of the name")
        assert server.calls.count("status", folder="[Gmail]/Trash") == sweeps


async def test_with_the_read_mark_on_m_into_starred_renames_before_the_next_rows_mark(
    demo: DemoMailbox,
) -> None:
    """With the read mark on, as by default (D21), m of an archived message from INBOX into
    Starred still puts F in its file's name when the next row, unread, which the reader opens
    as the moved one leaves the list, has to be fetched from the server first: its read mark,
    which holds the vault's lock, then comes after the watcher's rename (#400). Here the fetch
    waits until the name has its F and the move has ended, so the order is fixed, not timed.
    The other order, a next row that opens from its vault file at once, whose read mark holds
    the vault as the watcher reads the flag, owes the rename, which the read mark's job makes
    as it ends (#420), as the next test shows. Every other message is read, so that the rows
    opened on the way there set off no read mark."""
    server = demo.servers[GMAIL]
    with server.connect() as session:
        session.examine(ALL_MAIL)
        found = session.fetch_flags(session.search_all_uids())
    for one in found:
        server.set_flags(ALL_MAIL, one.uid, one.flags | {"\\Seen"})
    listed = gmail_copies(demo)
    app = live_app(demo, mark_read=True)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await started(pilot, app)
        await to_folder(pilot, app, GMAIL, "INBOX")
        await pilot.press("l")
        await settle(pilot)
        messages = app.query_one(MessageList)
        pairs = [
            (here, after)
            for index in range(messages.rows - 1)
            if (here := messages.row_at(index)) is not None
            and (after := messages.row_at(index + 1)) is not None
            and here.kind == after.kind == SERVER
            and here.messages == after.messages == 1
            and here.id in listed
            and after.id not in listed  # Not archived: the reader fetches it from the server.
        ]
        assert pairs, "no archived row of INBOX is followed by one only the server has"
        moved, following = pairs[0]
        await cursor_on(pilot, app, lambda r: r.kind == SERVER and r.id == moved.id)
        row = listed[moved.id]
        before = letters(demo, row)
        assert "F" not in before
        # Another client marks the next row unread, so that opening it marks it read again.
        unread = gmail_flags(demo, following.id) - {"\\Seen"}
        server.set_flags(ALL_MAIL, gmail_uid(demo, following.id), unread)
        await until(lambda: shown_unread(messages, following.id), "the next row shown unread")
        await settle(pilot)
        waited = threading.Event()

        def after_the_rename_and_the_move() -> None:  # On the reader's thread (#400).
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if "F" in letters(demo, row) and writing.KIND not in app.jobs:
                    break
                time.sleep(0.01)
            waited.set()

        server.before("fetch_messages", after_the_rename_and_the_move, folder=ALL_MAIL)
        await m_to(pilot, app, "Starred")
        await until(waited.is_set, "the next row's fetch")
        assert messages.current is not None and messages.current.id == following.id
        await until(lambda: "\\Seen" in gmail_flags(demo, following.id), "its read mark")
        await done(pilot, app)
        flags = gmail_flags(demo, moved.id)
        assert "\\Flagged" in flags
        assert letters(demo, row) == flag_letters(flags)  # Named for the server's flags (D2).


async def test_m_into_starred_as_the_next_rows_read_mark_holds_the_vault_renames_at_its_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#417's review case (#420): with the read mark on (D21), m of an archived message from
    INBOX into Starred on Gmail, as the reader opens the next row, archived and unread, from
    its vault file. That row's read mark holds the vault's lock while the watcher's sync of All
    Mail reads the \\Flagged the move left to it, so the watcher's rename is owed, not dropped;
    the read mark's job makes it as it ends, and the file is named for the server's flags,
    \\Flagged included, with no key pressed. The order is held, not timed: the watcher's fetch
    of the change waits until the read mark holds the vault, and the read mark's write waits
    until the rename is owed. No rename runs on the UI thread (D6), and the bytes don't change.
    Every other message is read, so that the rows opened on the way there set off no read
    mark. The demo is the bigger one, whose Gmail INBOX has two archived rows in a row."""
    demo = DemoMailbox(tmp_path / "demo", size=DEMO_SIZE, seed=DEMO_SEED)
    demo.build()
    server = demo.servers[GMAIL]
    with server.connect() as session:
        session.examine(ALL_MAIL)
        found = session.fetch_flags(session.search_all_uids())
    for one in found:
        server.set_flags(ALL_MAIL, one.uid, one.flags | {"\\Seen"})
    listed = gmail_copies(demo)
    on_ui = renames_on_the_ui_thread(monkeypatch)
    app = live_app(demo, mark_read=True)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await started(pilot, app)
        await to_folder(pilot, app, GMAIL, "INBOX")
        await pilot.press("l")
        await settle(pilot)
        messages = app.query_one(MessageList)
        pairs = [
            (here, after)
            for index in range(messages.rows - 1)
            if (here := messages.row_at(index)) is not None
            and (after := messages.row_at(index + 1)) is not None
            and here.kind == after.kind == SERVER
            and here.messages == after.messages == 1
            and here.id in listed
            and after.id in listed  # Archived: the reader opens it from its vault file.
        ]
        assert pairs, "no archived row of INBOX is followed by another"
        moved, following = pairs[0]
        await cursor_on(pilot, app, lambda r: r.kind == SERVER and r.id == moved.id)
        row = listed[moved.id]
        name, sha256 = vault_file(demo, row)
        assert "F" not in letters(demo, row)
        # Another client marks the next row unread, so that opening it marks it read again.
        unread = gmail_flags(demo, following.id) - {"\\Seen"}
        server.set_flags(ALL_MAIL, gmail_uid(demo, following.id), unread)
        await until(lambda: shown_unread(messages, following.id), "the next row shown unread")
        await settle(pilot)
        held = threading.Event()
        as_the_mark_went_on: list[tuple[list[int], str]] = []
        change = writes.change_flags

        def marking(*args: object, **options: object) -> object:  # Under the vault's lock.
            if not held.is_set():
                held.set()
                deadline = time.monotonic() + 30  # At most: it is owed at once, on a free runner.
                while not owed(demo) and time.monotonic() < deadline:
                    time.sleep(0.01)
                as_the_mark_went_on.append((owed(demo), letters(demo, row)))
            return change(*args, **options)  # type: ignore[arg-type]

        def while_the_mark_holds_the_vault() -> None:  # On the watcher's thread.
            held.wait(30)

        monkeypatch.setattr(writes, "change_flags", marking)
        server.before("fetch_changed_since", while_the_mark_holds_the_vault, folder=ALL_MAIL)
        await m_to(pilot, app, "Starred")
        await until(lambda: "\\Seen" in gmail_flags(demo, following.id), "the read mark", 30)
        await done(pilot, app)
        ((owing, letters_then),) = as_the_mark_went_on
        assert owing and "F" not in letters_then  # Owed while the read mark held the vault.
        await until(lambda: "F" in letters(demo, row), "the F in the name")
        flags = gmail_flags(demo, moved.id)
        assert "\\Flagged" in flags
        assert letters(demo, row) == flag_letters(flags)  # Named for the server's flags (D2).
        await until(lambda: owed(demo) == [], "the owed rename let go")  # Just after it.
    now, digest = vault_file(demo, row)
    assert now != name and digest == sha256
    assert [sha256_file(each) for each in (demo.vault_root / MAILDIR).rglob(now)] == [sha256]
    assert on_ui and not any(on_ui)


async def test_while_another_command_holds_the_vault_the_watchers_rename_is_owed_till_a_sync(
    demo: DemoMailbox, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While another command holds the vault's lock, as an archive does for its whole run, the
    watcher's sync of a flag change still ends, and reports it, and the watcher waits in IDLE
    again, with nothing waiting for the lock. The file keeps its name, and the rename is owed,
    as the log says (D2, #400). Once the vault is free, nothing has waited for it, so the name
    stays until a sync finds it free: the watcher's next, of new mail with no flag change,
    makes it, to the flags the cache holds (#420)."""
    row, uid, name, sha256 = archived(demo, "work", "INBOX")[0]
    server = demo.servers["work"]
    on_ui = renames_on_the_ui_thread(monkeypatch)
    app = live_app(demo)
    assert app.live is not None
    synced: list[FolderSynced] = []
    take = app.live.changed

    def changed(event: object) -> None:  # As the app hands the live updates each event.
        if isinstance(event, FolderSynced) and event.account == "work":
            synced.append(event)
        take(event)  # type: ignore[arg-type]

    monkeypatch.setattr(app.live, "changed", changed)
    caplog.set_level(logging.INFO, logger="mail_archive.tui.syncing")
    async with app.run_test(size=SIZE) as pilot:
        await started(pilot, app)
        reported, idles = len(synced), server.calls.count("idle")
        caplog.clear()
        with vault_lock(demo.backends.data_dir / LOCK_DIR, open_vault(demo.vault_root)):
            server.set_flags("INBOX", uid, ["\\Seen", "\\Flagged"])
            await until(lambda: len(synced) > reported, "the watcher's report")
            await until(lambda: server.calls.count("idle") > idles, "the IDLE after it")
            assert [one.changed for one in synced[-1].result.folders] == [1]
            assert vault_file(demo, row)[0] == name
            assert len(owed(demo)) == 1
        logged = [one.getMessage() for one in caplog.records if one.name == syncing.__name__]
        assert logged == [
            "the vault is in use, so renaming work's vault files for their flags waits for the "
            "next sync or job that finds it free"
        ]
        await pilot.pause(0.5)  # Free now, but nothing waited for it, and no sync has run.
        assert vault_file(demo, row)[0] == name
        reported = len(synced)
        server.add_message("INBOX", note(903))
        await until(lambda: len(synced) > reported, "the next folder sync")
        assert [one.changed for one in synced[-1].result.folders] == [0]
        await until(lambda: vault_file(demo, row)[0] != name, "the owed rename")
        await until(lambda: owed(demo) == [], "the owed rename let go")  # Just after it.
    now, digest = vault_file(demo, row)
    assert now == name.partition(":")[0] + ":2,FS.eml"
    assert digest == sha256
    assert on_ui and not any(on_ui)


async def test_a_rename_owed_as_the_app_quits_is_made_by_the_next_run(demo: DemoMailbox) -> None:
    """A rename that another command's hold on the vault turned away, and that is still owed as
    the app quits, waits in the header cache: the next run makes it as it starts, to the flags
    the cache holds, with no key pressed, and the bytes don't change (#420)."""
    row, uid, name, sha256 = archived(demo, "work", "INBOX")[0]
    server = demo.servers["work"]
    with vault_lock(demo.backends.data_dir / LOCK_DIR, open_vault(demo.vault_root)):
        app = live_app(demo)
        async with app.run_test(size=SIZE) as pilot:
            await started(pilot, app)
            server.set_flags("INBOX", uid, ["\\Seen", "\\Answered"])
            await until(lambda: bool(owed(demo)), "the rename owed")
        # The app has quit, with the vault still held, so nothing could make it.
    assert vault_file(demo, row)[0] == name
    assert len(owed(demo)) == 1
    app = live_app(demo)
    async with app.run_test(size=SIZE) as pilot:
        await started(pilot, app)
        await until(lambda: vault_file(demo, row)[0] != name, "the owed rename")
        await until(lambda: owed(demo) == [], "the owed rename let go")  # Just after it.
    now, digest = vault_file(demo, row)
    assert now == name.partition(":")[0] + ":2,RS.eml"
    assert digest == sha256


# --- A refused login (#112) ----------------------------------------------------------------------

#: The password work's server refuses, the one it takes once the user has changed it, and every
#: other account's. None is real.
REFUSED = "refused-" + "Vb3nQ8"  # noqa: S105
CHANGED = "changed-" + "Hd6pX1"  # noqa: S105
TAKEN = "taken-" + "Rm2cW7"  # noqa: S105

#: What the note of work's refused login says.
WORK_REFUSED = (
    "Work: imap.fennick.test:993 refused the login: [AUTHENTICATIONFAILED] Authentication "
    "failed. Syncs on their own won't log in to it until its password changes; ctrl+r tries "
    "again."
)

#: What a server says as it refuses a password, and as it fails a login only for now, as Dovecot
#: does when its check of logins is down (RFC 5530).
AUTHENTICATION_FAILED = "[AUTHENTICATIONFAILED] Authentication failed."
UNAVAILABLE = "[UNAVAILABLE] Temporary authentication failure."

#: What the note of work's server failing its logins only for now says (#154).
WORK_UNAVAILABLE = (
    "Work: the server can't check logins just now: [UNAVAILABLE] Temporary authentication "
    "failure. Syncs on their own go on trying; ctrl+r tries again."
)

#: What reading work's password says while the keychain has none for it, and what the note of
#: work's watcher, waiting for it, says then (#126); and what the status bar says of work
#: meanwhile (#221).
WORK_MISSING = "the keychain has no password for account 'work'"
WORK_NO_PASSWORD = f"Work: no live updates: {WORK_MISSING}"
WORK_WAITING = "Work: no password"


class Logins:
    """The run's reading of passwords and logging in, as a test stands them in, the writes'
    logins too (#238): each account's password is the test's to change, as in the keychain, and
    the servers refuse :data:`REFUSED`, as a provider does once the password was changed
    elsewhere.

    Attributes:
        passwords: Each account's password, by id; :data:`TAKEN` for one not there.
        missing: The accounts whose password can't be had, as when the keychain has none for
            them: reading it raises a ``CredentialError`` (#126).
        refused: The passwords the servers refuse.
        unavailable: The accounts whose server fails every login only for now, whatever the
            password, as when its check of logins is down (RFC 5530's ``[UNAVAILABLE]``).
        unreachable: The accounts whose server can't be reached: every login fails as the IMAP
            adapter's does when it can't connect, before the server has it (#326).
        not_offered: The accounts whose server offers no way to send the login, each with what
            the IMAP adapter raises then, sending nothing (#153, :func:`not_offered`).
        unsendable: The passwords that hold a character mail-archive can't send, each with what
            the IMAP adapter raises for a login with one, sending nothing (#271,
            :func:`unsendable`).
        hold: Called with each login's account once the server has it, before its answer, on
            the login's thread: a test can hold a login there, as a slow server does (#156).
    """

    def __init__(self, demo: DemoMailbox, *, refused: str | None = None) -> None:
        """Stand in for a demo's logins, with one account's password refused, if any.

        Args:
            demo: The demo, whose servers the logins reach.
            refused: The account whose password is :data:`REFUSED`; None for none.
        """
        self.demo = demo
        self.passwords: dict[str, str] = {} if refused is None else {refused: REFUSED}
        self.missing: set[str] = set()
        self.refused = {REFUSED}
        self.unavailable: set[str] = set()
        self.unreachable: set[str] = set()
        self.not_offered: dict[str, ImapLoginNotOffered] = {}
        self.unsendable: dict[str, ImapLoginUnsendable] = {}
        self.hold: Callable[[Account], None] | None = None
        self._lock = threading.Lock()
        # Each login's account and password, and whether it was to change mail.
        self._tried: list[tuple[str, str, bool]] = []
        self._reads: list[str] = []

    def backends(self) -> Backends:
        """The demo's backends, with these logins."""
        return dataclasses.replace(
            self.demo.backends,
            open_session=self.open_session,
            open_writable_session=self.open_writable_session,
            read_password=self.read,
        )

    def read(self, account: Account) -> str:
        """Read an account's password, as from the keychain, counting the reads (#152), or say
        that the keychain has none for it (#126)."""
        with self._lock:
            self._reads.append(account.id)
        if account.id in self.missing:
            raise CredentialError(f"the keychain has no password for account {account.id!r}")
        return self.passwords.get(account.id, TAKEN)

    def reads(self, account: str) -> int:
        """How many times an account's password has been read."""
        with self._lock:
            return self._reads.count(account)

    def open_session(self, account: Account, *, password: str | None = None) -> ImapSession:
        """Log in with a password, the account's own by default, or refuse it."""
        self._log_in(account, password, writable=False)
        return self.demo.servers[account.id].connect()

    def open_writable_session(self, account: Account, *, password: str) -> WritableSession:
        """Log in to change mail with the password given, as :meth:`open_session` logs in, or
        refuse it (#238): never the account's own, which it has no way to read (#320)."""
        self._log_in(account, password, writable=True)
        return self.demo.servers[account.id].connect_writable()

    def _log_in(self, account: Account, password: str | None, *, writable: bool) -> None:
        """Count a login, hold it if the test says so, then let it through, or refuse it as the
        server would, fail it only for now (#154), or as the IMAP adapter does a login it can't
        send (#153, #271); or, before any of that, fail it as the adapter does one whose server
        it can't reach, which isn't counted (#326)."""
        password = self.read(account) if password is None else password
        where = f"{account.host}:{account.port}"
        if account.id in self.unreachable:  # As the adapter words a connection it can't make.
            raise ImapConnectionError(f"couldn't connect to {where}: it timed out")
        with self._lock:
            self._tried.append((account.id, password, writable))
        if self.hold is not None:
            self.hold(account)
        unsendable = self.unsendable.get(password)
        if unsendable is not None:  # As the adapter raises it, before what the server offers.
            raise ImapLoginUnsendable(str(unsendable))
        not_offered = self.not_offered.get(account.id)
        if not_offered is not None:  # Each login's own, as the adapter raises it (#153).
            raise ImapLoginNotOffered(str(not_offered), needs=not_offered.needs)
        if account.id in self.unavailable:  # As the adapter words any login a server fails.
            raise ImapLoginError(f"{where} refused the login: {UNAVAILABLE}")
        if password in self.refused:
            raise ImapLoginError(f"{where} refused the login: {AUTHENTICATION_FAILED}")

    def tried(self, account: str) -> list[str]:
        """The passwords each login to an account was tried with, oldest first: a write's
        too."""
        with self._lock:
            return [password for one, password, _ in self._tried if one == account]

    def writes(self, account: str) -> list[str]:
        """The passwords each login to change an account's mail was tried with, oldest first
        (#238)."""
        with self._lock:
            return [password for one, password, write in self._tried if one == account and write]


def refusals(app: MailArchiveApp) -> list[str]:
    """What the notifications have said of refused logins."""
    return [text for text in notes(app) if "refused the login" in text]


async def refused(app: MailArchiveApp) -> StatusBar:
    """Wait until the status bar says work's login was refused, and the first sync has ended.

    Returns:
        The status bar.
    """
    status = app.query_one(StatusBar)
    await until(lambda: status.live == "Work: login refused", "work's refusal in the status bar")
    await until(lambda: "sync" not in app.jobs, "the first sync")
    return status


async def test_after_a_refused_login_no_automatic_sync_logs_in_again(demo: DemoMailbox) -> None:
    """Once work's server refuses its login, no automatic sync logs in to it again, period after
    period, while personal syncs as before; the refusal is said once, saying that ctrl+r tries
    again (#112)."""
    logins = Logins(demo, refused="work")
    app = live_app(demo, sync_seconds=0.3, backends=logins.backends())
    async with app.run_test(size=SIZE) as pilot:
        await refused(app)
        personal = demo.servers["personal"]
        trash = "[Gmail]/Trash"  # Only a sweep looks there.
        sweeps = personal.calls.count("status", folder=trash)
        await until(
            lambda: personal.calls.count("status", folder=trash) >= sweeps + 3,
            "three periodic syncs of personal",
        )
        await until(lambda: "sync" not in app.jobs, "the last of them")
        await pilot.pause()
        assert logins.tried("work") == [REFUSED]
        assert app.query_one(StatusBar).live == "Work: login refused"
        assert refusals(app) == [WORK_REFUSED]


async def test_a_login_failed_only_for_now_is_tried_again_on_its_own(demo: DemoMailbox) -> None:
    """A server that fails work's logins only for now, saying [UNAVAILABLE] as its check of
    logins is down, hasn't refused them: work's watcher logs in again on its own, with no sync,
    and meanwhile the status bar says work's server can't check logins just now, the key hints
    beside it at 120 columns. One notification says so, however many logins fail in a row, and
    none says a login was refused; once the watcher's own login works, work is watched again,
    with no sync between, nor a key (#112, #154, #326)."""
    logins = Logins(demo)
    logins.unavailable.add("work")
    app = live_app(demo, backends=logins.backends())  # No periodic sync while the test runs.
    assert app.live is not None
    live = app.live
    live.unavailable_backoff, live.max_backoff = 0.05, 0.2
    async with app.run_test(size=SIZE) as pilot:
        status = app.query_one(StatusBar)
        await until(lambda: status.live == "Work: logins down", "work's note in the status bar")
        await until(lambda: "sync" not in app.jobs, "the first sync")
        tried = len(logins.tried("work"))
        await until(lambda: len(logins.tried("work")) >= tried + 3, "the watcher's own tries")
        assert "sync" not in app.jobs and isinstance(live._states.get("work"), LoginsDown)
        await settle(pilot)
        assert status.live == "Work: logins down" and status.live_warning
        assert shown(app, "Work: logins down") == 1 and shown(app, "q quit") == 1
        assert "work" not in app.logins.refused
        logins.unavailable.clear()  # The server checks logins again.
        await until(lambda: status.live == "live", "work watched again")
        await pilot.pause()
        assert "sync" not in app.jobs and isinstance(live._states.get("work"), Watching)
        # Only a sweep looks at Archive: none has logged in to work since the first failed.
        assert demo.servers["work"].calls.count("status", folder="Archive") == 0
        assert [text for text in notes(app) if "Work" in text] == [WORK_UNAVAILABLE]
        assert refusals(app) == []


async def test_a_try_that_cant_reach_the_server_during_a_spell_shows_the_account_offline(
    demo: DemoMailbox,
) -> None:
    """While work's server can't check logins just now, a try of work's watcher that can't reach
    the server has the status bar say work is offline, beside the key hints, rather than nothing;
    once the server can be reached, and checks logins, the watcher's own login works, and work
    is watched again (#326)."""
    logins = Logins(demo)
    logins.unavailable.add("work")
    app = live_app(demo, backends=logins.backends())
    assert app.live is not None
    live = app.live
    live.unavailable_backoff, live.max_backoff = 0.05, 0.2
    async with app.run_test(size=SIZE) as pilot:
        status = app.query_one(StatusBar)
        await until(lambda: status.live == "Work: logins down", "work's note in the status bar")
        await until(lambda: "sync" not in app.jobs, "the first sync")
        logins.unreachable.add("work")  # The watcher's next try can't reach the server.
        await until(lambda: isinstance(live._states.get("work"), Offline), "work's watcher offline")
        await settle(pilot)
        assert status.live == "Work offline" and status.live_warning
        assert shown(app, "Work offline") == 1 and shown(app, "q quit") == 1
        logins.unreachable.clear()
        logins.unavailable.clear()
        await until(lambda: status.live == "live", "work watched again")
        assert "sync" not in app.jobs and refusals(app) == []


async def test_the_note_of_a_server_that_cant_check_logins_goes_as_a_login_works(
    demo: DemoMailbox,
) -> None:
    """Once work's server checks logins again, the status bar's note of it goes as soon as the
    next sync's login works, while that sync still has work's connection, before the watcher
    has it back; then work is watched again, and nothing more is said of it (#154)."""
    logins = Logins(demo)
    logins.unavailable.add("work")
    app = live_app(demo, backends=logins.backends())
    async with app.run_test(size=SIZE) as pilot:
        assert app.live is not None
        live, status = app.live, app.query_one(StatusBar)
        await until(lambda: status.live == "Work: logins down", "work's note in the status bar")
        await until(lambda: "sync" not in app.jobs, "the first sync")
        reached, going = threading.Event(), threading.Event()

        def hold() -> None:
            reached.set()
            assert going.wait(30), "the test never let the sync go"

        demo.servers["work"].before("status", hold)  # The sync's first STATUS, once logged in.
        logins.unavailable.clear()  # The server checks logins again.
        live.sync_all()  # What the periodic sync's timer runs, every sync_minutes.
        try:
            await until(reached.is_set, "work's sync, logged in")
            await until(lambda: status.live != "Work: logins down", "work's note gone")
            assert status.live is None  # Not live yet: the sync has work's connection.
        finally:
            going.set()
        await until(lambda: status.live == "live", "work watched again")
        await until(lambda: "sync" not in app.jobs, "the sync")
        await pilot.pause()
        assert [text for text in notes(app) if "Work" in text] == [WORK_UNAVAILABLE]


async def test_a_refused_login_reads_as_refused_and_takes_the_status_bar_first(
    demo: DemoMailbox,
) -> None:
    """While personal's login is refused, the status bar names it rather than work, whose
    server can't check logins just now, and whose note says so once. Once personal's password
    changes and a sync logs in with it, the status bar names work's server; once that server
    checks logins again and refuses work's password, that note goes, and work reads as refused,
    in the status bar and in the refusal's own notification (#154)."""
    logins, clock = Logins(demo, refused="personal"), Clock()
    logins.passwords["work"] = REFUSED  # Which work's server can't check yet.
    logins.unavailable.add("work")
    app = live_app(demo, backends=logins.backends())
    app.logins.refused.clock = clock
    async with app.run_test(size=SIZE) as pilot:
        assert app.live is not None
        live, status = app.live, app.query_one(StatusBar)
        await until(lambda: status.live == "Personal: login refused", "personal's refusal")
        await until(lambda: "sync" not in app.jobs, "the first sync")
        await until(lambda: WORK_UNAVAILABLE in notes(app), "the note of work's server")
        await pilot.pause()
        assert status.live == "Personal: login refused"
        logins.passwords["personal"] = CHANGED
        clock.advance(REREAD_AFTER)  # Past the wait since its last read (#152).
        live.sync_all()  # What the periodic sync's timer runs, every sync_minutes.
        await until(lambda: status.live == "Work: logins down", "work's server named")
        await until(lambda: "sync" not in app.jobs, "the sync")
        logins.unavailable.clear()  # Work's server checks logins again, and refuses its password.
        live.sync_all()
        await until(lambda: status.live == "Work: login refused", "work refused")
        await until(lambda: "sync" not in app.jobs, "the sync")
        await pilot.pause()
        assert [text for text in notes(app) if "Work" in text] == [WORK_UNAVAILABLE, WORK_REFUSED]


async def test_ctrl_r_alone_says_its_login_failed_only_for_now(demo: DemoMailbox) -> None:
    """ctrl+r's sync says that work's server failed its login only for now, as it says any
    error, and the live updates don't say it again: one notification for the key (#154)."""
    logins = Logins(demo, refused="work")
    app = live_app(demo, backends=logins.backends())
    async with app.run_test(size=SIZE) as pilot:
        status = await refused(app)
        logins.unavailable.add("work")  # The server can't check logins now.
        await pilot.press("ctrl+r")  # Which tries work's refused login again.
        await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
        await pilot.pause()
        said = f"Couldn't sync Work: imap.fennick.test:993 refused the login: {UNAVAILABLE}"
        assert [text for text in notes(app) if "Work" in text] == [WORK_REFUSED, said]
        assert logins.tried("work") == [REFUSED, REFUSED]
        assert status.live == "Work: login refused"


async def test_ctrl_r_tries_a_refused_login_again(demo: DemoMailbox) -> None:
    """While work is passed over, the status bar names it, and the key hints still fit at 120
    columns. ctrl+r logs in to it again: refused, it stays passed over, and is said again;
    taken, as once the provider lets the account in, the refusal ends, and work is watched
    again on the connection ctrl+r's sync made: new mail comes in without a key (#112)."""
    logins = Logins(demo, refused="work")
    app = live_app(demo, backends=logins.backends())
    async with app.run_test(size=SIZE) as pilot:
        status = await refused(app)
        await settle(pilot)
        assert status.live_warning
        assert shown(app, "Work: login refused") == 1 and shown(app, "q quit") == 1
        await pilot.press("ctrl+r")
        await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
        await pilot.pause()
        assert logins.tried("work") == [REFUSED, REFUSED]
        assert status.live == "Work: login refused"
        assert refusals(app) == [WORK_REFUSED, WORK_REFUSED]
        logins.refused.clear()
        await pilot.press("ctrl+r")
        await until(lambda: status.live == "live", "work watched again")
        demo.servers["work"].add_message("INBOX", note(905))
        cache_path = demo.backends.data_dir / CACHE_FILE
        await until(lambda: "Note 905" in subjects(cache_path, "work", "INBOX"), "work's new mail")
        assert logins.tried("work") == [REFUSED, REFUSED, REFUSED]
        assert len(refusals(app)) == 2


async def test_ctrl_r_reads_a_refused_password_again_while_its_last_read_stands(
    demo: DemoMailbox,
) -> None:
    """While the last read of work's refused password stands, an automatic sync passes work
    over without reading it, but ctrl+r reads it again and tries the login: refused once more,
    it is said again (#152)."""
    logins, clock = Logins(demo, refused="work"), Clock()
    app = live_app(demo, backends=logins.backends())
    app.logins.refused.clock = clock
    async with app.run_test(size=SIZE) as pilot:
        await refused(app)
        reads = logins.reads("work")
        assert app.start_sync(app.config.accounts, automatic=True)  # As every sync_minutes.
        await until(lambda: "sync" not in app.jobs, "the automatic sync")
        assert logins.reads("work") == reads and logins.tried("work") == [REFUSED]
        await pilot.press("ctrl+r")
        await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
        await pilot.pause()
        assert logins.reads("work") == reads + 1
        assert logins.tried("work") == [REFUSED, REFUSED]
        assert refusals(app) == [WORK_REFUSED, WORK_REFUSED]


async def test_an_account_added_again_has_its_password_read_at_once(demo: DemoMailbox) -> None:
    """Adding an account reads the config again, which can change where a password comes from,
    as adding work again does, once another terminal has removed it: so work's next login reads
    its password at once, though the wait since its last read isn't over, and tries the one the
    keychain has now (#152)."""
    logins, clock = Logins(demo, refused="work"), Clock()
    app = live_app(demo, backends=logins.backends())
    app.logins.refused.clock = clock
    async with app.run_test(size=SIZE):
        status = await refused(app)
        logins.passwords["work"] = CHANGED  # Changed outside, within the last read's wait.
        assert app.start_sync(app.config.accounts, automatic=True)
        await until(lambda: "sync" not in app.jobs, "the automatic sync")
        assert logins.tried("work") == [REFUSED]  # Passed over, from the last read.
        (work,) = remove(demo, "work")  # As account remove does, in another terminal.
        await add(app, work)
        assert app.start_sync(app.config.accounts, automatic=True)
        await until(lambda: status.live == "live", "work watched again")
        assert logins.tried("work") == [REFUSED, CHANGED] and "work" not in app.logins.refused


@pytest.mark.parametrize(
    ("name", "why", "said"),
    [
        ("Forward Email", "refused", "Forward Ema…: login refused"),  # The preset's, a cell long.
        ("メールのアーカイブ", "refused", "メールのア …: login refused"),  # 2 cells each; a space.
        ("Forward Email", "missing", "Forward Email: no password"),  # It just fits (#221).
        ("メールのアーカイブ", "missing", "メールのアー …: no password"),
        # Controls go, a line break is a space, and what looks like markup is drawn as it is.
        (f"Fo{chr(0x1B)}rw{chr(0x202E)}ard [b]\nX", "missing", "Forward [b] X: no password"),
    ],
)
async def test_a_long_names_note_leaves_the_key_hints_their_room(
    demo: DemoMailbox, name: str, why: str, said: str
) -> None:
    """However long the name of an account whose login was refused (#112), or whose watcher
    waits for its password (#221), the status bar's note of it shortens the name, counting the
    cells each character takes, so that the key hints still fit at 120 columns. The name is
    drawn as one line of plain text, as a config file edited by hand can hold anything (D20)."""
    backends = demo.backends
    account = make_account(
        {"id": "forward", "name": name, "email": "me@forward.test", "host": "imap.forward.test"}
    )
    add_account(account, backends.config_path, default_vault=backends.default_vault, required=True)
    demo.servers[account.id] = FakeImapServer()
    logins = Logins(demo, refused="forward" if why == "refused" else None)
    if why == "missing":
        logins.missing.add("forward")
    ending = ": login refused" if why == "refused" else ": no password"
    app = live_app(demo, backends=logins.backends())
    async with app.run_test(size=SIZE) as pilot:
        status = app.query_one(StatusBar)
        await until(lambda: (status.live or "").endswith(ending), "forward's note shown")
        await until(lambda: "sync" not in app.jobs, "the first sync")
        await settle(pilot)
        assert shown(app, "q quit") == 1, f"no key hints beside {status.live!r}"
        assert status.live == said and shown(app, said) == 1


async def test_a_changed_password_is_tried_and_neither_reaches_the_log(
    demo: DemoMailbox, caplog: pytest.LogCaptureFixture
) -> None:
    """Once work's password changes, the first periodic sync once the wait since the last read
    is over logs in with the new one, which the server takes, and work is watched again; no log
    record holds either password, or a digest of either, keyed or not (D16, #152)."""
    caplog.set_level(logging.DEBUG)
    logins, clock = Logins(demo, refused="work"), Clock()
    app = live_app(demo, sync_seconds=0.3, backends=logins.backends())
    app.logins.refused.clock = clock
    async with app.run_test(size=SIZE):
        status = await refused(app)
        logins.passwords["work"] = CHANGED
        clock.advance(REREAD_AFTER)
        await until(lambda: status.live == "live", "work watched again")
        assert logins.tried("work") == [REFUSED, CHANGED]
    shown = candidates(app.logins.refused, REFUSED) + candidates(app.logins.refused, CHANGED)
    assert caplog.records
    for record in caplog.records:
        logged = f"{record.getMessage()} {record.args!r} {record.exc_text}"
        assert not [text for text in shown if text in logged], record.getMessage()


# --- A login mail-archive can't send (#153) ------------------------------------------------------

#: What work's server announces before login, as the scripted server does but for this: no
#: AUTH=PLAIN, which a password outside ASCII needs; or no AUTH=PLAIN and LOGINDISABLED, so that
#: no password can go at all.
NO_AUTH_PLAIN = CAPABILITIES.replace(" AUTH=PLAIN", "")
LOGIN_DISABLED = CAPABILITIES.replace(" AUTH=PLAIN", " LOGINDISABLED")

#: What the note of a login mail-archive can't send says after why, and what the reader and the
#: archive say of work then.
NOT_OFFERED_THEN = (
    "The server's configuration is in the way, not a wrong password: it would have to offer "
    "AUTH=PLAIN. Syncs on their own pass it over; ctrl+r tries again."
)
WORK_NOT_OFFERED = (
    "the server's configuration keeps mail-archive from logging in to Work, as it doesn't offer "
    "AUTH=PLAIN; ctrl+r tries again"
)

#: The subject of the message in personal's INBOX that the snapshots show, from the vault.
DELIVERY = "Your delivery could not be completed"


def not_offered(
    monkeypatch: pytest.MonkeyPatch, account: Account, capabilities: str, password: str
) -> ImapLoginNotOffered:
    """What the IMAP adapter raises as it logs in to an account's server, scripted to announce
    what the test says, with a password: so that the test's logins fail as the adapter's would
    with such a server, sending nothing (tests/core/test_imap_adapter.py pins the rest).

    Returns:
        The error, which says what the server would have to offer.
    """
    script = ScriptedServer(capabilities=capabilities)
    with monkeypatch.context() as patched:
        patched.setattr(socket, "create_connection", script.accept)
        client = GuardedIMAPClient(account.host, account.port, ssl=False)
    sent, where = bytes(script.received), f"{account.host}:{account.port}"
    with pytest.raises(ImapLoginNotOffered) as error:
        _log_in(client, PasswordLogin(account.username, password), where)
    assert bytes(script.received) == sent, "the login reached the server"
    return error.value


#: Passwords that mail-archive can't send, by what they hold: a control character, which LOGIN
#: can't send safely; and a NUL beside characters outside ASCII, which need AUTHENTICATE PLAIN,
#: whose message a NUL would end (#271). Neither is real.
UNSENDABLE_PASSWORDS = {
    "control-character": "correct" + "\x01horse",
    "NUL": "córrect" + "\x00hörse",
}


def unsendable(
    monkeypatch: pytest.MonkeyPatch, account: Account, password: str
) -> ImapLoginUnsendable:
    """What the IMAP adapter raises as it logs in to an account's server, scripted as the tests'
    servers are, with a password it can't send: so that the test's logins fail as the adapter's
    would, sending nothing (tests/core/test_imap_adapter.py pins the rest, #271).

    Returns:
        The error, which says what kind of character the password holds, and nothing else of it.
    """
    script = ScriptedServer()
    with monkeypatch.context() as patched:
        patched.setattr(socket, "create_connection", script.accept)
        client = GuardedIMAPClient(account.host, account.port, ssl=False)
    sent, where = bytes(script.received), f"{account.host}:{account.port}"
    with pytest.raises(ImapLoginUnsendable) as error:
        _log_in(client, PasswordLogin(account.username, password), where)
    assert bytes(script.received) == sent, "the login reached the server"
    return error.value


def account_of(app: MailArchiveApp, account: str) -> Account:
    """An account of the app's config, by id."""
    (found,) = [one for one in app.config.accounts if one.id == account]
    return found


def cant_send(app: MailArchiveApp) -> list[str]:
    """What the notifications have said of logins mail-archive can't send."""
    return [text for text in notes(app) if "configuration is in the way" in text]


@pytest.mark.parametrize(
    ("capabilities", "password"),
    [(NO_AUTH_PLAIN, NON_ASCII_PASSWORD), (LOGIN_DISABLED, PASSWORD)],
    ids=["no AUTH=PLAIN", "LOGINDISABLED"],
)
async def test_a_login_mail_archive_cant_send_is_said_to_be_the_servers_configuration(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch, capabilities: str, password: str
) -> None:
    """A server that doesn't offer AUTH=PLAIN, which work's password outside ASCII needs, and
    one that disables LOGIN without it, get nothing of work's login. The note says so once: the
    server's configuration is in the way, not a wrong password, what it would have to offer, and
    that ctrl+r tries again; never that a changed password mends it. The status bar says work
    can't be logged in to, the key hints beside it at 120 columns; what the reader and the
    archive say of work names the server's configuration too; and the syncs on their own don't
    try the login again (#153)."""
    logins = Logins(demo)
    logins.passwords["work"] = password
    app = live_app(demo, backends=logins.backends())
    error = not_offered(monkeypatch, account_of(app, "work"), capabilities, password)
    logins.not_offered["work"] = error
    async with app.run_test(size=SIZE) as pilot:
        status = app.query_one(StatusBar)
        await until(lambda: status.live == "Work: can't log in", "work's note in the status bar")
        await until(lambda: "sync" not in app.jobs, "the first sync")
        for _ in range(2):
            assert app.start_sync(app.config.accounts, automatic=True)  # As every sync_minutes.
            await until(lambda: "sync" not in app.jobs, "an automatic sync")
        await settle(pilot)
        assert logins.tried("work") == [password]
        assert cant_send(app) == [f"Work: {error}. {NOT_OFFERED_THEN}"]
        assert refusals(app) == [] and not [one for one in notes(app) if "password changes" in one]
        assert status.live_warning
        assert shown(app, "Work: can't log in") == 1 and shown(app, "q quit") == 1
        assert app.logins.problem("work") == WORK_NOT_OFFERED


async def test_ctrl_r_tries_a_login_mail_archive_couldnt_send_again(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ctrl+r tries work's login again, though mail-archive couldn't send it, since a server's
    configuration can change: while the server still offers no way to send it, nothing goes,
    and the note says so again; once the server offers AUTH=PLAIN, the login goes, the status
    bar's note ends, and work is watched again on the connection ctrl+r's sync made: its new
    mail comes in without a key (#153)."""
    logins = Logins(demo)
    logins.passwords["work"] = PASSWORD
    app = live_app(demo, backends=logins.backends())
    error = not_offered(monkeypatch, account_of(app, "work"), LOGIN_DISABLED, PASSWORD)
    logins.not_offered["work"] = error
    said = f"Work: {error}. {NOT_OFFERED_THEN}"
    async with app.run_test(size=SIZE) as pilot:
        status = app.query_one(StatusBar)
        await until(lambda: status.live == "Work: can't log in", "work's note in the status bar")
        await until(lambda: "sync" not in app.jobs, "the first sync")
        await pilot.press("ctrl+r")
        await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
        await pilot.pause()
        assert logins.tried("work") == [PASSWORD, PASSWORD]
        assert status.live == "Work: can't log in" and cant_send(app) == [said, said]
        del logins.not_offered["work"]  # As once the server offers AUTH=PLAIN.
        await pilot.press("ctrl+r")
        await until(lambda: status.live == "live", "work watched again")
        demo.servers["work"].add_message("INBOX", note(909))
        cache_path = demo.backends.data_dir / CACHE_FILE
        await until(lambda: "Note 909" in subjects(cache_path, "work", "INBOX"), "work's new mail")
        assert logins.tried("work") == [PASSWORD, PASSWORD, PASSWORD]
        assert app.logins.refused.needs("work") is None and cant_send(app) == [said, said]


async def test_the_status_bar_tells_a_login_mail_archive_cant_send_from_a_refused_one(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With work's login one mail-archive can't send, and personal's refused by its server, the
    status bar says the two accounts can't be logged in to, which is true of both, rather than
    that both were refused; once work's server offers AUTH=PLAIN and ctrl+r logs in to work, it
    names personal alone, as refused (#153)."""
    logins = Logins(demo, refused="personal")
    logins.passwords["work"] = PASSWORD
    app = live_app(demo, backends=logins.backends())
    work = account_of(app, "work")
    logins.not_offered["work"] = not_offered(monkeypatch, work, LOGIN_DISABLED, PASSWORD)
    async with app.run_test(size=SIZE) as pilot:
        status = app.query_one(StatusBar)
        await until(lambda: status.live == "2 accounts: can't log in", "both accounts' note")
        await until(lambda: "sync" not in app.jobs, "the first sync")
        del logins.not_offered["work"]  # As once work's server offers AUTH=PLAIN.
        await pilot.press("ctrl+r")
        await until(lambda: status.live == "Personal: login refused", "personal's note alone")
        await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
        assert app.logins.refused.needs("personal") is None


@pytest.mark.parametrize("whose", ["mail-archive", "server", *UNSENDABLE_PASSWORDS])
def test_a_snapshot_of_each_kind_of_refusal(
    demo: DemoMailbox,
    monkeypatch: pytest.MonkeyPatch,
    snap_compare: Callable[..., bool],
    whose: str,
) -> None:
    """Snapshots: work's login one mail-archive can't send, as its server disables LOGIN without
    AUTH=PLAIN (#153), or as its password holds a control character, or a NUL (#271); and one
    its server refused. Each shows in the status bar's note, beside the key hints, and in the
    notification."""
    logins = Logins(demo, refused="work" if whose == "server" else None)
    app = live_app(demo, backends=logins.backends())
    said = "Work: login refused"
    if whose == "mail-archive":
        logins.passwords["work"] = PASSWORD
        work = account_of(app, "work")
        logins.not_offered["work"] = not_offered(monkeypatch, work, LOGIN_DISABLED, PASSWORD)
        said = "Work: can't log in"
    elif whose in UNSENDABLE_PASSWORDS:  # Mail-archive's own refusal too, of what it holds.
        password = logins.passwords["work"] = UNSENDABLE_PASSWORDS[whose]
        logins.unsendable[password] = unsendable(monkeypatch, account_of(app, "work"), password)
        said = "Work: can't log in"
    # The note shows however slowly the run gets to the snapshot; how long isn't drawn.
    monkeypatch.setattr("mail_archive.tui.live.REFUSED_TIMEOUT", 600.0)

    async def shown_refused(pilot: Pilot[None]) -> None:
        await noted(pilot, app, said)

    assert snap_compare(app, terminal_size=SIZE, run_before=shown_refused)


def test_a_snapshot_of_a_server_that_cant_check_logins(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch, snap_compare: Callable[..., bool]
) -> None:
    """Snapshot: work's server fails its logins only for now. The status bar's note says so,
    beside the key hints, and the notification quotes the server (#154)."""
    logins = Logins(demo)
    logins.unavailable.add("work")
    app = live_app(demo, backends=logins.backends())
    # The note shows however slowly the run gets to the snapshot; how long isn't drawn.
    monkeypatch.setattr("mail_archive.tui.live.REFUSED_TIMEOUT", 600.0)

    async def shown_unavailable(pilot: Pilot[None]) -> None:
        await noted(pilot, app, "Work: logins down")

    assert snap_compare(app, terminal_size=SIZE, run_before=shown_unavailable)


async def noted(pilot: Pilot[None], app: MailArchiveApp, said: str) -> None:
    """Wait until the status bar says what a snapshot shows of work, the first sync has ended
    and personal is watched; then put the cursor on a message in the vault, read offline.

    Args:
        pilot: The app's pilot.
        app: The app.
        said: What the status bar says of work.
    """
    assert app.live is not None
    live, status = app.live, app.query_one(StatusBar)
    await until(lambda: status.live == said, "work's note in the status bar")
    await until(lambda: "sync" not in app.jobs, "the first sync")
    await until(lambda: isinstance(live._states.get("personal"), Watching), "personal's sync")
    await settle(pilot)
    # The mail those syncs bring in can reach the list before it is first read, or after, which
    # leaves the cursor on another row: so it goes to one in the vault, read offline.
    messages = app.query_one(MessageList)
    (delivery,) = [
        index
        for index in range(messages.rows)
        if (row := messages.row_at(index)) is not None and row.subject == DELIVERY
    ]
    messages.move_to(delivery)
    await settle(pilot)


# --- A password that can't be had (#126) ---------------------------------------------------------


def no_live_updates(app: MailArchiveApp) -> list[str]:
    """What the notifications have said of accounts without live updates."""
    return [text for text in notes(app) if "no live updates" in text]


@pytest.mark.parametrize("how", ["periodic", "ctrl+r"])
async def test_once_a_missing_password_is_back_a_syncs_login_watches_the_account_again(
    demo: DemoMailbox, how: str
) -> None:
    """With work's password missing as the TUI starts, its watcher says so once, and waits,
    reading the password no more on its own (#126), while the status bar names work (#221).
    Once the password is back, the first sync whose login works, the periodic one once the last
    failed read's half-minute is over (#236), or ctrl+r's, lends the watcher its connection:
    work is watched again with no second login, the status bar says live, and its new mail comes
    in without a key."""
    logins = Logins(demo)
    logins.missing.add("work")
    app = live_app(demo, backends=logins.backends())
    app.logins.refused.clock = clock = Clock()
    async with app.run_test(size=SIZE) as pilot:
        assert app.live is not None
        live, status = app.live, app.query_one(StatusBar)
        await until(lambda: no_live_updates(app) == [WORK_NO_PASSWORD], "the note of work")
        await until(lambda: "sync" not in app.jobs, "the first sync")
        reads = logins.reads("work")
        await pilot.pause(2 * live.first_backoff)  # A watcher that tried again would have read.
        assert logins.reads("work") == reads and logins.tried("work") == []
        assert [thread.is_alive() for thread in live.threads()] == [True, True]
        assert status.live == WORK_WAITING and status.live_warning
        logins.missing.clear()  # As once the keychain is unlocked.
        if how == "periodic":
            clock.advance(REREAD_AFTER)  # A minute apart at the least: past the last read's wait.
            live.sync_all()  # What the periodic sync's timer runs, every sync_minutes.
        else:
            await pilot.press("ctrl+r")
        await until(lambda: status.live == "live", "work watched again")
        assert logins.tried("work") == [TAKEN]
        await until(lambda: "sync" not in app.jobs, "the sync")
        demo.servers["work"].add_message("INBOX", note(906))  # No sync runs now: only IDLE.
        cache_path = demo.backends.data_dir / CACHE_FILE
        await until(lambda: "Note 906" in subjects(cache_path, "work", "INBOX"), "work's new mail")
        await pilot.pause()
        assert logins.tried("work") == [TAKEN]
        assert no_live_updates(app) == [WORK_NO_PASSWORD]


async def test_an_account_added_again_has_a_password_that_couldnt_be_had_read_at_once(
    demo: DemoMailbox,
) -> None:
    """While work's password can't be had, an automatic sync in the half-minute after a read
    that failed raises that read's error again, reading nothing (#236). Adding work again, as
    the keychain's error says to, reads the config again, which can change where a password
    comes from: so work's next login reads it at once, though the wait isn't over, and works,
    and work is watched again."""
    logins, clock = Logins(demo), Clock()
    logins.missing.add("work")
    app = live_app(demo, backends=logins.backends())
    app.logins.refused.clock = clock
    async with app.run_test(size=SIZE):
        status = app.query_one(StatusBar)
        await until(lambda: no_live_updates(app) == [WORK_NO_PASSWORD], "the note of work")
        await until(lambda: "sync" not in app.jobs, "the first sync")
        reads = logins.reads("work")
        assert app.start_sync(app.config.accounts, automatic=True)  # As every sync_minutes.
        await until(lambda: "sync" not in app.jobs, "the automatic sync")
        assert logins.reads("work") == reads and logins.tried("work") == []
        logins.missing.clear()  # Stored again, as adding the account does:
        (work,) = remove(demo, "work")  # account remove, in another terminal, then add.
        await add(app, work)
        assert app.start_sync(app.config.accounts, automatic=True)
        await until(lambda: status.live == "live", "work watched again")
        assert logins.reads("work") == reads + 1 and logins.tried("work") == [TAKEN]


async def test_an_account_waiting_for_its_password_is_named_after_a_refused_one(
    demo: DemoMailbox,
) -> None:
    """While personal's login is refused and work's password can't be had, the status bar names
    personal: only the user can mend either, and a refusal comes first. Once a sync logs in with
    personal's changed password, it names work, beside the key hints at 120 columns, and goes on
    naming work, not personal, once personal is offline (#221)."""
    logins, clock = Logins(demo, refused="personal"), Clock()
    logins.missing.add("work")
    app = live_app(demo, backends=logins.backends())
    assert app.live is not None
    live = app.live
    live.first_backoff = 60.0  # Personal, once dropped, stays offline while the test looks.
    app.logins.refused.clock = clock
    async with app.run_test(size=SIZE) as pilot:
        status = app.query_one(StatusBar)
        await until(lambda: status.live == "Personal: login refused", "personal's refusal")
        await until(lambda: isinstance(live._states.get("work"), NoPassword), "work's wait")
        await until(lambda: "sync" not in app.jobs, "the first sync")
        await pilot.pause()
        assert status.live == "Personal: login refused"
        logins.passwords["personal"] = CHANGED
        clock.advance(REREAD_AFTER)  # Past the wait since its last read (#152).
        live.sync_all()  # What the periodic sync's timer runs, every sync_minutes.
        await until(lambda: status.live == WORK_WAITING, "work named")
        await until(lambda: "sync" not in app.jobs, "the sync")
        await until(lambda: isinstance(live._states.get("personal"), Watching), "personal's IDLE")
        personal = demo.servers["personal"]
        personal.fail("idle")
        personal.add_message("INBOX", note(907))  # Ends the IDLE under way; the next one drops.
        await until(lambda: isinstance(live._states.get("personal"), Offline), "personal offline")
        await settle(pilot)
        assert status.live == WORK_WAITING and status.live_warning
        assert shown(app, WORK_WAITING) == 1 and shown(app, "q quit") == 1


async def test_accounts_waiting_for_their_passwords_are_counted(demo: DemoMailbox) -> None:
    """With both accounts' passwords missing, the status bar counts the accounts that wait for
    theirs, as it counts refused ones, rather than name one (#221)."""
    logins = Logins(demo)
    logins.missing.update({"personal", "work"})
    app = live_app(demo, backends=logins.backends())
    async with app.run_test(size=SIZE) as pilot:
        status = app.query_one(StatusBar)
        await until(lambda: status.live == "2 accounts: no password", "both accounts counted")
        await until(lambda: "sync" not in app.jobs, "the first sync")
        await settle(pilot)
        assert status.live_warning and shown(app, "q quit") == 1


async def test_once_a_syncs_login_reads_the_password_a_server_down_is_named_instead(
    demo: DemoMailbox,
) -> None:
    """While work's watcher waits for its password, the status bar names work as waiting for it.
    Once the password is back, and a sync's login reads it but work's server can't check logins
    just now, the status bar says so of work instead, as the password no longer keeps work from
    being watched; once the server checks logins again, the next sync's login works, and work is
    watched again (#154, #221)."""
    logins, clock = Logins(demo), Clock()
    logins.missing.add("work")
    app = live_app(demo, backends=logins.backends())
    app.logins.refused.clock = clock
    async with app.run_test(size=SIZE) as pilot:
        assert app.live is not None
        live, status = app.live, app.query_one(StatusBar)
        await until(lambda: status.live == WORK_WAITING, "work named")
        await until(lambda: "sync" not in app.jobs, "the first sync")
        logins.missing.clear()  # The keychain has it again,
        logins.unavailable.add("work")  # but work's server can't check logins just now.
        clock.advance(REREAD_AFTER)  # Past the failed read's half-minute (#236).
        live.sync_all()  # What the periodic sync's timer runs, every sync_minutes.
        await until(lambda: status.live == "Work: logins down", "work's server named")
        await until(lambda: "sync" not in app.jobs, "the sync")
        assert isinstance(live._states.get("work"), NoPassword)  # The watcher still waits.
        logins.unavailable.clear()  # The server checks logins again.
        live.sync_all()
        await until(lambda: status.live == "live", "work watched again")
        await until(lambda: "sync" not in app.jobs, "the sync")
        await pilot.pause()
        assert logins.tried("work") == [TAKEN, TAKEN]  # Each sync's: the watcher took the last.
        assert no_live_updates(app) == [WORK_NO_PASSWORD]


def test_a_snapshot_of_an_account_waiting_for_its_password(
    demo: DemoMailbox, snap_compare: Callable[..., bool]
) -> None:
    """Snapshot: work's watcher waits for its password, as the keychain has none for it, and the
    status bar names work beside the key hints (#221). The notifications, the watcher's and the
    first sync's, which can come in either order, are cleared before it is taken."""
    logins = Logins(demo)
    logins.missing.add("work")
    app = live_app(demo, backends=logins.backends())

    async def shown_waiting(pilot: Pilot[None]) -> None:
        await noted(pilot, app, WORK_WAITING)
        app.clear_notifications()
        await settle(pilot)

    assert snap_compare(app, terminal_size=SIZE, run_before=shown_waiting)


async def test_a_server_without_idle_ends_its_watcher_and_no_sync_starts_it_again(
    demo: DemoMailbox,
) -> None:
    """A server without IDLE ends its account's watcher, which says so once, since trying again
    wouldn't help: the syncs after it, the periodic one and ctrl+r's, log in to the account and
    bring its mail in, but none starts the watching again, as one does once a missing password
    is back (#126)."""
    backends = demo.backends
    account = make_account({"id": "plain", "email": "me@plain.test", "host": "imap.plain.test"})
    add_account(account, backends.config_path, default_vault=backends.default_vault, required=True)
    demo.servers["plain"] = server = FakeImapServer(without={"IDLE"})
    app = live_app(demo)
    said = (
        "plain: no live updates: the server doesn't offer IDLE, so new mail shows at each sync "
        "instead"
    )
    async with app.run_test(size=SIZE) as pilot:
        assert app.live is not None
        live, cache_path = app.live, backends.data_dir / CACHE_FILE
        await until(lambda: no_live_updates(app) == [said], "the note of plain")
        await until(lambda: "sync" not in app.jobs, "the first sync")
        for number, how in [(907, "periodic"), (908, "ctrl+r")]:
            server.add_message("INBOX", note(number))
            if how == "periodic":
                live.sync_all()  # What the periodic sync's timer runs, every sync_minutes.
            else:
                await pilot.press("ctrl+r")
            subject = f"Note {number}"
            await until(lambda s=subject: s in subjects(cache_path, "plain", "INBOX"), subject)
            await until(lambda: "sync" not in app.jobs, f"{how}'s sync")
        await pilot.pause()
        (thread,) = [one for one in live.threads() if one.name == "live:plain"]
        assert len(live.threads()) == 3 and not thread.is_alive()
        assert isinstance(live._states["plain"], Ended)
        assert server.calls.count("idle") == 0
        assert app.query_one(StatusBar).live is None
        assert no_live_updates(app) == [said]


def frames_of(error: BaseException) -> list[FrameType]:
    """Every frame that the traceback of an error, or of an error it chains, keeps."""
    frames: list[FrameType] = []
    seen: set[int] = set()
    errors: list[BaseException | None] = [error]
    while errors:
        one = errors.pop()
        if one is None or id(one) in seen:
            continue
        seen.add(id(one))
        traceback = one.__traceback__
        while traceback is not None:
            frames.append(traceback.tb_frame)
            traceback = traceback.tb_next
        errors += [one.__cause__, one.__context__]
    return frames


def test_no_frame_of_a_failed_background_login_holds_the_password(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A watcher's or a sweep's login that fails, as it does offline, leaves the password in no
    frame that its traceback keeps, through the run's own session opener: a crash screen that
    shows local variables, as Textual's does, can't show it (D16)."""

    def unreachable(*args: object, **options: object) -> NoReturn:
        raise ConnectionRefusedError(61, "Connection refused")  # Offline, with no network.

    monkeypatch.setattr(imap_adapter, "GuardedIMAPClient", unreachable)
    backends = dataclasses.replace(
        demo.backends, open_session=cli.open_session, read_password=lambda account: TAKEN
    )
    app = live_app(demo, backends=backends)
    (work,) = [one for one in app.config.accounts if one.id == "work"]
    with pytest.raises(ImapConnectionError, match="couldn't connect") as error:
        app.logins.log_in(work)  # As the watcher, or a sweep, logs in.
    here = inspect.currentframe()  # This test's own, whose locals hold the password to look for.
    frames = [frame for frame in frames_of(error.value) if frame is not here]
    names = {frame.f_code.co_name for frame in frames}
    assert {"log_in", "_open_with", "open_session", "connect"} <= names
    shown = candidates(app.logins.refused, TAKEN)
    for frame in frames:
        for name, value in frame.f_locals.items():
            held = [text for text in shown if text in repr(value)]
            assert not held, f"{frame.f_code.co_name}() holds it in {name}"


def extra_accounts(demo: DemoMailbox, count: int) -> None:
    """Add accounts to a demo's config file, each with a server of its own and a note in INBOX.

    Args:
        demo: The demo.
        count: How many.
    """
    backends = demo.backends
    for number in range(count):
        account = make_account(
            {"id": f"extra-{number}", "email": f"r{number}@example.test", "host": "imap.test"}
        )
        add_account(
            account, backends.config_path, default_vault=backends.default_vault, required=True
        )
        demo.servers[account.id] = server = FakeImapServer()
        server.add_message("INBOX", note(910 + number))


async def test_watchers_leave_the_pool_its_threads_however_many_accounts(
    demo: DemoMailbox,
) -> None:
    """With the event loop's pool of thread workers cut to 5 threads, as on 1 vCPU, and 6
    accounts watched, a sync, an archive and opening a message each start and finish: each
    watcher runs on a thread of its own (#112)."""
    extra_accounts(demo, 4)
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=5))
    app = live_app(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await started(pilot, app)
        assert app.live is not None and len(app.live.threads()) == 6
        await pilot.press("ctrl+r")
        await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
        assert "Synced extra-3: nothing changed." in notes(app)
        # A message the reader hasn't opened, so that it is fetched now, among the rows as the
        # read after the sync leaves them: not the cursor's, which the reader opened as the app
        # started, and opens again from the cache if a read finds its row changed (#245).
        await settle(pilot)
        messages, reader = app.query_one(MessageList), app.query_one(ReaderPane)
        index = next(
            n
            for n in range(messages.rows)
            if n != messages.cursor
            and (row := messages.row_at(n)) is not None
            and row.messages == 1
            and row.kind == SERVER
            and row.state.place is Place.SERVER_ONLY
        )
        wanted = messages.row_at(index)
        assert wanted is not None
        messages.move_to(index)

        def opened() -> bool:  # The same message, though a refresh may have read its row again.
            row = reader.row
            return row is not None and (row.kind, row.id) == (wanted.kind, wanted.id)

        await until(lambda: opened() and reader.loaded is not None, "the message opened")
        assert reader.loaded is not None
        assert reader.loaded.opened.origin is Origin.SERVER  # Fetched on a thread worker.
        await pilot.press("e")
        await until(lambda: "archive" not in app.jobs, "the archive")
        assert any(text.startswith("Archived 1 message from Personal") for text in notes(app))


@pytest.mark.parametrize("why", ["refused", "missing", "unavailable"])
async def test_quitting_ends_every_watchers_thread_within_a_second(
    demo: DemoMailbox, why: str
) -> None:
    """Quitting ends each watcher's thread within a second of the key: the one in IDLE, and the
    one that waits for a login, its own refused (#112), or its password missing (#126), or that
    waits half a minute to log in again, as its server can't check logins just now (#326)."""
    logins = Logins(demo, refused="work") if why == "refused" else Logins(demo)
    if why == "missing":
        logins.missing.add("work")
    if why == "unavailable":
        logins.unavailable.add("work")
    waits = {"refused": Refused, "missing": NoPassword, "unavailable": LoginsDown}[why]
    app = live_app(demo, backends=logins.backends())
    async with app.run_test(size=SIZE) as pilot:
        assert app.live is not None
        live = app.live
        await until(lambda: isinstance(live._states.get("work"), waits), "work's watcher waiting")
        await until(lambda: "sync" not in app.jobs, "the first sync")
        await until(lambda: isinstance(live._states.get("personal"), Watching), "personal's IDLE")
        threads = live.threads()
        assert [thread.is_alive() for thread in threads] == [True, True]
        pressed = time.monotonic()
        await pilot.press("q")
    for thread in threads:
        thread.join(max(0.0, pressed + 1 - time.monotonic()))
    assert [thread.is_alive() for thread in threads] == [False, False]


async def test_a_run_returns_only_once_every_watcher_has_ended(demo: DemoMailbox) -> None:
    """A run of the app, as ``mail-archive`` makes, returns only once each watcher's thread has
    ended, as the pool of thread workers waited for them before (#112): nothing they do, such
    as a line in the log, comes after it."""
    app = live_app(demo)

    async def quit_once_live(pilot: Pilot[None]) -> None:
        await started(pilot, app)
        await pilot.press("q")

    await app.run_async(headless=True, size=SIZE, auto_pilot=quit_once_live)
    assert app.live is not None and len(app.live.threads()) == 2
    assert [thread.is_alive() for thread in app.live.threads()] == [False, False]


async def test_q_while_a_watcher_waits_behind_a_login_that_hangs_ends_the_run_at_once(
    demo: DemoMailbox,
) -> None:
    """q while work's watcher, logging in again after its connection dropped, waits for its
    turn behind another login of work's that hangs at the server, as the reader's would on a
    server that stopped answering, ends the run in a second or two, not the half-minute that
    wait could last: the watcher stops waiting at once, and sends no login (#239)."""
    logins, gate, reached = Logins(demo), threading.Event(), threading.Event()

    def hold(account: Account) -> None:  # The login that hangs alone, on a thread of the test's.
        if threading.current_thread().name == "hangs":
            reached.set()
            assert gate.wait(60), "the test never let the login go"

    logins.hold = hold
    app = live_app(demo, backends=logins.backends())
    assert app.live is not None
    live, turns, work = app.live, watched(app.logins.refused), account_of(app, "work")

    def hang() -> None:
        with app.logins.log_in(work):
            pass

    hangs = threading.Thread(target=hang, name="hangs", daemon=True)
    tried, pressed = 0, 0.0

    async def quit_while_work_waits(pilot: Pilot[None]) -> None:
        nonlocal tried, pressed
        await started(pilot, app)
        (watcher,) = [thread for thread in live.threads() if thread.name == "live:work"]
        hangs.start()
        await until(reached.is_set, "a login of work's hanging at the server")
        turns.waiters.clear()  # Only a wait from now on is the one the test looks for.
        server = demo.servers["work"]
        server.fail("idle")  # Work's next IDLE drops, once the new mail ends the one under way,
        server.add_message("INBOX", note(951))  # and its watcher logs in again, behind it.
        await until(lambda: watcher.ident in turns.waiters, "work's watcher waiting its turn")
        tried = len(logins.tried("work"))
        pressed = time.monotonic()
        await pilot.press("q")

    try:
        await app.run_async(headless=True, size=SIZE, auto_pilot=quit_while_work_waits)
        took = time.monotonic() - pressed
        assert len(logins.tried("work")) == tried  # The watcher sent none, and won't.
    finally:
        gate.set()
    assert took < 3, f"the run took {took:.1f} s to end after q"
    assert [thread.is_alive() for thread in live.threads()] == [False, False]
    hangs.join(10)
    assert not hangs.is_alive()


class Prompt:
    """Reading work's password, as a keychain prompt does: work's watcher waits in it until the
    test answers it, and a sweep's, on a thread of the pool, is dismissed at once, so that the
    watcher is the one that waits, whichever logs in first.

    Attributes:
        reached: Set once work's watcher waits in the prompt.
        answered: Set to answer it.
    """

    def __init__(self) -> None:
        """Make the prompt, unanswered."""
        self.reached = threading.Event()
        self.answered = threading.Event()

    def read(self, account: Account) -> str:
        """Read an account's password: the demo's, but for work's, as above."""
        if account.id != "work":
            return ""
        if not threading.current_thread().name.startswith("live:"):
            raise CredentialError("the keychain prompt for work's password was dismissed")
        self.reached.set()
        self.answered.wait(30)
        return ""


@pytest.mark.parametrize("how", ["q", "hangup"])
async def test_a_signal_waits_for_the_watchers_only_so_long(demo: DemoMailbox, how: str) -> None:
    """q waits for every watcher's thread, one held up in a keychain prompt too, so that
    nothing it logs comes after the run; a signal, or the terminal going away (#93), waits
    signal_wait seconds at most, so that the prompt doesn't keep the process (#112)."""
    prompt = Prompt()
    backends = dataclasses.replace(demo.backends, read_password=prompt.read)
    app = live_app(demo, backends=backends)
    assert app.live is not None
    app.live.signal_wait = 0.5
    ended = 0.0

    async def end_while_work_waits(pilot: Pilot[None]) -> None:
        nonlocal ended
        await until(prompt.reached.is_set, "work's watcher in the prompt")
        ended = time.monotonic()
        if how == "q":
            threading.Timer(1.5, prompt.answered.set).start()
            await pilot.press("q")
        else:
            app._on_hangup()  # As the watch calls it, once the terminal has gone.

    try:
        await app.run_async(headless=True, size=SIZE, auto_pilot=end_while_work_waits)
        took = time.monotonic() - ended
        (work,) = [thread for thread in app.live.threads() if thread.name == "live:work"]
        if how == "q":
            assert took >= 1.5 and not work.is_alive()
            assert app.signalled is None
        else:
            assert took < 3, f"the run took {took:.1f} s to end"
            assert work.is_alive()  # Still in the prompt, on a daemon thread.
            assert app.signalled == signal.SIGHUP
    finally:
        prompt.answered.set()
    for thread in app.live.threads():
        thread.join(5)
    assert [thread.is_alive() for thread in app.live.threads()] == [False, False]


def subjects(cache_path: Path, account: str, folder: str) -> list[str]:
    """The subjects of the mail the cache holds as present in a folder."""
    with closing(connect(cache_path, CACHE)) as cache:
        rows = cache.execute(
            "SELECT m.subject FROM server_messages m JOIN folders f ON f.id = m.folder_id "
            "WHERE f.account = ? AND f.name = ? AND m.present = 1",
            (account, folder),
        ).fetchall()
    return [row[0] for row in rows]


def account_row(cache_path: Path, account: str) -> sqlite3.Row:
    """The account's row in the cache, which says whether it is completely swept."""
    with closing(connect(cache_path, CACHE)) as cache:
        cache.row_factory = sqlite3.Row
        return cache.execute("SELECT * FROM accounts WHERE id = ?", (account,)).fetchone()
