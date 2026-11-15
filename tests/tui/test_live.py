"""Live updates in the TUI (#13): new mail shows up in the open list without a key, after a
dropped connection too, a stalled server never stalls the screen, and the periodic sync and the
sweep after mail leaves run on their own, for an account added while the app runs too (#30).

Each test builds a small demo of its own, whose in-memory servers it changes as another client
would, and runs the app with live updates on and short timings.
"""

import asyncio
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from functools import partial
from pathlib import Path

import pytest
from textual.pilot import Pilot

from mail_archive.config import Account, remove_account
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.imap import ImapCommandError
from mail_archive.core.sync import LOCK_DIR
from mail_archive.demo import MIN_SIZE
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import configuring
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.configuring import NewAccount
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.status_bar import StatusBar
from mail_archive.tui.work import Job
from tests.conftest import DEMO_SEED
from tests.messages import note
from tests.tui.helpers import SIZE, app_on, screen_text, settle


@pytest.fixture
def demo(tmp_path: Path) -> DemoMailbox:
    """A small demo of the test's own, whose servers it may change.

    Returns:
        The demo, built.
    """
    built = DemoMailbox(tmp_path / "demo", size=MIN_SIZE, seed=DEMO_SEED)
    built.build()
    return built


def live_app(demo: DemoMailbox, *, sync_seconds: float = 3600.0) -> MailArchiveApp:
    """The app on a demo, with live updates and short timings.

    Args:
        demo: The demo.
        sync_seconds: How often the periodic sync runs; by default, not during a test.

    Returns:
        The app, not yet running.
    """
    app = app_on(demo, live=True)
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
