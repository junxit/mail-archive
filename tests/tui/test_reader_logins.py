"""The reader's logins for an account whose login a server refused (#125).

Opening mail that is neither archived nor cached logs in through the same refused logins as the
live updates' watchers and syncs (#112), the app's own: while the server's refusal of the
password stands, it logs in to nothing, and the reader says the login was refused and which key
tries again. A refusal of the reader's own login is recorded, and said once, as a sync's is, so
the automatic syncs don't log in to the account either. ctrl+r's login, once it works, or a
changed password ends the refusal; archived and cached mail open all the while, with no login.

Each test builds a small demo of its own, and stands in for reading passwords and logging in
with tests/tui/test_live.py's :class:`~tests.tui.test_live.Logins`, which counts the logins.

One login of an account goes to its server at a time (#156): the reader's, begun while a
watcher's is on its way, waits for that one's answer on its thread worker, while the screen goes
on, and a password read, as in a keychain prompt, holds up no login but its own.

While the refusal stands, a read that finds the refused password stands for a while, so that
messages opened one after another, a conversation's too, read it once, not once each (#152).
The tests set the clock it is timed on.

Once a login of the account works, ctrl+r's or a sync's with a changed password, what the reader
shows as refused opens again with no key (#155): the message, or each of a conversation's
messages that the refusal kept from opening, once, and nothing for a row the reader has left.

A login mail-archive refuses itself, sending nothing, as its password holds a character it can't
send, is said as mail-archive's, never as the server's: the reader says mail-archive didn't send
it, and the status bar that the account can't be logged in to. What such a refusal, or one as
the server offers no way to send the login, kept from opening opens again with no key too, once
ctrl+r's login works (#271).

A read that fails, as with a ``password_cmd`` that exits with an error, stands for a while too
(#236): the reader says why for each message, in the command's words, and runs the command once.
ctrl+r has the reader's next login read it again, though its sync borrows the watcher's
connection and reads nothing; the reader's words end by naming the key, from the key table
(#272).

Once a password that couldn't be had is back, the reader's login that works ends the wait of the
account's watcher, which logs in on its own and watches again, with no sync (#221).

What the reader couldn't open as the password couldn't be had opens again with no key (#266):
once a login of the account works, a sync's or the reader's own, or as ctrl+r's sync ends, whose
sweep may borrow the watcher's connection and read nothing; but not while the last read of the
password failed, so that nothing reads it more often than before. A conversation's messages open
again once each, and nothing opens for a row the reader has left.
"""

import dataclasses
import inspect
import json
import logging
import shlex
import threading
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import NoReturn

import pytest
from textual.pilot import Pilot

from mail_archive import cli
from mail_archive.backends import Backends
from mail_archive.config import Account
from mail_archive.core import imap_adapter, listing, ui_state
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.imap import ImapLoginError, ImapSession
from mail_archive.core.listing import Row, Scope
from mail_archive.core.live import Watching
from mail_archive.core.logins import REREAD_AFTER
from mail_archive.core.opening import Origin, Unavailable, Where, locate
from mail_archive.core.state import Place, attach_vault
from mail_archive.core.vault import open_vault
from mail_archive.credentials import CredentialError, get_password
from mail_archive.demo import MIN_SIZE
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import Loaded, Problem, ReaderPane
from mail_archive.tui.widgets.sidebar import Sidebar
from mail_archive.tui.widgets.status_bar import StatusBar
from tests.archiving import archive
from tests.conftest import DEMO_SEED
from tests.core.test_logins import Clock, candidates, watched
from tests.messages import note
from tests.scripted_imap import NON_ASCII_PASSWORD
from tests.tui.helpers import SIZE, add_keys, app_on, settle
from tests.tui.test_actions import to_folder
from tests.tui.test_conversations import LENGTH, app_of, cards, garden_server, made_backends
from tests.tui.test_live import (
    CHANGED,
    NO_AUTH_PLAIN,
    REFUSED,
    TAKEN,
    UNSENDABLE_PASSWORDS,
    WORK_MISSING,
    WORK_NO_PASSWORD,
    WORK_NOT_OFFERED,
    WORK_REFUSED,
    WORK_WAITING,
    Logins,
    account_of,
    cant_send,
    frames_of,
    live_app,
    no_live_updates,
    not_offered,
    notes,
    refusals,
    started,
    subjects,
    unsendable,
    until,
)
from tests.tui.test_live import refused as work_refused
from tests.tui.test_reader import reader_text

#: What the reader says of a message of work's it can't open while work's login is refused.
WORK_PROBLEM = (
    "the server refused Work's login, so it isn't tried again until its password changes; "
    "ctrl+r tries again"
)

#: What ends the reader's words for a message it can't open as its account's password can't be
#: had, after the read's own: the sync action's key, ctrl+r by default, and what it does (#272).
READS_AGAIN = "; ctrl+r reads the password again, and opens this message if it can"


@pytest.fixture
def demo(tmp_path: Path) -> DemoMailbox:
    """A small demo of the test's own, whose servers it may change.

    Returns:
        The demo, built.
    """
    built = DemoMailbox(tmp_path / "demo", size=MIN_SIZE, seed=DEMO_SEED)
    built.build()
    return built


#: A list row's message, by the row's kind and id, which a sync that brings mail in, moving the
#: rows down, leaves as they were.
type Key = tuple[int, int]


def alone(row: Row | None, place: Place) -> bool:
    """Whether a list row is one message alone, in a place."""
    return row is not None and row.messages == 1 and row.state.place is place


def rows_shown(app: MailArchiveApp) -> list[Row | None]:
    """The open folder's list rows, top to bottom."""
    messages = app.query_one(MessageList)
    return [messages.row_at(n) for n in range(messages.rows)]


def listed(app: MailArchiveApp, place: Place) -> list[Key]:
    """The messages that the open folder's list shows alone in a place, top to bottom, but the
    one the reader shows, as the folder's first once it opens."""
    shown = app.query_one(ReaderPane).row
    skip = None if shown is None else (shown.kind, shown.id)
    return [
        (row.kind, row.id)
        for row in rows_shown(app)
        if row is not None and alone(row, place) and (row.kind, row.id) != skip
    ]


async def open_row(app: MailArchiveApp, key: Key) -> ReaderPane:
    """Move the list's cursor to a message the reader hasn't shown yet, and wait until it has
    opened it, or said why it can't.

    Returns:
        The reader.
    """
    reader = app.query_one(ReaderPane)
    shown = reader.row
    assert shown is None or (shown.kind, shown.id) != key, "the reader shows it already"
    rows = rows_shown(app)
    index = next(n for n, row in enumerate(rows) if row is not None and (row.kind, row.id) == key)
    app.query_one(MessageList).move_to(index)

    def done() -> bool:  # The same message, though a refresh may have read its row again.
        row = reader.row
        return (
            row is not None
            and (row.kind, row.id) == key
            and (reader.loaded is not None or reader.problem is not None)
        )

    await until(done, "the reader")
    return reader


def says(app: MailArchiveApp) -> str:
    """What the reader's pane shows, its words on one line, without its border."""
    return " ".join(reader_text(app).replace("│", " ").split())


def refused_here(reader: ReaderPane) -> bool:
    """Whether the reader says that work's login was refused, and which key tries again."""
    problem = reader.problem
    return problem is not None and not problem.offline and problem.message == WORK_PROBLEM


async def test_server_mail_logs_in_to_nothing_once_the_login_was_refused(
    demo: DemoMailbox,
) -> None:
    """Once work's server has refused its login, opening three of work's messages that are only
    on the server logs in to nothing, and the reader says the login was refused and which key
    tries again; the refusal is still said once (#125)."""
    logins = Logins(demo, refused="work")
    app = live_app(demo, backends=logins.backends())
    async with app.run_test(size=SIZE) as pilot:
        await work_refused(app)
        await to_folder(pilot, app, "work", "INBOX")
        server_only = listed(app, Place.SERVER_ONLY)
        assert len(server_only) >= 3
        for key in server_only[:3]:
            reader = await open_row(app, key)
            assert refused_here(reader) and reader.loaded is None
        await settle(pilot)
        assert f"Can't open this message: {WORK_PROBLEM}." in says(app)
        assert logins.tried("work") == [REFUSED]
        assert refusals(app) == [WORK_REFUSED]


async def test_a_refusal_of_the_readers_login_passes_the_account_over_and_is_said_once(
    demo: DemoMailbox, caplog: pytest.LogCaptureFixture
) -> None:
    """When the reader's login is the one work's server refuses, as once the password was
    changed elsewhere and the server ended the sessions it had let in, the refusal is recorded
    and said once, as a sync's is: the status bar names work, and the next automatic sync passes
    it over without logging in or saying it again. Once the keychain has the new password,
    work's mail opens through one login. No log record holds either password, or a digest of
    either, keyed or not (#125, D16)."""
    caplog.set_level(logging.DEBUG)
    logins = Logins(demo, refused="work")
    logins.refused.clear()  # Work's server takes its password, until it is changed elsewhere.
    app = live_app(demo, backends=logins.backends())
    assert app.live is not None
    app.live.first_backoff = 60.0  # The watcher, once dropped, waits: the reader logs in first.
    app.logins.refused.clock = clock = Clock()
    async with app.run_test(size=SIZE) as pilot:
        await started(pilot, app)
        status, server = app.query_one(StatusBar), demo.servers["work"]
        logins.refused.add(REFUSED)  # Changed elsewhere: the keychain's is refused now,
        server.fail("idle")  # and the server ends the sessions it let in:
        server.add_message("INBOX", note(906))  # this ends the IDLE under way; the next drops.
        await until(lambda: status.live == "Work offline", "work's connection gone")
        before = len(logins.tried("work"))
        await to_folder(pilot, app, "work", "INBOX")
        server_only = listed(app, Place.SERVER_ONLY)
        assert refused_here(await open_row(app, server_only[0]))
        await until(lambda: status.live == "Work: login refused", "the refusal in the status bar")
        assert logins.tried("work")[before:] == [REFUSED]  # The reader's, refused.
        assert refusals(app) == [WORK_REFUSED]
        assert app.start_sync(app.config.accounts, automatic=True)  # As every sync_minutes.
        await until(lambda: "sync" not in app.jobs, "the automatic sync")
        assert refused_here(await open_row(app, server_only[1]))
        await pilot.pause()
        assert logins.tried("work")[before:] == [REFUSED]
        assert refusals(app) == [WORK_REFUSED] and status.live == "Work: login refused"
        logins.passwords["work"] = CHANGED  # The keychain has the new password,
        clock.advance(REREAD_AFTER)  # read once the last read's wait is over (#152).
        reader = await open_row(app, server_only[2])
        assert reader.loaded is not None and reader.loaded.opened.origin is Origin.SERVER
        assert logins.tried("work")[before:] == [REFUSED, CHANGED]
        assert "work" not in app.logins.refused
    shown = candidates(app.logins.refused, REFUSED) + candidates(app.logins.refused, CHANGED)
    assert caplog.records
    for record in caplog.records:
        logged = f"{record.getMessage()} {record.args!r} {record.exc_text}"
        assert not [text for text in shown if text in logged], record.getMessage()


@pytest.mark.parametrize("how", ["ctrl+r", "password"])
async def test_once_a_login_works_server_mail_opens_through_one_login(
    demo: DemoMailbox, how: str
) -> None:
    """While work's login is refused, its server-only mail doesn't open. Once ctrl+r's login
    works, as once the provider lets the account in again, or once the password changes and the
    last read's wait is over, it opens through one new login, the reader's own, which the next
    message opens through too (#125, #152): after ctrl+r, the reader's login is the one that
    opens again by itself the message it showed as refused (#155)."""
    logins, clock = Logins(demo, refused="work"), Clock()
    app = live_app(demo, backends=logins.backends())
    app.logins.refused.clock = clock
    async with app.run_test(size=SIZE) as pilot:
        status = await work_refused(app)
        await to_folder(pilot, app, "work", "INBOX")
        first, second, third = listed(app, Place.SERVER_ONLY)[:3]
        reader = await open_row(app, first)
        assert refused_here(reader)
        if how == "ctrl+r":
            logins.refused.clear()  # The provider lets the account in again.
            await pilot.press("ctrl+r")
            await until(lambda: status.live == "live", "work watched again")
            await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
            await until(lambda: reader.loaded is not None, "the first, opened again")
            assert logins.tried("work") == [REFUSED, REFUSED, REFUSED]  # ctrl+r's, the reader's.
        else:
            logins.passwords["work"] = CHANGED
            clock.advance(REREAD_AFTER)
            assert logins.tried("work") == [REFUSED]
        before = logins.tried("work")
        for key in (second, third):
            reader = await open_row(app, key)
            assert reader.loaded is not None and reader.loaded.opened.origin is Origin.SERVER
        assert logins.tried("work") == before + ([] if how == "ctrl+r" else [CHANGED])


def cache_one(demo: DemoMailbox, app: MailArchiveApp) -> Key:
    """Put a message of work's INBOX that is only on the server in the app's On Demand cache,
    as an earlier open would have, reading it from the server as another client would.

    Returns:
        Its row's kind and id.
    """
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            folders = listing.account_folders(cache, "work")
            (inbox,) = [one for one in folders if one.name == "INBOX"]
            assert inbox.source is not None
            rows = listing.page(cache, inbox.source, Scope.ALL, limit=1000, conversations=True)
            row = next(one for one in rows if alone(one, Place.SERVER_ONLY))
            where = locate(cache, row.kind, row.id)
    assert where is not None and where.folder is not None and where.uid is not None
    assert where.uidvalidity is not None
    with demo.servers["work"].connect() as session:
        assert session.examine(where.folder).uidvalidity == where.uidvalidity
        (message,) = session.fetch_messages([where.uid])
    assert app.bodies.put("work", where.folder, where.uidvalidity, where.uid, message.data)
    return row.kind, row.id


async def test_archived_and_cached_mail_still_opens_for_a_refused_account(
    demo: DemoMailbox,
) -> None:
    """While work's login is refused, a message of work's in the vault opens from its file, and
    one in the On Demand cache from there, each with no login (#125)."""
    logins = Logins(demo, refused="work")
    app = live_app(demo, backends=logins.backends())
    cached = cache_one(demo, app)
    async with app.run_test(size=SIZE) as pilot:
        await work_refused(app)
        await to_folder(pilot, app, "work", "INBOX")
        archived = listed(app, Place.IN_VAULT)[0]
        for key, origin in ((archived, Origin.VAULT), (cached, Origin.CACHE)):
            reader = await open_row(app, key)
            assert reader.loaded is not None and reader.loaded.opened.origin is origin
        assert logins.tried("work") == [REFUSED]


async def test_ctrl_r_tries_the_login_beside_a_watchers_connection_that_outlived_it(
    demo: DemoMailbox,
) -> None:
    """When the reader's login is refused while work's watcher still has the connection it made
    before the password changed elsewhere, as on a server that keeps the sessions it let in,
    the automatic syncs go on borrowing that connection, which logs in to nothing; ctrl+r tries
    the login itself, beside it: refused, it is said again and work isn't swept; once it works,
    the refusal ends, and work's server mail opens (#125)."""
    logins = Logins(demo, refused="work")
    logins.refused.clear()
    app = live_app(demo, backends=logins.backends())
    async with app.run_test(size=SIZE) as pilot:
        await started(pilot, app)
        status = app.query_one(StatusBar)
        logins.refused.add(REFUSED)  # Changed elsewhere; the watcher's session goes on.
        await to_folder(pilot, app, "work", "INBOX")
        first, second = listed(app, Place.SERVER_ONLY)[:2]
        assert refused_here(await open_row(app, first))
        await until(lambda: status.live == "Work: login refused", "the refusal in the status bar")
        tried = len(logins.tried("work"))
        server = demo.servers["work"]
        sweeps = server.calls.count("status", folder="Archive")  # Only a sweep looks there.
        assert app.start_sync(app.config.accounts, automatic=True)
        await until(lambda: "sync" not in app.jobs, "the automatic sync")
        assert server.calls.count("status", folder="Archive") == sweeps + 1
        assert len(logins.tried("work")) == tried  # On the watcher's connection.
        await pilot.press("ctrl+r")
        await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
        assert len(logins.tried("work")) == tried + 1
        assert server.calls.count("status", folder="Archive") == sweeps + 1
        assert refusals(app) == [WORK_REFUSED, WORK_REFUSED]
        logins.refused.clear()  # The provider lets the account in again.
        await pilot.press("ctrl+r")
        await until(lambda: status.live == "live", "the refusal over")
        await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
        assert server.calls.count("status", folder="Archive") == sweeps + 2
        reader = await open_row(app, second)
        assert reader.loaded is not None and reader.loaded.opened.origin is Origin.SERVER
        assert len(logins.tried("work")) == tried + 3  # ctrl+r's two tries, then the reader's.
        assert len(refusals(app)) == 2


async def test_without_live_updates_ctrl_r_tries_the_readers_refused_login(
    demo: DemoMailbox,
) -> None:
    """A run without live updates logs the reader in through the same refused logins: its
    refusal is said once, the next message logs in to nothing, and ctrl+r's sync tries the login
    again; once that works, the message the reader shows opens again by itself (#155), through
    a login of the reader's own, which the reader's other mail opens through too (#125)."""
    logins = Logins(demo, refused="work")
    app = app_on(demo, backends=logins.backends())
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, "work", "INBOX")
        first, second = listed(app, Place.SERVER_ONLY)[:2]
        for key in (first, second):
            reader = await open_row(app, key)
            assert refused_here(reader)
        assert logins.tried("work") == [REFUSED]
        assert refusals(app) == [WORK_REFUSED]
        logins.refused.clear()  # The provider lets the account in again.
        await pilot.press("ctrl+r")
        await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
        await until(lambda: reader.loaded is not None, "the second, opened again")
        assert shows(reader, second) and "work" not in app.logins.refused
        assert logins.tried("work") == [REFUSED, REFUSED, REFUSED]  # ctrl+r's, the reader's.
        reader = await open_row(app, first)
        assert reader.loaded is not None and reader.loaded.opened.origin is Origin.SERVER
        assert logins.tried("work") == [REFUSED, REFUSED, REFUSED]
        assert refusals(app) == [WORK_REFUSED]


def test_no_frame_of_a_failed_reader_login_holds_the_password(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A login of the reader's that fails, as it does offline, leaves the password in no frame
    that its traceback keeps, from the foreground connection's fetch down through the run's own
    session opener: a crash screen that shows local variables, as Textual's does, can't show it
    (D16, #125)."""

    def unreachable(*args: object, **options: object) -> NoReturn:
        raise ConnectionRefusedError(61, "Connection refused")  # Offline, with no network.

    monkeypatch.setattr(imap_adapter, "GuardedIMAPClient", unreachable)
    backends = dataclasses.replace(
        demo.backends, open_session=cli.open_session, read_password=lambda account: TAKEN
    )
    app = app_on(demo, backends=backends)
    with pytest.raises(Unavailable) as error:
        app.foreground.fetch("work", "INBOX", 1, 1)  # As the reader fetches, on its worker.
    assert error.value.offline and not error.value.refused
    here = inspect.currentframe()  # This test's own, whose locals hold the password to look for.
    frames = [frame for frame in frames_of(error.value) if frame is not here]
    names = {frame.f_code.co_name for frame in frames}
    assert {"fetch", "_attempt", "_open_session", "log_in", "_open_with", "connect"} <= names
    shown = candidates(app.logins.refused, TAKEN)
    for frame in frames:
        for name, value in frame.f_locals.items():
            held = [text for text in shown if text in repr(value)]
            assert not held, f"{frame.f_code.co_name}() holds it in {name}"


# --- One login in flight (#156) ------------------------------------------------------------------

#: What the reader says while a message comes from the server.
FETCHING = "Fetching from the server…"


def left_in(demo: DemoMailbox, account: str, folder: str) -> None:
    """Leave a demo's UI state in a folder, as a run that ended there does, so that the app
    starts in it (D19): with its watchers' logins, as the app starts, and the reader's first."""
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        ui_state.keep_folder(cache, account, folder)


async def in_folder(app: MailArchiveApp, account: str, name: str) -> None:
    """Wait until the app shows a folder's rows, read, without waiting for it to settle, which
    it doesn't while a message is still being opened."""

    def shown() -> bool:
        folder, messages = app.folder, app.query_one(MessageList)
        return (
            folder is not None
            and (folder.account, folder.name) == (account, name)
            and messages.rows > 0
            and messages.row_at(0) is not None  # The count comes before the rows.
        )

    await until(shown, f"{account}'s {name} in the list")


def shows(reader: ReaderPane, key: Key) -> bool:
    """Whether the reader shows a message, though a refresh may have read its row again."""
    row = reader.row
    return row is not None and (row.kind, row.id) == key


async def fetching(app: MailArchiveApp, key: Key) -> ReaderPane:
    """Move the list's cursor to a message, and wait until the reader says it is fetching it
    from the server.

    Returns:
        The reader.
    """
    reader = app.query_one(ReaderPane)
    rows = rows_shown(app)
    index = next(n for n, row in enumerate(rows) if row is not None and (row.kind, row.id) == key)
    app.query_one(MessageList).move_to(index)
    await until(lambda: shows(reader, key) and FETCHING in says(app), "the reader fetching it")
    return reader


class Gate:
    """Holds work's watcher's logins at the server, once it has them and before their answer,
    until the test lets them go: a background login on its way.

    Attributes:
        reached: Set once one is held.
        opened: Set to let them go.
    """

    def __init__(self) -> None:
        """Make the gate, shut."""
        self.reached = threading.Event()
        self.opened = threading.Event()

    def hold(self, account: Account) -> None:
        """Hold a login of work's watcher, on its thread, until the test lets it go."""
        if account.id == "work" and threading.current_thread().name == "live:work":
            self.reached.set()
            assert self.opened.wait(30), "the test never let work's watcher's login go"


async def test_a_watchers_login_on_its_way_sends_the_password_once_and_holds_up_no_key(
    demo: DemoMailbox,
) -> None:
    """As the app starts in work's INBOX, work's watcher's login, with the password the server
    refuses, is held at the server when a message of work's that is only there is opened: the
    reader says it is fetching it, while its login waits for the watcher's answer rather than
    send the password too, and the UI thread is free: keys answer at once, and the status bar,
    which asks whether an account is refused, says that personal's connection dropped. Once the
    server refuses the watcher's login, the reader says the login was refused, from that one
    answer: one login of work's, and its refusal said once (#156)."""
    left_in(demo, "work", "INBOX")
    logins, gate = Logins(demo, refused="work"), Gate()
    logins.hold = gate.hold
    app = live_app(demo, backends=logins.backends())
    assert app.live is not None
    live = app.live
    live.first_backoff = 60.0  # Personal, once dropped, stays offline while the test looks.
    turns = watched(app.logins.refused)
    async with app.run_test(size=SIZE) as pilot:
        status = app.query_one(StatusBar)
        try:
            await until(gate.reached.is_set, "work's watcher's login at the server")
            await in_folder(app, "work", "INBOX")
            key = listed(app, Place.SERVER_ONLY)[0]
            await fetching(app, key)
            await until(turns.waiting.is_set, "the reader's login waiting for the watcher's")
            messages = app.query_one(MessageList)
            for step in ("j", "k"):
                cursor = messages.cursor
                pressed = time.monotonic()
                await pilot.press(step)
                await until(lambda c=cursor: messages.cursor != c, f"{step} to move")
                assert time.monotonic() - pressed < 1
            await until(lambda: isinstance(live._states.get("personal"), Watching), "an IDLE")
            personal = demo.servers["personal"]
            personal.fail("idle")
            personal.add_message("INBOX", note(907))  # Ends the IDLE; the next one drops.
            await until(lambda: status.live == "Personal offline", "personal offline")
            reader = await fetching(app, key)
            assert logins.tried("work") == [REFUSED]  # The watcher's alone, held.
        finally:
            gate.opened.set()
        await until(lambda: refused_here(reader), "the reader's word of the refusal")
        await until(lambda: "sync" not in app.jobs, "the first sync")
        await pilot.pause()
        assert logins.tried("work") == [REFUSED]
        assert refusals(app) == [WORK_REFUSED]
        assert status.live == "Work: login refused"


async def test_opening_mail_doesnt_wait_for_a_watchers_password_read(demo: DemoMailbox) -> None:
    """While work's watcher waits for work's password, as in a keychain prompt nobody has
    answered, a message of work's that is only on the server opens, through the reader's own
    login: each login reads its password before it waits for its turn, so a prompt holds up
    only the login that asked for it (#156)."""
    left_in(demo, "work", "INBOX")
    asked, answered = threading.Event(), threading.Event()

    def read(account: Account) -> str:
        if account.id == "work" and threading.current_thread().name == "live:work":
            asked.set()
            assert answered.wait(30), "the test never answered the prompt"
        return ""  # The demo's servers ask for none.

    app = live_app(demo, backends=dataclasses.replace(demo.backends, read_password=read))
    async with app.run_test(size=SIZE):
        status = app.query_one(StatusBar)
        try:
            await until(asked.is_set, "work's watcher in the prompt")
            await in_folder(app, "work", "INBOX")
            reader = await open_row(app, listed(app, Place.SERVER_ONLY)[0])
            assert reader.loaded is not None and reader.loaded.opened.origin is Origin.SERVER
            assert status.live != "live"  # Work's watcher is still in the prompt.
        finally:
            answered.set()
        await until(lambda: status.live == "live", "work watched, once the prompt is answered")


# --- One read while refused (#152) ---------------------------------------------------------------


async def test_five_server_only_messages_in_a_row_read_the_password_once(
    demo: DemoMailbox,
) -> None:
    """With work's login refused, opening five of work's messages that are only on the server,
    one after another, reads work's password once, as the first opens, and logs in to nothing:
    the rest answer from that read. While the refused login's own read stands, none of them
    reads it (#152)."""
    logins, clock = Logins(demo, refused="work"), Clock()
    app = live_app(demo, backends=logins.backends())
    app.logins.refused.clock = clock
    async with app.run_test(size=SIZE) as pilot:
        await work_refused(app)
        await to_folder(pilot, app, "work", "INBOX")
        server_only = listed(app, Place.SERVER_ONLY)
        assert len(server_only) >= 10
        reads = logins.reads("work")
        for key in server_only[:5]:
            assert refused_here(await open_row(app, key))
        assert logins.reads("work") == reads
        clock.advance(REREAD_AFTER)  # The last read's wait is over.
        for key in server_only[5:10]:
            assert refused_here(await open_row(app, key))
        assert logins.reads("work") == reads + 1
        assert logins.tried("work") == [REFUSED] and refusals(app) == [WORK_REFUSED]


async def test_a_conversations_messages_read_a_refused_password_once(tmp_path: Path) -> None:
    """The thread view opens a conversation's 50 messages, only on the server, one after
    another: with the account's login refused, that reads its password once for them all, not
    once each. The first one's login, refused, reads it, and the rest answer from that read;
    once its wait is over, opening the conversation again reads it once more, with no login
    (#152)."""
    reads, tried = [], []

    def read(account: Account) -> str:
        reads.append(account.id)
        return REFUSED

    def refuse(account: Account, *, password: str | None = None) -> ImapSession:
        del password
        tried.append(account.id)
        raise ImapLoginError(f"{account.host} refused the login: [AUTHENTICATIONFAILED] no")

    garden = made_backends(tmp_path / "garden", garden_server())
    app = app_of(dataclasses.replace(garden, open_session=refuse, read_password=read))
    app.logins.refused.clock = clock = Clock()
    async with app.run_test(size=SIZE) as pilot:
        reader, messages = app.query_one(ReaderPane), app.query_one(MessageList)
        for step in range(2):
            await settle(pilot, seconds=30)
            assert reader.in_conversation and len(reader.members) == LENGTH
            opened = [reader._opened.get((one.kind, one.id)) for one in reader.members]
            assert all(isinstance(one, Problem) and one.message == WORK_PROBLEM for one in opened)
            assert reads == ["work"] * (step + 1) and tried == ["work"]
            messages.move_to(1)  # A message on its own, answered from the same read.
            await settle(pilot)
            clock.advance(REREAD_AFTER)
            messages.move_to(0)  # The conversation, opened again.
        await settle(pilot, seconds=30)
        assert reads == ["work"] * 3 and tried == ["work"]


# --- Opened again once the refusal ends (#155) ---------------------------------------------------


def where_of(demo: DemoMailbox, key: Key) -> Where:
    """Where a message of the open folder's list is on its server, as the reader finds it.

    Returns:
        Where it is, with its folder and UID.
    """
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            where = locate(cache, *key)
    assert where is not None and where.folder is not None and where.uid is not None
    return where


def fetched(server: FakeImapServer) -> list[tuple[str | None, tuple[int, ...]]]:
    """Each whole message a server has sent, as the reader fetches one: its folder and UID."""
    return [(call.folder, call.uids) for call in server.calls.matching("fetch_messages")]


def unread_server_only(app: MailArchiveApp) -> Key:
    """An unread message that the open folder's list shows alone, only on the server, but the
    one the reader shows: opening it marks it read (D21)."""
    keys = set(listed(app, Place.SERVER_ONLY))
    return next(
        (row.kind, row.id)
        for row in rows_shown(app)
        if row is not None and row.unread and (row.kind, row.id) in keys
    )


@pytest.mark.parametrize("how", ["ctrl+r", "password"])
async def test_a_message_shown_as_refused_opens_by_itself_once_a_login_works(
    demo: DemoMailbox, how: str
) -> None:
    """The reader shows an unread message of work's that is only on the server as refused. Once
    a login of work's works, ctrl+r's, as once the provider lets the account in again, or the
    periodic sync's, once the password has changed and the last read's wait is over, the
    message opens with no key in between: fetched once, through one login of the reader's own,
    and marked read once, as the first open would have done had it worked (#155, D21)."""
    logins, clock = Logins(demo, refused="work"), Clock()
    app = live_app(demo, backends=logins.backends())
    app.config = dataclasses.replace(app.config, mark_read_on_open=True)
    app.logins.refused.clock = clock
    server = demo.servers["work"]

    def stored() -> list[tuple[int, ...]]:
        return [call.uids for call in server.calls.matching("store_flags")]

    async with app.run_test(size=SIZE) as pilot:
        await work_refused(app)
        await to_folder(pilot, app, "work", "INBOX")
        key = unread_server_only(app)
        reader = await open_row(app, key)
        assert refused_here(reader)
        where = where_of(demo, key)
        server.calls.clear()
        if how == "ctrl+r":
            logins.refused.clear()  # The provider lets the account in again.
            await pilot.press("ctrl+r")
        else:
            logins.passwords["work"] = CHANGED  # The keychain has the new password,
            clock.advance(REREAD_AFTER)  # read once the last read's wait is over (#152),
            assert app.start_sync(app.config.accounts, automatic=True)  # as every sync_minutes.
        await until(lambda: shows(reader, key) and reader.loaded is not None, "the message")
        assert WORK_PROBLEM not in says(app)
        await until(lambda: stored() == [(where.uid,)], "the message marked read")
        await until(lambda: not app.jobs, "the sync, and the write")
        await settle(pilot)
        assert shows(reader, key) and reader.loaded is not None
        assert fetched(server) == [(where.folder, (where.uid,))] and stored() == [(where.uid,)]
        password = REFUSED if how == "ctrl+r" else CHANGED
        # The sync's, the reader's, and the read mark's, which logs in as they do (#238).
        assert logins.tried("work") == [REFUSED, password, password, password]
        assert logins.writes("work") == [password]
        assert refusals(app) == [WORK_REFUSED]


def archive_garden(backends: Backends, server: FakeImapServer, numbers: range) -> None:
    """Archive some of the made conversation's messages, by their numbers, before the app
    starts, as an archive another connection made would."""
    with closing(connect(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        ids = [
            cache.execute(
                "SELECT id FROM server_messages WHERE message_id = ?",
                (f"<garden-{number}@example.com>",),
            ).fetchone()[0]
            for number in numbers
        ]
        vault = open_vault(backends.default_vault, create=True, check_mounts=False)
        with closing(vault.open_db()) as vault_db:
            done = archive(server, cache, vault, vault_db, "work", select={"ids": ids})
    assert done is not None and done.total == len(ids)


async def test_a_conversation_opens_each_refused_message_again_and_no_more(tmp_path: Path) -> None:
    """The thread view shows a conversation of 50 messages while the account's login is
    refused: the ten in the vault open from there, and the other 40, only on the server, show as
    refused. Once ctrl+r's login works, each of the 40 opens again with no key, once, through
    one login, the reader's own, and none of the ten is opened again: 40 fetches, fewer than the
    conversation's 50 messages (#155).

    ctrl+r's sync waits at the server meanwhile, and the poll is off: the end of either reads
    the conversation again (#165), which would cut the opening short, as it does any, and open
    the message under way a second time."""
    server = garden_server()
    garden = made_backends(tmp_path / "garden", server)
    archive_garden(garden, server, range(0, LENGTH - 1, 5))  # Ten, but not the row's own.
    refusing, tried = True, []

    def log_in(account: Account, *, password: str | None = None) -> ImapSession:
        del password
        tried.append(account.id)
        if refusing:
            raise ImapLoginError(f"{account.host} refused the login: [AUTHENTICATIONFAILED] no")
        return server.connect()

    app = app_of(dataclasses.replace(garden, open_session=log_in, read_password=lambda _: REFUSED))
    app.poll_seconds = 3600.0
    reached, released = threading.Event(), threading.Event()

    def hold() -> None:  # Longer than the test waits for the opens, so its own wait says so.
        reached.set()
        assert released.wait(60), "the test never let ctrl+r's sync go"

    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        reader = app.query_one(ReaderPane)
        assert reader.in_conversation and len(reader.members) == LENGTH

        def results() -> list[Loaded | Problem | None]:
            return [reader._opened.get((one.kind, one.id)) for one in reader.members]

        def origins() -> list[Origin]:
            return [one.opened.origin for one in results() if isinstance(one, Loaded)]

        refused = [one for one in results() if isinstance(one, Problem)]
        assert len(refused) == LENGTH - 10 and {one.refused for one in refused} == {"work"}
        assert origins() == [Origin.VAULT] * 10 and tried == ["work"]
        refusing = False  # The provider lets the account in again.
        server.calls.clear()
        server.before("list_folders", hold)  # ctrl+r's sync, once its login has worked.
        try:
            await pilot.press("ctrl+r")
            await until(reached.is_set, "ctrl+r's sync at the server")
            await until(lambda: len(origins()) == LENGTH, "every message opened", seconds=30)
            assert len(fetched(server)) == LENGTH - 10
        finally:
            released.set()
        await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
        await settle(pilot, seconds=30)
        assert sorted(origins()) == sorted([Origin.SERVER] * (LENGTH - 10) + [Origin.VAULT] * 10)
        assert len(fetched(server)) == len(set(fetched(server))) == LENGTH - 10  # Each once.
        assert tried == ["work"] * 3  # Refused; then ctrl+r's, and the reader's own.
        assert all(card.filled for card in cards(app)) and WORK_PROBLEM not in says(app)


@pytest.mark.parametrize("to", [Place.SERVER_ONLY, Place.IN_VAULT])
async def test_a_row_left_before_the_refusal_ends_isnt_opened_again(
    demo: DemoMailbox, to: Place
) -> None:
    """The reader shows a message of work's that is only on the server as refused, then moves on
    to another before ctrl+r's login ends the refusal: nothing is opened for the row left
    behind, which isn't fetched. The message the reader shows then opens again if it too showed
    as refused, and one in the vault, open already, isn't opened again (#155)."""
    logins = Logins(demo, refused="work")
    app = live_app(demo, backends=logins.backends())
    server = demo.servers["work"]
    async with app.run_test(size=SIZE) as pilot:
        await work_refused(app)
        await to_folder(pilot, app, "work", "INBOX")
        assert refused_here(await open_row(app, listed(app, Place.SERVER_ONLY)[0]))
        shown = listed(app, to)[0]
        reader = await open_row(app, shown)
        reopened = to is Place.SERVER_ONLY
        assert refused_here(reader) is reopened
        server.calls.clear()
        logins.refused.clear()  # The provider lets the account in again.
        await pilot.press("ctrl+r")
        await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
        await until(lambda: reader.loaded is not None, "the message shown, open")
        await settle(pilot)
        assert shows(reader, shown) and reader.loaded is not None
        where = where_of(demo, shown)
        assert fetched(server) == ([(where.folder, (where.uid,))] if reopened else [])
        assert logins.tried("work") == [REFUSED, REFUSED, *([REFUSED] if reopened else [])]


async def test_keys_answer_while_the_login_that_opens_it_again_is_made(demo: DemoMailbox) -> None:
    """Once ctrl+r's login ends work's refusal, the reader's own login, which opens again the
    message it showed as refused, is held at the server: meanwhile the reader says it is
    fetching the message, and the UI thread is free, as keys answer at once. Once the server
    answers, the message shows (#155, D6)."""
    logins = Logins(demo, refused="work")
    app = live_app(demo, backends=logins.backends())
    reached, released = threading.Event(), threading.Event()

    def hold(account: Account) -> None:
        if account.id == "work" and "work" not in app.logins.refused:  # Once the refusal ends.
            reached.set()
            assert released.wait(30), "the test never let the reader's login go"

    async with app.run_test(size=SIZE) as pilot:
        await work_refused(app)
        await to_folder(pilot, app, "work", "INBOX")
        key = listed(app, Place.SERVER_ONLY)[0]
        reader = await open_row(app, key)
        assert refused_here(reader)
        logins.hold = hold
        logins.refused.clear()  # The provider lets the account in again.
        try:
            await pilot.press("ctrl+r")
            await until(reached.is_set, "the reader's login at the server")
            await until(lambda: FETCHING in says(app), "the reader fetching it")
            assert reader.problem is None and logins.tried("work") == [REFUSED] * 3
            for step, pane in (("l", MessageList), ("h", Sidebar)):
                pressed = time.monotonic()
                await pilot.press(step)
                await until(lambda p=pane: isinstance(app.focused, p), f"{step} to move")
                assert time.monotonic() - pressed < 1
        finally:
            released.set()
        await until(lambda: reader.loaded is not None, "the message")
        assert shows(reader, key) and reader.loaded.opened.origin is Origin.SERVER
        assert logins.tried("work") == [REFUSED] * 3


async def test_a_refusal_that_ends_while_a_message_opens_still_opens_it_again(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ctrl+r's login ends work's refusal while the reader's open of a message of work's, which
    the refusal kept from the server, is still on its thread worker: the news of the login
    comes first, and finds nothing shown as refused. Once the reader is given the message's
    refusal, it opens the message again, as the refusal is over (#155)."""
    logins = Logins(demo, refused="work")
    app = live_app(demo, backends=logins.backends())
    read, reached, released = app._read_message, threading.Event(), threading.Event()
    armed = False

    def held(where: Where, wanted: Callable[[], bool]) -> Loaded | Problem | None:
        result = read(where, wanted)
        if armed and isinstance(result, Problem) and not released.is_set():
            reached.set()
            assert released.wait(30), "the test never let the open go"
        return result

    monkeypatch.setattr(app, "_read_message", held)
    async with app.run_test(size=SIZE) as pilot:
        await work_refused(app)
        await to_folder(pilot, app, "work", "INBOX")
        await settle(pilot)
        key = listed(app, Place.SERVER_ONLY)[0]
        reader = app.query_one(ReaderPane)
        armed = True
        index, row = next(
            (n, row)
            for n, row in enumerate(rows_shown(app))
            if row is not None and (row.kind, row.id) == key
        )
        app.query_one(MessageList).move_to(index)
        try:
            await until(reached.is_set, "the open, refused, on its thread worker")
            logins.refused.clear()  # The provider lets the account in again.
            await pilot.press("ctrl+r")
            await until(lambda: "sync" not in app.jobs, "ctrl+r's sync, and its login's news")
            assert "work" not in app.logins.refused
            assert reader.row is row and reader.problem is None and reader.loaded is None
        finally:
            released.set()
        await until(lambda: reader.loaded is not None, "the message, opened again")
        # The same row, not one the list announced again: the refusal opened it again.
        assert reader.row is row and reader.loaded.opened.origin is Origin.SERVER
        assert logins.tried("work") == [REFUSED] * 3


# --- Mail-archive's own refusals (#271) ----------------------------------------------------------

#: What the reader says of a message of work's it can't open while mail-archive refuses work's
#: login itself, sending nothing, as its password holds a character mail-archive can't send; and
#: what the notification of that refusal says after the IMAP adapter's words (#271).
WORK_UNSENDABLE = (
    "mail-archive didn't send Work's login, as its username or password holds a character "
    "mail-archive can't send, so it isn't tried again until its password changes; ctrl+r tries "
    "again"
)
UNSENDABLE_THEN = (
    "Syncs on their own won't log in to it until its password changes; ctrl+r tries again."
)


async def cant_log_in(app: MailArchiveApp) -> StatusBar:
    """Wait until the status bar says work can't be logged in to, and the first sync has ended.

    Returns:
        The status bar.
    """
    status = app.query_one(StatusBar)
    await until(lambda: status.live == "Work: can't log in", "work's note in the status bar")
    await until(lambda: "sync" not in app.jobs, "the first sync")
    return status


@pytest.mark.parametrize("holds", list(UNSENDABLE_PASSWORDS))
async def test_a_login_mail_archive_cant_send_for_what_it_holds_is_said_as_its_own(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch, holds: str
) -> None:
    """Work's password holds a control character, or a NUL, which mail-archive can't send:
    nothing of work's login goes to its server, and the syncs on their own don't try it again.
    The status bar says work can't be logged in to, as for a login its server offers no way to
    send (#153); the reader, opening work's mail that is only on the server, says that
    mail-archive didn't send the login, and that a changed password mends it, in the words the
    archive and the writes say too; the notification keeps its words, the IMAP adapter's, and
    says a changed password mends it; and nothing says the server refused it (#271)."""
    password = UNSENDABLE_PASSWORDS[holds]
    logins = Logins(demo)
    logins.passwords["work"] = password
    app = live_app(demo, backends=logins.backends())
    error = unsendable(monkeypatch, account_of(app, "work"), password)
    logins.unsendable[password] = error
    async with app.run_test(size=SIZE) as pilot:
        status = await cant_log_in(app)
        assert app.start_sync(app.config.accounts, automatic=True)  # As every sync_minutes.
        await until(lambda: "sync" not in app.jobs, "an automatic sync")
        await to_folder(pilot, app, "work", "INBOX")
        reader = await open_row(app, listed(app, Place.SERVER_ONLY)[0])
        problem = reader.problem
        assert problem is not None and problem.refused == "work" and reader.loaded is None
        assert problem.message == WORK_UNSENDABLE == app.logins.problem("work")
        await settle(pilot)
        assert f"Can't open this message: {WORK_UNSENDABLE}." in says(app)
        assert status.live == "Work: can't log in" and status.live_warning
        assert logins.tried("work") == [password]
        said = [one for one in notes(app) if "password changes" in one]
        assert said == [f"Work: {error}. {UNSENDABLE_THEN}"]
        assert not [one for one in notes(app) if "refused" in one]
        assert refusals(app) == [] and cant_send(app) == []


@pytest.mark.parametrize("kind", ["not offered", "control-character"])
async def test_a_message_mail_archives_own_refusal_kept_opens_by_itself_once_ctrl_r_logs_in(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """The reader shows a message of work's that is only on the server as refused by
    mail-archive itself, which sent nothing of work's login: as work's server offers no
    AUTH=PLAIN, which its password outside ASCII needs (#153), or as the password holds a
    control character. Once the server offers AUTH=PLAIN, or the password has changed, ctrl+r's
    login works, which ends that refusal as it ends one by the server, and the message opens
    with no key in between: fetched once, through one login of the reader's own (#155, #271)."""
    logins = Logins(demo)
    app = live_app(demo, backends=logins.backends())
    work = account_of(app, "work")
    if kind == "not offered":
        password = logins.passwords["work"] = NON_ASCII_PASSWORD
        logins.not_offered["work"] = not_offered(monkeypatch, work, NO_AUTH_PLAIN, password)
        words, then = WORK_NOT_OFFERED, password
    else:
        password = logins.passwords["work"] = UNSENDABLE_PASSWORDS[kind]
        logins.unsendable[password] = unsendable(monkeypatch, work, password)
        words, then = WORK_UNSENDABLE, CHANGED
    server = demo.servers["work"]
    async with app.run_test(size=SIZE) as pilot:
        status = await cant_log_in(app)
        await to_folder(pilot, app, "work", "INBOX")
        key = listed(app, Place.SERVER_ONLY)[0]
        reader = await open_row(app, key)
        problem = reader.problem
        assert problem is not None and problem.refused == "work" and problem.message == words
        where = where_of(demo, key)
        server.calls.clear()
        if kind == "not offered":
            del logins.not_offered["work"]  # As once the server offers AUTH=PLAIN.
        else:
            logins.passwords["work"] = CHANGED  # The keychain has one mail-archive can send.
        await pilot.press("ctrl+r")
        await until(lambda: shows(reader, key) and reader.loaded is not None, "the message")
        await until(lambda: status.live == "live", "work watched again")
        await until(lambda: not app.jobs, "ctrl+r's sync")
        await settle(pilot)
        assert shows(reader, key) and reader.loaded is not None
        assert reader.loaded.opened.origin is Origin.SERVER and words not in says(app)
        assert fetched(server) == [(where.folder, (where.uid,))]
        # Mail-archive's own refusal as the app started, then ctrl+r's login, and the reader's.
        assert logins.tried("work") == [password, then, then]
        assert "work" not in app.logins.refused and not app.logins.refused.unsent("work")


# --- One read while it can't be read (#236) ------------------------------------------------------

#: What reading work's password says while work's password_cmd fails: the command's label and
#: the problem, in credentials.py's words (#236).
CMD_FAILED = (
    "password_cmd for account 'work' exited with status 3. Run it in a terminal to see why; "
    "mail-archive never shows its output, which may hold the password"
)

#: What the reader says of each of work's messages that are only on the server meanwhile, then
#: which key reads the password again (#272).
WORK_CMD_FAILED = f"can't log in: {CMD_FAILED}{READS_AGAIN}"

#: What the stand-in password_cmd prints before it fails, which nothing may show. Not a password.
PRINTED = "printed-" + "Kq8vN3"


def failing_password_cmd(root: Path) -> tuple[str, Path]:
    """A stand-in for a password_cmd that fails, as a password manager's does while it is
    locked: it notes each run in a file, prints something, and exits with status 3.

    Returns:
        Its command line, and the file its runs are noted in.
    """
    runs, script = root / "runs", root / "failing-password"
    script.write_text(f"#!/bin/sh\necho run >> {shlex.quote(str(runs))}\necho {PRINTED}\nexit 3\n")
    script.chmod(0o700)
    return shlex.quote(str(script)), runs


def runs_of(runs: Path) -> int:
    """How many times the stand-in password_cmd has run."""
    return len(runs.read_text().splitlines()) if runs.exists() else 0


async def test_a_conversations_messages_run_a_failing_password_cmd_once(tmp_path: Path) -> None:
    """The thread view opens a conversation's 50 messages, only on the server, one after
    another: with the account's password_cmd failing, that runs it once for them all, not once
    each, and the reader says why for each message, in the command's words, then which key
    reads the password again (#272), never what it printed. Nothing logs in. Once the read's
    wait is over, opening the conversation again runs the command once more (#236)."""
    command, runs = failing_password_cmd(tmp_path)
    garden = made_backends(tmp_path / "garden", garden_server())
    with garden.config_path.open("a") as config:  # Work's table is the file's last.
        config.write(f"password_cmd = {json.dumps(command)}\n")
    tried = []

    def log_in(account: Account, *, password: str | None = None) -> ImapSession:
        del password
        tried.append(account.id)
        raise AssertionError("nothing logs in without a password")

    app = app_of(dataclasses.replace(garden, open_session=log_in, read_password=get_password))
    assert [account.password_cmd for account in app.config.accounts] == [command]
    app.logins.refused.clock = clock = Clock()
    async with app.run_test(size=SIZE) as pilot:
        reader, messages = app.query_one(ReaderPane), app.query_one(MessageList)
        for step in range(2):
            await settle(pilot, seconds=30)
            assert reader.in_conversation and len(reader.members) == LENGTH
            opened = [reader._opened.get((one.kind, one.id)) for one in reader.members]
            assert all(
                isinstance(one, Problem) and one.message == WORK_CMD_FAILED for one in opened
            )
            assert runs_of(runs) == step + 1 and tried == []
            messages.move_to(1)  # A message on its own, answered from the same read.
            await settle(pilot)
            assert reader.problem == Problem(WORK_CMD_FAILED)
            assert f"Can't open this message: {WORK_CMD_FAILED}." in says(app)
            clock.advance(REREAD_AFTER)
            messages.move_to(0)  # The conversation, opened again.
        await settle(pilot, seconds=30)
        assert runs_of(runs) == 3 and tried == []
        assert PRINTED not in says(app)


async def test_ctrl_r_has_the_readers_next_login_read_while_the_watcher_is_connected(
    demo: DemoMailbox,
) -> None:
    """Work's watcher keeps the connection it made as the app started when work's password can
    no longer be read, as when a password manager locks: the reader's first login for a message
    only on the server fails to read it, and says why. Once it can be read again, ctrl+r's sync
    borrows the watcher's connection, logging in to nothing, so it reads nothing; but ctrl+r has
    the next login read the password, rather than answer from the failed read for the rest of
    its half-minute (#236): the reader's own, which opens the message it shows again as the
    sync ends (#266). The reader's next message opens through that login's session, reading
    nothing."""
    logins = Logins(demo)
    app = live_app(demo, backends=logins.backends())
    app.logins.refused.clock = Clock()  # Within the failed read's wait all through.
    async with app.run_test(size=SIZE) as pilot:
        await started(pilot, app)
        assert logins.tried("work") == [TAKEN]  # The watcher's, whose connection stays.
        logins.missing.add("work")  # The password manager locks.
        await to_folder(pilot, app, "work", "INBOX")
        first, second = listed(app, Place.SERVER_ONLY)[:2]
        reader = await open_row(app, first)
        assert reader.problem == Problem(f"can't log in: {WORK_MISSING}{READS_AGAIN}")
        logins.missing.clear()  # Unlocked again.
        reads = logins.reads("work")
        await pilot.press("ctrl+r")
        await until(lambda: reader.loaded is not None, "the first, opened again")
        await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
        assert shows(reader, first) and reader.loaded is not None
        assert reader.loaded.opened.origin is Origin.SERVER
        # One read, the reader's login's, opening the first again: the sync's read nothing.
        assert logins.reads("work") == reads + 1 and logins.tried("work") == [TAKEN, TAKEN]
        reader = await open_row(app, second)
        assert reader.loaded is not None and reader.loaded.opened.origin is Origin.SERVER
        assert logins.reads("work") == reads + 1 and logins.tried("work") == [TAKEN, TAKEN]


# --- A password back ends the watcher's wait (#221) ----------------------------------------------


async def test_once_a_password_is_back_the_readers_login_ends_the_watchers_wait(
    demo: DemoMailbox,
) -> None:
    """While work's password can't be had, its watcher waits, reading it no more, and the status
    bar names work. Once the keychain has it again, and the failed read's half-minute is over
    (#236), opening a message of work's that is neither archived nor cached logs the reader in,
    which ends the watcher's wait: the watcher logs in on its own, the status bar says live, and
    new mail in work's INBOX comes in without a key, with no sync run. Each login reads the
    password once, the reader's and then the watcher's, and the reader keeps its own (#221)."""
    logins, clock = Logins(demo), Clock()
    logins.missing.add("work")
    app = live_app(demo, backends=logins.backends())
    app.logins.refused.clock = clock
    async with app.run_test(size=SIZE) as pilot:
        assert app.live is not None
        live, status = app.live, app.query_one(StatusBar)
        await until(lambda: status.live == WORK_WAITING, "work named in the status bar")
        await until(lambda: "sync" not in app.jobs, "the first sync")
        await to_folder(pilot, app, "work", "INBOX")
        key = listed(app, Place.SERVER_ONLY)[0]
        reads = logins.reads("work")
        await pilot.pause(2 * live.first_backoff)  # A watcher that tried again would have read.
        assert logins.reads("work") == reads and logins.tried("work") == []
        server = demo.servers["work"]
        sweeps = server.calls.count("status", folder="Archive")  # Only a sweep looks there.
        logins.missing.clear()  # As once the keychain is unlocked,
        clock.advance(REREAD_AFTER)  # and the failed read's half-minute is over.
        reader = await open_row(app, key)
        assert reader.loaded is not None and reader.loaded.opened.origin is Origin.SERVER
        await until(lambda: status.live == "live", "work watched again")
        server.add_message("INBOX", note(906))  # Only IDLE can bring it in now.
        cache_path = demo.backends.data_dir / CACHE_FILE
        await until(lambda: "Note 906" in subjects(cache_path, "work", "INBOX"), "work's new mail")
        await pilot.pause()
        assert server.calls.count("status", folder="Archive") == sweeps and "sync" not in app.jobs
        assert logins.tried("work") == [TAKEN, TAKEN]  # The reader's, then the watcher's own.
        assert logins.reads("work") == reads + 2
        assert no_live_updates(app) == [WORK_NO_PASSWORD]


# --- Opened again once the password can be had (#266) --------------------------------------------

#: What the reader says of a message of work's that is only on the server while work's keychain
#: has no password for it, in the words of the tests' logins (#236), then which key reads the
#: password again (#272).
WORK_CANT_LOG_IN = f"can't log in: {WORK_MISSING}{READS_AGAIN}"


def kept_for_password(reader: ReaderPane, account: str = "work") -> bool:
    """Whether the reader says that an account's password couldn't be had, work's by default,
    of a message it opens again once it can be (#266)."""
    problem = reader.problem
    return (
        problem is not None
        and problem == Problem(WORK_CANT_LOG_IN)
        and problem.no_password == account
    )


def stood_in(demo: DemoMailbox, logins: Logins, *, live: bool) -> MailArchiveApp:
    """The app on a demo with the test's logins, with live updates or without, on a clock that
    stands still, so that a read that failed stands all through (#236).

    Returns:
        The app, not yet running.
    """
    backends = logins.backends()
    app = live_app(demo, backends=backends) if live else app_on(demo, backends=backends)
    app.logins.refused.clock = Clock()
    return app


async def unread_open(
    pilot: Pilot[None], app: MailArchiveApp, logins: Logins, *, live: bool
) -> Key:
    """Have work's keychain lose work's password, with work's watcher connected if the app has
    live updates; open work's INBOX, then a message of it that is only on the server, which says
    why it isn't open.

    Returns:
        The message.
    """
    if live:
        await started(pilot, app)  # Work's watcher connected, as the app started.
        logins.missing.add("work")  # The keychain locks; the watcher's connection stays.
    else:
        logins.missing.add("work")
        await settle(pilot)
    await to_folder(pilot, app, "work", "INBOX")
    key = listed(app, Place.SERVER_ONLY)[0]
    reader = await open_row(app, key)
    assert kept_for_password(reader)
    assert f"Can't open this message: {WORK_CANT_LOG_IN}." in says(app)
    return key


@pytest.mark.parametrize("live", [True, False], ids=["live", "without-live-updates"])
async def test_ctrl_r_opens_a_message_whose_password_couldnt_be_had(
    demo: DemoMailbox, live: bool
) -> None:
    """A message of work's that is only on the server says why it isn't open while work's
    keychain has no password for it. Once the keychain has it again, ctrl+r opens it with no
    other key, fetched once, through the reader's own login (#266). With live updates, ctrl+r's
    sync borrows the connection work's watcher made as the app started, reading nothing, so the
    reader's login, as the sync ends, is the one that reads the password; without, the sync's
    own login reads it, and works, which opens the message."""
    logins = Logins(demo)
    app, server = stood_in(demo, logins, live=live), demo.servers["work"]
    async with app.run_test(size=SIZE) as pilot:
        key = await unread_open(pilot, app, logins, live=live)
        reader = app.query_one(ReaderPane)
        where, tried, reads = where_of(demo, key), logins.tried("work"), logins.reads("work")
        server.calls.clear()
        logins.missing.clear()  # The keychain has it again.
        await pilot.press("ctrl+r")
        await until(lambda: shows(reader, key) and reader.loaded is not None, "the message")
        await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
        await settle(pilot)
        assert shows(reader, key) and reader.loaded is not None
        assert reader.loaded.opened.origin is Origin.SERVER and WORK_MISSING not in says(app)
        assert fetched(server) == [(where.folder, (where.uid,))]
        # With live updates, the reader's login alone; without, the sync's, then the reader's.
        logged_in = [TAKEN] if live else [TAKEN, TAKEN]
        assert logins.tried("work") == tried + logged_in
        assert logins.reads("work") == reads + len(logged_in)


@pytest.mark.parametrize("live", [True, False], ids=["live", "without-live-updates"])
async def test_while_the_password_cant_be_had_ctrl_r_has_it_read_once(
    demo: DemoMailbox, live: bool
) -> None:
    """While work's keychain still has no password for it, ctrl+r has it read once, as before
    (#236): with live updates, ctrl+r's sync borrows the watcher's connection, reading nothing,
    so the reader's own login reads it as the sync ends, opening the message again, which says
    why once more; without, the sync's own login reads it, and the message, which that read
    answers, isn't opened again. Nothing logs in, and nothing reads it after that (#266)."""
    logins = Logins(demo)
    app = stood_in(demo, logins, live=live)
    async with app.run_test(size=SIZE) as pilot:
        await unread_open(pilot, app, logins, live=live)
        reader = app.query_one(ReaderPane)
        problem, tried, reads = reader.problem, logins.tried("work"), logins.reads("work")
        await pilot.press("ctrl+r")
        await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
        if live:
            await until(
                lambda: reader.problem is not problem and kept_for_password(reader),
                "the message, opened again",
            )
        await settle(pilot)
        assert kept_for_password(reader) and (reader.problem is problem) is not live
        assert logins.reads("work") == reads + 1 and logins.tried("work") == tried


async def test_an_automatic_syncs_login_opens_it_once_the_password_can_be_had(
    demo: DemoMailbox,
) -> None:
    """While work's keychain has no password for it, its watcher waits for one, and a message of
    work's that is only on the server says why it isn't open. Once the keychain has it again, an
    automatic sync within the half-minute of the read that failed answers from that read,
    reading nothing, and opens nothing (#236); the first once that half-minute is over reads it,
    and its login works, which opens the message with no key, fetched once, through the
    reader's own login (#266)."""
    logins, clock = Logins(demo), Clock()
    logins.missing.add("work")
    app = live_app(demo, backends=logins.backends())
    app.logins.refused.clock = clock
    server = demo.servers["work"]
    async with app.run_test(size=SIZE) as pilot:
        status = app.query_one(StatusBar)
        await until(lambda: status.live == WORK_WAITING, "work named in the status bar")
        await until(lambda: "sync" not in app.jobs, "the first sync")
        await to_folder(pilot, app, "work", "INBOX")
        key = listed(app, Place.SERVER_ONLY)[0]
        reads = logins.reads("work")
        reader = await open_row(app, key)
        assert kept_for_password(reader) and logins.reads("work") == reads  # Answered.
        problem, where = reader.problem, where_of(demo, key)
        server.calls.clear()
        logins.missing.clear()  # The keychain has it again,
        assert app.start_sync(app.config.accounts, automatic=True)  # within the half-minute.
        await until(lambda: "sync" not in app.jobs, "the automatic sync")
        await settle(pilot)
        assert reader.problem is problem and logins.reads("work") == reads
        clock.advance(REREAD_AFTER)  # The read's half-minute is over.
        assert app.start_sync(app.config.accounts, automatic=True)  # As every sync_minutes.
        await until(lambda: shows(reader, key) and reader.loaded is not None, "the message")
        await until(lambda: "sync" not in app.jobs, "the automatic sync")
        await until(lambda: status.live == "live", "work watched again")
        await settle(pilot)
        assert shows(reader, key) and reader.loaded is not None
        assert reader.loaded.opened.origin is Origin.SERVER
        assert fetched(server) == [(where.folder, (where.uid,))]
        assert logins.tried("work") == [TAKEN, TAKEN]  # The sync's, then the reader's own.
        assert logins.reads("work") == reads + 2


async def test_a_conversation_opens_each_message_its_password_kept_again_and_no_more(
    tmp_path: Path,
) -> None:
    """The thread view shows a conversation of 50 messages while the account's keychain has no
    password for it: the ten in the vault open from there, and the other 40, only on the
    server, say why, from one read. Once the keychain has it again, ctrl+r's login works, and
    each of the 40 opens again with no key, once, through one login, the reader's own, and none
    of the ten is opened again: 40 fetches, fewer than the conversation's 50 messages (#266).

    ctrl+r's sync waits at the server meanwhile, and the poll is off, as in #155's test: the end
    of either reads the conversation again (#165), which would cut the opening short."""
    server = garden_server()
    garden = made_backends(tmp_path / "garden", server)
    archive_garden(garden, server, range(0, LENGTH - 1, 5))  # Ten, but not the row's own.
    missing, reads, tried = True, [], []

    def read(account: Account) -> str:
        reads.append(account.id)
        if missing:
            raise CredentialError(f"the keychain has no password for account {account.id!r}")
        return TAKEN

    def log_in(account: Account, *, password: str | None = None) -> ImapSession:
        del password
        tried.append(account.id)
        return server.connect()

    app = app_of(dataclasses.replace(garden, open_session=log_in, read_password=read))
    app.poll_seconds = 3600.0
    app.logins.refused.clock = Clock()  # Within the failed read's wait all through.
    reached, released = threading.Event(), threading.Event()

    def hold() -> None:  # Longer than the test waits for the opens, so its own wait says so.
        reached.set()
        assert released.wait(60), "the test never let ctrl+r's sync go"

    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        reader = app.query_one(ReaderPane)
        assert reader.in_conversation and len(reader.members) == LENGTH

        def results() -> list[Loaded | Problem | None]:
            return [reader._opened.get((one.kind, one.id)) for one in reader.members]

        def origins() -> list[Origin]:
            return [one.opened.origin for one in results() if isinstance(one, Loaded)]

        kept = [one for one in results() if isinstance(one, Problem)]
        assert len(kept) == LENGTH - 10 and {one.no_password for one in kept} == {"work"}
        assert {one.message for one in kept} == {WORK_CANT_LOG_IN}
        assert origins() == [Origin.VAULT] * 10 and reads == ["work"] and tried == []
        missing = False  # The keychain has it again.
        server.calls.clear()
        server.before("list_folders", hold)  # ctrl+r's sync, once its login has worked.
        try:
            await pilot.press("ctrl+r")
            await until(reached.is_set, "ctrl+r's sync at the server")
            await until(lambda: len(origins()) == LENGTH, "every message opened", seconds=30)
            assert len(fetched(server)) == LENGTH - 10
        finally:
            released.set()
        await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
        await settle(pilot, seconds=30)
        assert sorted(origins()) == sorted([Origin.SERVER] * (LENGTH - 10) + [Origin.VAULT] * 10)
        assert len(fetched(server)) == len(set(fetched(server))) == LENGTH - 10  # Each once.
        assert tried == ["work"] * 2  # ctrl+r's, then the reader's own.
        assert reads == ["work"] * 3  # The first message's, which failed; then those two.
        assert all(card.filled for card in cards(app)) and WORK_MISSING not in says(app)


@pytest.mark.parametrize("to", [Place.SERVER_ONLY, Place.IN_VAULT])
async def test_a_row_left_before_the_password_can_be_had_isnt_opened_again(
    demo: DemoMailbox, to: Place
) -> None:
    """The reader shows a message of work's that is only on the server as not open, work's
    keychain having no password for it, then moves on to another before ctrl+r has the password
    read: nothing is opened for the row left behind, which isn't fetched. The message the reader
    shows then opens again if the password kept it too, and one in the vault, open already,
    isn't opened again, and logs nothing in (#266)."""
    logins = Logins(demo)
    app, server = stood_in(demo, logins, live=True), demo.servers["work"]
    async with app.run_test(size=SIZE) as pilot:
        await unread_open(pilot, app, logins, live=True)
        shown = listed(app, to)[0]
        reader = await open_row(app, shown)
        reopened = to is Place.SERVER_ONLY
        assert kept_for_password(reader) is reopened
        tried = logins.tried("work")
        server.calls.clear()
        logins.missing.clear()  # The keychain has it again.
        await pilot.press("ctrl+r")
        await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
        await until(lambda: reader.loaded is not None, "the message shown, open")
        await settle(pilot)
        assert shows(reader, shown) and reader.loaded is not None
        where = where_of(demo, shown)
        assert fetched(server) == ([(where.folder, (where.uid,))] if reopened else [])
        assert logins.tried("work") == tried + ([TAKEN] if reopened else [])


@pytest.mark.parametrize("how", ["a login", "no news"])
async def test_an_open_given_its_password_problem_after_a_login_worked_opens_again(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """ctrl+r's sync logs in to work, and works, while the reader's open of a message of work's,
    which work's missing password kept from the server, is still on its thread worker: the news
    of the login comes first, and finds nothing to open again. Once the reader is given the
    message's problem, it opens the message again, as a login worked since its open began. With
    no such news meanwhile, it doesn't, though the reads were forgotten, as reading the config
    again has them be, and the next login would read the password: nothing reads it more often
    than before (#266)."""
    logins = Logins(demo)
    logins.missing.add("work")
    app = stood_in(demo, logins, live=False)
    read, reached, released = app._read_message, threading.Event(), threading.Event()
    armed = False

    def held(where: Where, wanted: Callable[[], bool]) -> Loaded | Problem | None:
        result = read(where, wanted)
        if armed and isinstance(result, Problem) and not released.is_set():
            reached.set()
            assert released.wait(30), "the test never let the open go"
        return result

    monkeypatch.setattr(app, "_read_message", held)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, "work", "INBOX")
        await settle(pilot)
        key = listed(app, Place.SERVER_ONLY)[0]
        reader = app.query_one(ReaderPane)
        armed = True
        index, row = next(
            (n, row)
            for n, row in enumerate(rows_shown(app))
            if row is not None and (row.kind, row.id) == key
        )
        app.query_one(MessageList).move_to(index)
        try:
            await until(reached.is_set, "the open, without its password, on its thread worker")
            reads = logins.reads("work")
            if how == "a login":
                logins.missing.clear()  # The keychain has it again.
                await pilot.press("ctrl+r")
                await until(lambda: "sync" not in app.jobs, "ctrl+r's sync, and its login's news")
                assert logins.tried("work") == [TAKEN]  # ctrl+r's sync's.
            else:
                app.logins.refused.forget_reads()  # As reading the config again does.
            assert reader.row is row and reader.problem is None and reader.loaded is None
        finally:
            released.set()
        if how == "a login":
            await until(lambda: reader.loaded is not None, "the message, opened again")
            # The same row, not one the list announced again: the login opened it again.
            assert reader.row is row and reader.loaded is not None
            assert reader.loaded.opened.origin is Origin.SERVER
            assert logins.tried("work") == [TAKEN, TAKEN]
        else:
            await until(lambda: reader.problem is not None, "the message's problem")
            await settle(pilot)
            assert reader.row is row and kept_for_password(reader)
            assert logins.reads("work") == reads and logins.tried("work") == []


# --- The key that reads the password again (#272) ------------------------------------------------

#: What reading work's password says while the keychain has none for it, in credentials.py's own
#: words, which advise adding the account again (#236).
KEYCHAIN_HAS_NONE = (
    "the keychain has no password for account 'work'; remove the account and add it again to "
    "store one"
)

#: What ends the reader's words for it with the sync action bound to f5 instead (#272).
F5_READS_AGAIN = "; f5 reads the password again, and opens this message if it can"


@pytest.mark.parametrize(
    ("source", "keys", "ending"),
    [
        ("keychain", 'sync = "f5"', F5_READS_AGAIN),
        ("password_cmd", 'sync = "f5"', F5_READS_AGAIN),
        ("keychain", 'go_to_sent = "ctrl+r"', ""),  # The sync action is left with no key.
    ],
    ids=["keychain", "password_cmd", "no-key"],
)
async def test_the_reader_names_the_key_that_reads_the_password_again(
    demo: DemoMailbox, tmp_path: Path, source: str, keys: str, ending: str
) -> None:
    """While work's password can't be had, as the keychain has none for it, or its password_cmd
    fails, a message of work's that is only on the server says why, in credentials.py's words,
    then which key reads the password again, as a refused login's words say which key tries
    again: the sync action's first, from the key table, here f5, never a key written in. With
    the sync action left with no key, nothing is added. What the command printed is never
    shown, and nothing logs in (#272)."""
    config = demo.backends.config_path
    if source == "password_cmd":  # Work's table is the file's last, until the keys come.
        command, _ = failing_password_cmd(tmp_path)
        config.write_text(config.read_text() + f"password_cmd = {json.dumps(command)}\n")
    add_keys(demo, keys)
    tried = []

    def log_in(account: Account, *, password: str | None = None) -> ImapSession:
        del password
        tried.append(account.id)
        raise AssertionError("nothing logs in without a password")

    backends = dataclasses.replace(demo.backends, open_session=log_in, read_password=get_password)
    app = app_on(demo, backends=backends)
    assert app.keys.keys_for("sync") == ((("f5",),) if ending else ())
    read = KEYCHAIN_HAS_NONE if source == "keychain" else CMD_FAILED
    why = f"can't log in: {read}{ending}"
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, "work", "INBOX")
        key = listed(app, Place.SERVER_ONLY)[0]
        reader = await open_row(app, key)
        assert reader.problem == Problem(why)
        assert reader.problem.no_password == where_of(demo, key).account  # Work's.
        await settle(pilot)
        assert f"Can't open this message: {why}." in says(app)
        assert PRINTED not in says(app) and tried == []
