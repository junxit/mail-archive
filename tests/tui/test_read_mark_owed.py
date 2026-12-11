"""The read mark that opening a message sets (D21) while another write runs, and while the
account's password can't be had (#407).

The TUI runs one write at a time. A read mark that a write already running keeps from starting
used to be dropped: ``s`` pressed while an unread message was still opening, as the star's login
outlasted the fetch, left it starred but unread, and so did ``j`` onto an unread message while
the read mark of the one before still ran. Now the mark is owed, one at a time, the reader's
message's, the list showing it read meanwhile, and is made once that write has ended, while it
is still wanted: the reader still shows the message, ``U`` hasn't taken it back, and the header
cache reads it unread. Made after ``s`` on its message, it goes on the undo stack under the star,
so that ``u`` right after takes back the star, as the user expects, and the next ``u`` the mark.

While the account's password can't be had, as ``RefusedLogins.last_read_failed()`` says without
reading anything, opening a message starts no read mark at all, as while its login is refused
(#318): nothing shows it read, no password is read, nothing is sent or said, and no other write
is turned away for it. Once a read of the password works, the next time the reader comes to the
message marks it read.

The tests hold a write's login at the server, as a slow server does, with
tests/tui/test_live.py's :class:`~tests.tui.test_live.Logins`, and hold the reader's read of a
message on its thread worker, as a slow fetch does.
"""

import threading
from collections.abc import Callable
from pathlib import Path

import pytest
from textual.pilot import Pilot

from mail_archive.config import Account
from mail_archive.core.listing import Row, Scope
from mail_archive.core.opening import Where
from mail_archive.core.state import Place
from mail_archive.demo import MIN_SIZE
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import writing
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import Loaded, Problem, ReaderPane
from mail_archive.tui.work import Job, Reporter
from tests.conftest import DEMO_SEED
from tests.core.test_logins import Clock
from tests.tui.helpers import SIZE, app_on, settle
from tests.tui.test_actions import to_folder
from tests.tui.test_live import Logins, until
from tests.tui.test_read_mark_waits import (
    came_to,
    held,
    place_of,
    seen_in_cache,
    turned_away,
    vault_row,
)
from tests.tui.test_read_mark_waits import unread_in_vault as unread_with_a_file
from tests.tui.test_reader_logins import Key, listed, open_row, rows_shown
from tests.tui.test_write_logins import Said
from tests.tui.test_writes import cached_flags, done, server_flags, uid_of

#: The demo's plain IMAP account, whose INBOX the tests open.
WORK = "work"

#: What U says as it takes back a read mark that hasn't reached the server.
TAKEN_BACK = "Left it unread: its read mark hadn't reached the server yet."


@pytest.fixture
def demo(tmp_path: Path) -> DemoMailbox:
    """A small demo of the test's own, whose servers its writes change.

    Returns:
        The demo, built.
    """
    built = DemoMailbox(tmp_path / "demo", size=MIN_SIZE, seed=DEMO_SEED)
    built.build()
    return built


class HeldLogin:
    """Holds the next login once armed, at the server, before its answer, until the test lets
    it go: a write's login to a slow server.

    Attributes:
        armed: Whether the next login is to be held; it holds one, then disarms.
        reached: Set once a login is held.
        opened: Set to let it go.
    """

    def __init__(self) -> None:
        """Make the hold, disarmed."""
        self.armed = False
        self.reached = threading.Event()
        self.opened = threading.Event()
        self._lock = threading.Lock()

    def hold(self, account: Account) -> None:
        """Hold a login, on its thread, if the hold is armed."""
        del account
        with self._lock:
            held, self.armed = self.armed, False
        if held:
            self.reached.set()
            assert self.opened.wait(30), "the test never let the login go"


class HeldRead:
    """Holds the reader's next read of a message once armed, on its thread worker, until the
    test lets it go: a slow fetch.

    Attributes:
        armed: Whether the next read is to be held; it holds one, then disarms.
        reached: Set once a read is held.
        opened: Set to let it go.
    """

    def __init__(self, app: MailArchiveApp, monkeypatch: pytest.MonkeyPatch) -> None:
        """Hold an app's reads, once armed."""
        self.armed = False
        self.reached = threading.Event()
        self.opened = threading.Event()
        read = app._read_message

        def held(where: Where, wanted: Callable[[], bool]) -> Loaded | Problem | None:
            result = read(where, wanted)
            if self.armed:
                self.armed = False
                self.reached.set()
                assert self.opened.wait(30), "the test never let the read go"
            return result

        monkeypatch.setattr(app, "_read_message", held)


def writes_started(app: MailArchiveApp, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Count the jobs an app starts, by their kinds, as they start.

    Returns:
        The kinds, in order, which the test may clear.
    """
    started: list[str] = []
    start_job = app.start_job

    def counted(job: Job, body: Callable[[Reporter], None]) -> None:
        started.append(job.kind)
        start_job(job, body)

    monkeypatch.setattr(app, "start_job", counted)
    return started


async def on_work_inbox(pilot: Pilot[None], app: MailArchiveApp) -> None:
    """Open work's INBOX, with the list's keys, and wait for the read mark of the message the
    reader shows first, if any, so that the test's own writes have the write slot to
    themselves."""
    await settle(pilot)
    await to_folder(pilot, app, WORK, "INBOX")
    await pilot.press("l")
    await settle(pilot)
    await done(pilot, app)


def unread_in_vault(app: MailArchiveApp) -> list[Key]:
    """The unread messages work's INBOX lists alone in the vault, top to bottom, but the one the
    reader shows: each opens from its file, with no login, and opening it marks it read."""
    keys = set(listed(app, Place.IN_VAULT))
    return [
        (row.kind, row.id)
        for row in rows_shown(app)
        if row is not None and row.unread and (row.kind, row.id) in keys
    ]


def row_of(app: MailArchiveApp, key: Key) -> Row:
    """The list's row of a message, as the list shows it now."""
    return next(row for row in rows_shown(app) if row is not None and (row.kind, row.id) == key)


def stores(demo: DemoMailbox) -> list[tuple[str | None, tuple[int, ...]]]:
    """Each UID STORE of flags work's server has taken, by folder and UIDs."""
    return [(call.folder, call.uids) for call in demo.servers[WORK].calls.matching("store_flags")]


def move_to(app: MailArchiveApp, key: Key) -> None:
    """Move the list's cursor to a message, as j or a click does: the reader comes to it."""
    rows = rows_shown(app)
    index = next(n for n, row in enumerate(rows) if row is not None and (row.kind, row.id) == key)
    app.query_one(MessageList).move_to(index)


async def opened(app: MailArchiveApp, key: Key) -> None:
    """Wait until the reader shows a message, opened."""
    reader = app.query_one(ReaderPane)

    def there() -> bool:
        row = reader.row
        return row is not None and (row.kind, row.id) == key and reader.loaded is not None

    await until(there, "the message, opened")


async def star_while_it_opens(
    pilot: Pilot[None], app: MailArchiveApp, read: HeldRead, login: HeldLogin, key: Key
) -> None:
    """Come to an unread message, whose opening's read the test holds; press s, whose job's
    login the test holds at the server; then let the read go, so that the message opens while
    the star's job runs, and wait until its read mark is owed, the list showing it read."""
    read.armed = True
    move_to(app, key)
    await until(read.reached.is_set, "the opening's read, held")
    login.armed = True
    await pilot.press("s")
    await until(login.reached.is_set, "the star's login, held at the server")
    read.opened.set()
    await opened(app, key)
    await until(lambda: not row_of(app, key).unread, "the message shown read, its mark owed")


async def test_s_while_an_unread_message_opens_leaves_it_starred_and_read(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With mark_read_on_open on, s is pressed on an unread message while it is still opening,
    and the message opens while the star's job runs, its login held at the server. The read
    mark, which that job keeps from starting, is owed: the list shows the message read, nothing
    goes to the server for it, and once the star's job has ended, one UID STORE sets \\Seen. The
    message ends starred and read on the server, in the header cache and in the list. The mark
    goes on the undo stack under the star: u right after takes the star off, the mark staying,
    and the next u leaves the message unread (#407)."""
    logins, login = Logins(demo), HeldLogin()
    logins.hold = login.hold
    app = app_on(demo, backends=logins.backends(), mark_read=True)
    read, said = HeldRead(app, monkeypatch), Said(app)
    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        key = unread_in_vault(app)[0]
        row = row_of(app, key)
        folder, uid = uid_of(demo, row)
        demo.servers[WORK].calls.clear()
        try:
            await star_while_it_opens(pilot, app, read, login, key)
            assert stores(demo) == []  # Nothing yet: the star's login is held.
        finally:
            read.opened.set()
            login.opened.set()
        await done(pilot, app)
        await until(lambda: len(stores(demo)) == 2, "the star, then the read mark")
        await done(pilot, app)
        assert stores(demo) == [(folder, (uid,)), (folder, (uid,))]
        assert {"\\Seen", "\\Flagged"} <= server_flags(demo, folder, uid)
        assert {"\\Seen", "\\Flagged"} <= cached_flags(demo, key[1])
        shown = row_of(app, key)
        assert not shown.unread and shown.starred
        assert [text for text in said.texts if "running already" in text] == []
        last = app.undo_stack.last
        assert last is not None and last.words == "Starred it"  # The user's own change, on top.
        await pilot.press("u")
        await done(pilot, app)
        assert server_flags(demo, folder, uid) >= {"\\Seen"}
        assert "\\Flagged" not in server_flags(demo, folder, uid)
        await pilot.press("u")
        await done(pilot, app)
        assert "\\Seen" not in server_flags(demo, folder, uid) and row_of(app, key).unread


async def test_u_while_the_read_mark_is_owed_leaves_the_message_unread(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In the same window, the read mark owed while the star's job runs, the list showing the
    message read: U takes the mark back, though a write runs, rather than be turned away as a
    change running already, the list showing the message unread at once; its own job, once the
    star's has ended, finds the message unread in the header cache, sends nothing, and says so.
    No read mark follows, and the message is starred and unread on the server and in the list
    (#407)."""
    logins, login = Logins(demo), HeldLogin()
    logins.hold = login.hold
    app = app_on(demo, backends=logins.backends(), mark_read=True)
    read, said = HeldRead(app, monkeypatch), Said(app)
    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        key = unread_in_vault(app)[0]
        folder, uid = uid_of(demo, row_of(app, key))
        demo.servers[WORK].calls.clear()
        said.texts.clear()
        try:
            await star_while_it_opens(pilot, app, read, login, key)
            await pilot.press("U")
            await until(lambda: row_of(app, key).unread, "the message shown unread again")
            assert said.texts == [], said.texts  # Not turned away: its job waits for the star.
        finally:
            read.opened.set()
            login.opened.set()
        await until(lambda: TAKEN_BACK in said.texts, "U's job, once the star's has ended")
        await done(pilot, app)
        await pilot.pause(0.3)
        await done(pilot, app)
        assert said.texts[-1] == TAKEN_BACK and not [t for t in said.texts if "running" in t]
        assert stores(demo) == [(folder, (uid,))]  # The star's alone.
        flags = server_flags(demo, folder, uid)
        assert "\\Flagged" in flags and "\\Seen" not in flags
        shown = row_of(app, key)
        assert shown.unread and shown.starred


@pytest.mark.parametrize("moves_on", [False, True], ids=["stays", "moves on"])
async def test_coming_to_an_unread_message_while_a_read_mark_runs_marks_it_once_that_ends(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch, moves_on: bool
) -> None:
    """The reader comes to an unread message, whose read mark's login the server holds, then to
    another unread one, as j does: its read mark is owed while the first one's job runs, and is
    made once that job has ended: one UID STORE each, the first's then the second's. Moved on to
    a third before then, the second one's mark is dropped, and the list shows it unread again:
    the third's is made instead, and the second stays unread (#407)."""
    logins, login = Logins(demo), HeldLogin()
    logins.hold = login.hold
    app = app_on(demo, backends=logins.backends(), mark_read=True)
    said = Said(app)
    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        first, second, third = unread_in_vault(app)[:3]
        places = [uid_of(demo, row_of(app, key)) for key in (first, second, third)]
        demo.servers[WORK].calls.clear()
        try:
            login.armed = True
            move_to(app, first)
            await until(login.reached.is_set, "the first one's read mark's login, held")
            move_to(app, second)
            await opened(app, second)
            await until(lambda: not row_of(app, second).unread, "the second shown read: owed")
            if moves_on:
                move_to(app, third)
                await opened(app, third)
                await until(lambda: row_of(app, second).unread, "the second shown unread again")
                await until(lambda: not row_of(app, third).unread, "the third shown read: owed")
            assert stores(demo) == []
        finally:
            login.opened.set()
        await until(lambda: len(stores(demo)) == 2, "the two read marks")
        await done(pilot, app)
        await pilot.pause(0.3)
        await done(pilot, app)
        made = third if moves_on else second
        left = second if moves_on else third
        made_at, left_at = (
            places[(first, second, third).index(made)],
            places[(first, second, third).index(left)],
        )
        assert stores(demo) == [(places[0][0], (places[0][1],)), (made_at[0], (made_at[1],))]
        assert "\\Seen" in server_flags(demo, *made_at) and not row_of(app, made).unread
        assert "\\Seen" not in server_flags(demo, *left_at) and row_of(app, left).unread
        assert [text for text in said.texts if "running already" in text] == []


async def test_a_late_read_mark_that_finds_the_vault_held_waits_for_it_as_any_does(
    demo: DemoMailbox,
) -> None:
    """m moves a message to Archive, its login held at the server, and meanwhile the reader
    comes to an unread message, whose read mark the move keeps from starting: owed. Once the
    move ends, another command holds the vault, as an archive in another terminal does: the read
    mark, made then, finds the vault's lock held and waits for it, saying nothing, as #386's do;
    once the vault is let go, it is made, once (#407, #386)."""
    logins, login = Logins(demo), HeldLogin()
    logins.hold = login.hold
    app = app_on(demo, backends=logins.backends(), mark_read=True)
    app.mark_seconds = 0.05  # Look at the vault often, for the mark that waits for it.
    said = Said(app)
    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        key = unread_in_vault(app)[0]
        folder, uid = uid_of(demo, row_of(app, key))
        demo.servers[WORK].calls.clear()
        said.texts.clear()
        try:
            login.armed = True
            await pilot.press("m")  # The message the reader shows first, to Archive.
            await settle(pilot)
            await pilot.press(*"Archive")
            await settle(pilot)
            await pilot.pause(0.5)  # The picker ignores Enter until it can have been read.
            await pilot.press("enter")
            await until(login.reached.is_set, "the move's login, held at the server")
            move_to(app, key)
            await opened(app, key)
            await until(lambda: not row_of(app, key).unread, "the message shown read: owed")
            with held(demo):
                login.opened.set()
                await until(lambda: writing.KIND not in app.jobs, "the move, then the mark")
                await until(lambda: bool(app._waiting), "the read mark, waiting for the vault")
                await settle(pilot, jobs=False)
                # Nothing sent. The move's end read the list again from the header cache, so it
                # may show the message unread meanwhile, as for any mark that waits (#386).
                assert stores(demo) == []
        finally:
            login.opened.set()
        await until(lambda: stores(demo) == [(folder, (uid,))], "the read mark, made")
        await done(pilot, app)
        assert "\\Seen" in server_flags(demo, folder, uid)
        assert [text for text in said.texts if "Can't" in text] == [], said.texts


async def come_back(app: MailArchiveApp, pilot: Pilot[None], key: Key, twin: Key, row: str) -> None:
    """Have the reader come to a message again: from the same row, which the list, read again,
    shows unread, as the header cache has it; or from its other row, as the Vault scope lists
    its vault copy."""
    if row == "other row":
        app.set_scope(Scope.VAULT)
        await came_to(app, twin)
        return
    app.refresh_mail()  # As a job's end, or a poll, reads the list again.
    await settle(pilot, jobs=False)
    reader = app.query_one(ReaderPane)
    shown = reader.row
    if shown is None or (shown.kind, shown.id) != key:
        await open_row(app, key)


@pytest.mark.parametrize("row", ["same row", "other row"])
@pytest.mark.parametrize("pending", ["waits for the vault", "runs"])
async def test_u_taking_back_an_owed_mark_leaves_no_other_read_mark_to_mark_it_read(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch, pending: str, row: str
) -> None:
    """A read mark of a message is pending: waiting for the vault, which another command holds,
    or its job running, its login held at the server. The reader comes to the message again,
    from the same row or from its other row, while a write runs: m moving another message, or
    that read mark's own job; so its new read mark is owed, the list showing it read. U on it
    takes the owed mark back, and its own job, once the write running ends, reads the header
    cache. With the other mark waiting, the message is unread there: U's job sends nothing,
    says so, and drops the waiting mark, from either row, so none is made once the vault is let
    go. With the other mark's job running, that one has made the message read by then: U's job
    takes \\Seen away, as U does on any read message. Either way the message ends unread on
    the server and in the header cache, as U said (#407, review)."""
    logins, login = Logins(demo), HeldLogin()
    logins.hold = login.hold
    app = app_on(demo, backends=logins.backends(), mark_read=True)
    app.mark_seconds = 0.05  # Look at the vault often, for a mark that waits for it.
    said, started = Said(app), writes_started(app, monkeypatch)
    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        key = unread_with_a_file(app, demo)
        folder, uid = place_of(demo, key)
        twin = vault_row(demo, folder, uid)
        moved = next(  # Read, only on the server: m moves it, and no read mark is owed for it.
            (one.kind, one.id)
            for one in rows_shown(app)
            if one is not None
            and not one.unread
            and one.messages == 1
            and (one.kind, one.id) in set(listed(app, Place.SERVER_ONLY))
        )
        demo.servers[WORK].calls.clear()
        try:
            if pending == "waits for the vault":
                with held(demo):  # Another command holds the vault, as an archive does.
                    started.clear()
                    await open_row(app, key)
                    await turned_away(started, app)
                    assert app._waiting
                    await open_row(app, moved)
                    login.armed = True
                    await pilot.press("m")
                    await settle(pilot)
                    await pilot.press(*"Archive")
                    await settle(pilot)
                    await pilot.pause(0.5)  # The picker ignores Enter until it can be read.
                    await pilot.press("enter")
                    await until(login.reached.is_set, "the move's login, held at the server")
                    await come_back(app, pilot, key, twin, row)
                    await until(lambda: app._owed is not None, "the mark owed, the move running")
                    said.texts.clear()
                    await pilot.press("U")
                    login.opened.set()
                    await until(lambda: TAKEN_BACK in said.texts, "U's job, once the move ends")
                    await settle(pilot, jobs=False)
                await pilot.pause(0.5)  # Ten looks at the vault, let go: no mark is made.
            else:
                login.armed = True
                await open_row(app, key)
                await until(login.reached.is_set, "its read mark's login, held at the server")
                if row == "other row":
                    await come_back(app, pilot, key, twin, row)
                else:  # The Server scope lists the same row afresh: the reader comes to it.
                    app.set_scope(Scope.SERVER)
                    await settle(pilot, jobs=False)
                    shown = app.query_one(ReaderPane).row
                    if shown is None or (shown.kind, shown.id) != key:
                        await open_row(app, key)
                await until(lambda: app._owed is not None, "the mark owed, the first one running")
                said.texts.clear()
                await pilot.press("U")
                login.opened.set()
                await until(lambda: "Marked it unread." in said.texts, "U's job, taking \\Seen")
        finally:
            login.opened.set()
        await done(pilot, app)
        await settle(pilot)
        await done(pilot, app)
        assert "\\Seen" not in server_flags(demo, folder, uid), stores(demo)
        assert not seen_in_cache(demo, key)
        assert not [text for text in said.texts if "running already" in text], said.texts
        assert stores(demo) == (
            [] if pending == "waits for the vault" else [(folder, (uid,)), (folder, (uid,))]
        )


async def test_with_the_password_missing_opening_a_message_starts_no_read_mark(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With mark_read_on_open on, work's keychain has no password for it, and the reader's read
    of it, to open a message only on the server, failed. Then the reader comes to an unread
    message of work's that the vault holds, and opens it from its file: no read mark's job
    starts, no password is read, nothing goes to work's server, nothing is said, and the row
    shows unread throughout; U right after isn't turned away as a change already running. Once
    ctrl+r has read the password, the reader coming to the message again marks it read, once
    (#407, D21)."""
    logins, clock = Logins(demo), Clock()
    app = app_on(demo, backends=logins.backends(), mark_read=True)
    app.logins.refused.clock = clock  # The failed read stands all through.
    said, started = Said(app), writes_started(app, monkeypatch)
    server = demo.servers[WORK]
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        logins.missing.add(WORK)  # The keychain has no password for work, before any login.
        await on_work_inbox(pilot, app)  # Its first message is only on the server: not opened.
        reader = app.query_one(ReaderPane)
        if not app.logins.refused.last_read_failed(WORK):  # As any layout of the demo has it.
            reader = await open_row(app, listed(app, Place.SERVER_ONLY)[0])
        assert reader.problem is not None and reader.problem.no_password == WORK
        assert app.logins.refused.last_read_failed(WORK)
        await settle(pilot)
        messages, shown = app.query_one(MessageList), []
        show_flags = messages.show_flags

        def showing(key: Key, *, unread: bool, starred: bool | None = None) -> bool:
            shown.append(unread)
            return show_flags(key, unread=unread, starred=starred)

        monkeypatch.setattr(messages, "show_flags", showing)
        key = unread_in_vault(app)[0]
        reads, calls = logins.reads(WORK), server.calls.count()
        said.texts.clear()
        started.clear()
        reader = await open_row(app, key)
        assert reader.loaded is not None
        await settle(pilot)
        assert started == [] and shown == []  # No read mark's job, so nothing shown read,
        assert logins.reads(WORK) == reads and server.calls.count() == calls  # nor read, nor sent,
        assert said.texts == []  # nor said.
        assert row_of(app, key).unread
        await pilot.press("U")  # Right after: no read mark's job runs, to turn it away.
        await done(pilot, app)
        assert started == [writing.KIND]  # U's own, which the missing password stops.
        assert not [text for text in said.texts if "running already" in text], said.texts
        logins.missing.clear()  # The keychain has it again.
        await pilot.press("ctrl+r")
        await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
        await settle(pilot)
        await done(pilot, app)
        assert not app.logins.refused.last_read_failed(WORK)
        folder, uid = uid_of(demo, row_of(app, key))
        server.calls.clear()
        other = next(
            (row.kind, row.id)
            for row in rows_shown(app)
            if row is not None
            and not row.unread
            and (row.kind, row.id) in listed(app, Place.IN_VAULT)
        )
        await open_row(app, other)  # Read already: opening it marks nothing.
        await open_row(app, key)  # The reader comes to it again.
        await settle(pilot)
        await done(pilot, app)
        assert stores(demo) == [(folder, (uid,))]
        assert "\\Seen" in server_flags(demo, folder, uid)
