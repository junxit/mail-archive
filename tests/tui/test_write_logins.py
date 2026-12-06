"""The writes' logins (#238): ``U``, ``s``, ``m``, ``#``, ``u`` and the read mark that opening a
message sets log in as every other login does, through the run's refused logins (#112).

A write's login takes its account's turn (#156): one begun while a watcher's or the reader's is
on its way waits for that one's answer, and takes a refusal of the same password for its own, so
that a wrong password goes to the server once. While a refusal stands, a write sends no login,
changes nothing, and says why in the reader's words (#125); ``ctrl+r``'s login, once it works,
or a changed password ends it. A refusal that a write's own login meets is recorded and said
once, as a sync's is, so the automatic syncs don't log in with that password either. No frame
that a write's failed login keeps holds the password (D16). While a refusal stands, opening a
message starts no read mark at all, so it reads no password and turns no write away (#318).

A write's login doesn't wait for another login's answer under the vault's lock (#320): the write
lets the lock go to wait, so a command that needs the vault meanwhile, such as a restore from
the vault bin, isn't turned away as busy; a vault found busy stops the write with no session
left open; and with no vault yet, a ``#`` logs in first, so a refusal met as it logs in makes no
vault. The writable opener takes the password it is handed, and reads none of its own.

Each test builds a small demo of its own, and stands in for reading passwords and logging in,
the writes' logins among them, with tests/tui/test_live.py's
:class:`~tests.tui.test_live.Logins`, which counts the logins; or runs a write's job without an
app, with :class:`Words` for the run's logins.
"""

import asyncio
import dataclasses
import inspect
import logging
import threading
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import NoReturn

import pytest
from textual.pilot import Pilot

from mail_archive import cli
from mail_archive.backends import WritableSessionOpener
from mail_archive.config import Account
from mail_archive.core import bin as vault_bin
from mail_archive.core import imap_adapter
from mail_archive.core.imap import (
    ImapConnectionError,
    ImapLoginError,
    ImapSession,
    WritableSession,
)
from mail_archive.core.listing import Row
from mail_archive.core.logins import REREAD_AFTER, LoginRefused, RefusedLogins
from mail_archive.core.opening import Origin
from mail_archive.core.state import MessageState, Place
from mail_archive.core.sync import LOCK_DIR
from mail_archive.core.vault import VaultBusy, open_vault, vault_lock
from mail_archive.core.writes import MoveFolder, Undoable, UndoStack
from mail_archive.demo import MIN_SIZE
from mail_archive.demo.fake_server import FakeWritableImapSession
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import removing, writing
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.screens.writing import ChooseFolder, ConfirmDelete
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.work import Job, Reporter
from tests.conftest import DEMO_SEED
from tests.core.test_logins import Clock, candidates, watched
from tests.tui.helpers import SIZE, app_on, config_of, settle
from tests.tui.test_actions import Recorder, to_folder
from tests.tui.test_live import (
    CHANGED,
    REFUSED,
    TAKEN,
    WORK_REFUSED,
    Logins,
    frames_of,
    live_app,
    until,
)
from tests.tui.test_live import refused as work_refused
from tests.tui.test_reader_logins import WORK_PROBLEM, Gate, listed, open_row, rows_shown
from tests.tui.test_writes import (
    cached_flags,
    deleted_mail,
    done,
    server_flags,
    server_uids,
    uid_of,
)


@pytest.fixture
def demo(tmp_path: Path) -> DemoMailbox:
    """A small demo of the test's own, whose servers it may change.

    Returns:
        The demo, built.
    """
    built = DemoMailbox(tmp_path / "demo", size=MIN_SIZE, seed=DEMO_SEED)
    built.build()
    return built


class Said:
    """Every notification an app shows, kept however soon the screen drops it: a test that runs
    long on a busy machine can outlast an error's 15 seconds.

    Attributes:
        texts: What each said, in order.
    """

    def __init__(self, app: MailArchiveApp) -> None:
        """Keep what an app's notifications say, from now on.

        Args:
            app: The app, not yet running.
        """
        self.texts: list[str] = []
        shown = app.notify

        def notify(message: str, *args: object, **kwargs: object) -> None:
            self.texts.append(message)
            shown(message, *args, **kwargs)  # type: ignore[arg-type]

        app.notify = notify  # type: ignore[method-assign]

    def refusals(self) -> list[str]:
        """What the notifications have said of refused logins."""
        return [text for text in self.texts if "refused the login" in text]


async def on_archived_mail(pilot: Pilot[None], app: MailArchiveApp) -> Row:
    """Open work's INBOX, with the list's keys, which the writes' are among, and a message of it
    that the vault holds, which the reader opens from its file, with no login.

    Returns:
        The message's row.
    """
    await to_folder(pilot, app, "work", "INBOX")
    await pilot.press("l")
    await settle(pilot)
    reader = await open_row(app, listed(app, Place.IN_VAULT)[0])
    assert reader.loaded is not None and reader.row is not None
    return reader.row


async def move_to_archive(pilot: Pilot[None], app: MailArchiveApp) -> None:
    """Press m, pick work's Archive folder, and wait for the move to end."""
    await pilot.press("m")
    await settle(pilot)
    picker = app.screen
    assert isinstance(picker, ChooseFolder)
    await pilot.press(*"Archive")
    await settle(pilot)
    assert picker.shown
    await pilot.pause(0.5)  # The picker ignores Enter until it can have been read.
    await pilot.press("enter")
    await done(pilot, app)


async def delete_it(pilot: Pilot[None], app: MailArchiveApp) -> None:
    """Press #, confirm, and wait for the delete to end."""
    await pilot.press("number_sign")
    await settle(pilot)
    assert isinstance(app.screen, ConfirmDelete)
    await pilot.pause(0.5)  # The confirmation ignores Enter until it can have been read.
    await pilot.press("enter")
    await done(pilot, app)


# --- One login in flight (#156) ------------------------------------------------------------------


@pytest.mark.parametrize("wrong", [True, False], ids=["a wrong password", "one the server takes"])
async def test_a_write_waits_for_a_login_on_its_way_and_a_wrong_password_goes_once(
    demo: DemoMailbox, wrong: bool
) -> None:
    """While a login of work's is held at its server, as a watcher's is on its way as the app
    starts, U's login waits for its answer rather than go too. With a password the server
    refuses, U takes that refusal for its own: the server sees one login, not two, the refusal
    is said once, and U says why in the reader's words and changes nothing. With one the server
    takes, U logs in once the first has its answer, and marks the message (#238)."""
    logins, gate = Logins(demo), Gate()  # Every password is one the servers take, for now.
    logins.hold = gate.hold
    app = app_on(demo, backends=logins.backends())
    said = Said(app)
    turns = watched(app.logins.refused)
    (work,) = [one for one in app.config.accounts if one.id == "work"]
    answers: list[object] = []

    def log_in() -> None:  # As a watcher logs in, on a thread of its own.
        try:
            with app.logins.log_in(work):
                answers.append("logged in")
        except LoginRefused as error:
            answers.append(error)

    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        row = await on_archived_mail(pilot, app)
        folder, uid = uid_of(demo, row)
        before = server_flags(demo, folder, uid)
        if wrong:
            logins.passwords["work"] = REFUSED  # Changed elsewhere: the keychain's is refused.
        password = logins.passwords.get("work", TAKEN)
        tried = len(logins.tried("work"))
        watcher = threading.Thread(target=log_in, name="live:work", daemon=True)
        watcher.start()
        try:
            await until(gate.reached.is_set, "the watcher's login at the server")
            await pilot.press("U")
            # Less than the gate's own 30 seconds, so that a failure lets the watcher go first.
            await until(turns.waiting.is_set, "U's login waiting for the watcher's", seconds=20)
            assert logins.tried("work")[tried:] == [password]  # The watcher's alone, held.
        finally:
            gate.opened.set()
        await until(lambda: not watcher.is_alive(), "the watcher's login")
        await done(pilot, app)
        if wrong:
            (refusal,) = answers
            assert isinstance(refusal, LoginRefused) and refusal.tried
            assert logins.tried("work")[tried:] == [password]  # One login, the watcher's.
            assert logins.writes("work") == []
            assert said.refusals() == [WORK_REFUSED]  # Said once, by the login refused.
            assert f"Can't change it: {WORK_PROBLEM}" in said.texts, said.texts
            assert server_flags(demo, folder, uid) == before and len(app.undo_stack) == 0
        else:
            assert answers == ["logged in"]
            assert logins.tried("work")[tried:] == [password, password]  # The watcher's, U's.
            assert logins.writes("work") == [password]
            assert said.refusals() == []
            assert server_flags(demo, folder, uid) != before and len(app.undo_stack) == 1


# --- While a refusal stands (#125) ---------------------------------------------------------------


@pytest.mark.parametrize("how", ["ctrl+r", "password"])
async def test_while_a_refusal_stands_u_m_and_hash_send_no_login_and_change_nothing(
    demo: DemoMailbox, how: str
) -> None:
    """While work's login is refused, U, m and # on a message of work's send no login, nor
    anything else to its server, change nothing there, in the header cache or in the vault, and
    each says why in the reader's words, without repeating the refusal's own notification;
    while the refused login's read stands, none of them reads the password either (#152). Once
    ctrl+r's login works, as once the provider lets the account in again, or once the password
    has changed and the last read's wait is over, U and m each log in once, and change the
    server: U's login, in the second case, is the one that ends the refusal (#238)."""
    logins, clock = Logins(demo, refused="work"), Clock()
    app = live_app(demo, backends=logins.backends())
    app.logins.refused.clock = clock
    said = Said(app)
    server = demo.servers["work"]
    async with app.run_test(size=SIZE) as pilot:
        status = await work_refused(app)
        row = await on_archived_mail(pilot, app)
        folder, uid = uid_of(demo, row)
        flags, cached = server_flags(demo, folder, uid), cached_flags(demo, row.id)
        deleted = deleted_mail(demo)
        tried, reads, calls = logins.tried("work"), logins.reads("work"), server.calls.count()
        await pilot.press("U")
        await done(pilot, app)
        await move_to_archive(pilot, app)
        await delete_it(pilot, app)
        assert server.calls.count() == calls  # Not a call on work's server.
        for what in ("change it", "move it", "delete it"):
            assert f"Can't {what}: {WORK_PROBLEM}" in said.texts, said.texts
        assert logins.tried("work") == tried and logins.writes("work") == []
        assert logins.reads("work") == reads  # The refused login's read stands for them.
        assert server_flags(demo, folder, uid) == flags and uid in server_uids(demo, folder)
        assert cached_flags(demo, row.id) == cached and deleted_mail(demo) == deleted
        assert len(app.undo_stack) == 0
        assert said.refusals() == [WORK_REFUSED] and status.live == "Work: login refused"
        if how == "ctrl+r":
            logins.refused.clear()  # The provider lets the account in again.
            await pilot.press("ctrl+r")
            await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
            assert "work" not in app.logins.refused
        else:
            logins.passwords["work"] = CHANGED  # The keychain has the new password,
            clock.advance(REREAD_AFTER)  # read once the last read's wait is over (#152).
        password, before = logins.passwords["work"], len(logins.tried("work"))
        await pilot.press("U")
        await done(pilot, app)
        assert logins.tried("work")[before:] == [password]  # U's own, which wrote.
        assert logins.writes("work") == [password] and "work" not in app.logins.refused
        assert server_flags(demo, folder, uid) != flags
        # Once the message has moved, the reader opens the one the list shows in its place,
        # which may log in to read it: only the writes' logins are counted from here.
        await move_to_archive(pilot, app)
        assert uid not in server_uids(demo, folder)
        assert logins.writes("work") == [password, password]  # U's, then m's.
        assert said.refusals() == [WORK_REFUSED]


def unread_in_vault(app: MailArchiveApp) -> tuple[int, int]:
    """An unread message the open folder's list shows alone, in the vault, but the one the
    reader shows: the reader opens it from its file, and opening it marks it read (D21).

    Returns:
        Its row's kind and id.
    """
    keys = set(listed(app, Place.IN_VAULT))
    return next(
        (row.kind, row.id)
        for row in rows_shown(app)
        if row is not None and row.unread and (row.kind, row.id) in keys
    )


async def test_while_a_refusal_stands_opening_a_message_starts_no_read_mark(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With mark_read_on_open on, the reader's login to work is refused, as it opens a message
    only on the server. Then the reader comes to an unread message of work's that the vault
    holds, and opens it from its file: no read mark's job starts, so nothing shows the row read,
    no password is read, though the refused login's read no longer stands, and nothing goes to
    work's server; and U right after isn't turned away as a change already running, but says why
    the refusal stops it. Once ctrl+r's login works, the reader coming to the message again marks
    it read, once (#318, D21).

    The app runs without live updates, so that no sweep holds the vault as the read mark is made.
    """
    logins, clock = Logins(demo, refused="work"), Clock()
    app = app_on(demo, backends=logins.backends(), mark_read=True)
    app.logins.refused.clock = clock
    said = Said(app)
    server = demo.servers["work"]
    started: list[str] = []
    start_job = app.start_job

    def counted(job: Job, body: Callable[[Reporter], None]) -> None:
        started.append(job.kind)
        start_job(job, body)

    monkeypatch.setattr(app, "start_job", counted)

    def opening() -> bool:
        return any(one.group == "opening" and one.is_running for one in app.workers)

    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, "work", "INBOX")  # Its first message is only on the server,
        await pilot.press("l")
        await settle(pilot)
        assert "work" in app.logins.refused  # so the reader's login to open it was refused.
        messages, shown = app.query_one(MessageList), []
        show_flags = messages.show_flags

        def showing(key: tuple[int, int], *, unread: bool, starred: bool) -> bool:
            shown.append(unread)
            return show_flags(key, unread=unread, starred=starred)

        monkeypatch.setattr(messages, "show_flags", showing)
        key = unread_in_vault(app)
        clock.advance(REREAD_AFTER)  # A write's ask reads the password again from now (#152).
        reads, calls = logins.reads("work"), server.calls.count()
        started.clear()
        reader = await open_row(app, key)
        assert reader.loaded is not None and reader.loaded.opened.origin is Origin.VAULT
        await until(lambda: not opening(), "the opening's end")
        assert started == [] and shown == []  # No read mark's job, so nothing shown read,
        assert logins.reads("work") == reads and server.calls.count() == calls  # nor read.
        row = messages.current
        assert row is not None and (row.kind, row.id) == key and row.unread
        await pilot.press("U")  # Right after: no read mark's job runs, to turn it away.
        await done(pilot, app)
        assert started == [writing.KIND]  # U's own.
        assert not [text for text in said.texts if "running already" in text], said.texts
        assert f"Can't change it: {WORK_PROBLEM}" in said.texts, said.texts
        assert server.calls.count() == calls and logins.writes("work") == []
        row = messages.current
        assert row is not None and (row.kind, row.id) == key and row.unread
        logins.refused.clear()  # The provider lets the account in again.
        await pilot.press("ctrl+r")
        await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
        await settle(pilot)
        assert "work" not in app.logins.refused
        folder, uid = uid_of(demo, row)
        server.calls.clear()
        other = next(
            (one.kind, one.id)
            for one in rows_shown(app)
            if one is not None
            and not one.unread
            and (one.kind, one.id) in listed(app, Place.IN_VAULT)
        )
        await open_row(app, other)  # Read already: opening it marks nothing.
        await open_row(app, key)  # The reader comes to it again.
        await settle(pilot)
        await done(pilot, app)
        assert [call.uids for call in server.calls.matching("store_flags")] == [(uid,)]
        assert "\\Seen" in server_flags(demo, folder, uid)


async def test_a_writes_login_the_server_refuses_is_recorded_and_said_once(
    demo: DemoMailbox, caplog: pytest.LogCaptureFixture
) -> None:
    """Once s has starred, or unstarred, a message of work's, and work's password was changed
    elsewhere, u's login is refused: the refusal is recorded and said once, as a sync's is, and
    u says why in the reader's words, leaving the server as s left it and the step on the undo
    stack, to try again. Then the next automatic sync makes no login, nor does U, and neither
    says the refusal again. No log record holds the password, or a keyed or plain digest of it
    (#238, D16).

    The app runs without live updates, so every login here is the reader's or a write's."""
    caplog.set_level(logging.DEBUG)
    logins = Logins(demo, refused="work")
    logins.refused.clear()  # Work's server takes its password, until it is changed elsewhere.
    app = app_on(demo, backends=logins.backends())
    said = Said(app)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        row = await on_archived_mail(pilot, app)
        folder, uid = uid_of(demo, row)
        tried = len(logins.tried("work"))
        await pilot.press("s")
        await done(pilot, app)
        starred = server_flags(demo, folder, uid)
        assert logins.writes("work") == [REFUSED] and len(app.undo_stack) == 1
        logins.refused.add(REFUSED)  # Changed elsewhere: the keychain's is refused now.
        await pilot.press("u")
        await done(pilot, app)
        assert logins.tried("work")[tried:] == [REFUSED, REFUSED]  # s's, then u's, refused.
        assert logins.writes("work") == [REFUSED, REFUSED]
        assert "work" in app.logins.refused and said.refusals() == [WORK_REFUSED]
        assert f"Can't undo it: {WORK_PROBLEM}" in said.texts, said.texts
        assert server_flags(demo, folder, uid) == starred and len(app.undo_stack) == 1
        assert app.start_sync(app.config.accounts, automatic=True)  # As every sync_minutes.
        await until(lambda: "sync" not in app.jobs, "the automatic sync")
        await pilot.press("U")
        await done(pilot, app)
        assert logins.tried("work")[tried:] == [REFUSED, REFUSED]  # Neither logged in.
        assert f"Can't change it: {WORK_PROBLEM}" in said.texts, said.texts
        assert said.refusals() == [WORK_REFUSED]  # Still said once.
        assert server_flags(demo, folder, uid) == starred and len(app.undo_stack) == 1
    shown = candidates(app.logins.refused, REFUSED)
    assert caplog.records
    for record in caplog.records:
        logged = f"{record.getMessage()} {record.args!r} {record.exc_text}"
        assert not [text for text in shown if text in logged], record.getMessage()


# --- A write's job on its own ------------------------------------------------------------------


class Words:
    """The run's logins as a write's job sees them, for a job run without an app: the run's
    refused logins, and what a refused login's note says.

    Attributes:
        refused: The refused logins.
    """

    def __init__(self) -> None:
        """Start with no login refused."""
        self.refused = RefusedLogins()

    def problem(self, account: str) -> str:
        """What a refused login's note says, as the app's logins word it."""
        return f"the server refused {account}'s login; ctrl+r tries again"


def refuse(refused: RefusedLogins, account: str) -> None:
    """Record a refusal of an account's login, as its server's of :data:`REFUSED`."""

    def refusing(password: str) -> ImapSession:
        del password
        raise ImapLoginError("imap.fennick.test:993 refused the login: [AUTHENTICATIONFAILED] no")

    with pytest.raises(LoginRefused):
        refused.log_in(account, lambda: REFUSED, refusing)


def no_login(account: Account, *, password: str) -> NoReturn:
    """Stand in for the writable opener where no login may be made."""
    raise AssertionError(f"a write logged in to {account.id}")


def body() -> tuple[Recorder, Reporter]:
    """A reporter for a write's job run on its own, with what it says kept.

    Returns:
        The recorder and the reporter.
    """
    recorder = Recorder()
    return recorder, Reporter(recorder, Job(writing.KIND, writing.WORDS))  # type: ignore[arg-type]


def server_only() -> Row:
    """A row of a message only on the server, as a write's job is given: no job here gets as far
    as looking it up."""
    return Row(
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


def test_a_refusal_that_stands_stops_a_write_before_it_opens_anything(
    demo: DemoMailbox, tmp_path: Path
) -> None:
    """With work's refusal recorded, # stops before it opens anything: not work's server, nor
    the vault, which a delete makes when there is none yet; and it says why in the reader's
    words. The mark that opening a message sets stops the same way, and says nothing, as it says
    nothing when it works: the refusal's own notification said it (#238)."""
    words = Words()
    refuse(words.refused, "work")
    backends = dataclasses.replace(
        demo.backends, open_writable_session=no_login, read_password=lambda account: REFUSED
    )
    config = dataclasses.replace(config_of(demo.backends), vault=tmp_path / "no vault yet")
    (work,) = [one for one in config.accounts if one.id == "work"]
    row = server_only()
    stack, trash = UndoStack(), MoveFolder("Trash", special_use="\\Trash")
    recorder, reporter = body()
    change = writing.Change(work, row, target=trash)
    writing.delete(reporter, backends, config, stack, change, logins=words)
    assert recorder.notes == [
        ("Can't delete it: the server refused work's login; ctrl+r tries again", "error")
    ]
    assert not config.vault.exists() and len(stack) == 0
    recorder, reporter = body()
    seen = writing.Change(work, row, add=frozenset({"\\Seen"}))
    writing.flags(reporter, backends, config, stack, seen, logins=words, quiet=True)
    assert recorder.notes == [] and len(stack) == 0


class Racing(RefusedLogins):
    """Refused logins whose refusal of an account lands just after a job has asked, as the
    refusal of a login already on its way would: the job's own login is the first to meet it."""

    def refuses(self, account: str, read_password: Callable[[], str]) -> bool:
        """Answer as ever, then record a refusal of the account's login, made just now."""
        answer = super().refuses(account, read_password)
        refuse(self, account)
        return answer


#: Each write's job, and what it says when a refused login stops it: nothing for the read mark.
JOBS = {
    "U": "Can't change it: the server refused work's login; ctrl+r tries again",
    "m": "Can't move it: the server refused work's login; ctrl+r tries again",
    "#": "Can't delete it: the server refused work's login; ctrl+r tries again",
    "u": "Can't undo it: the server refused work's login; ctrl+r tries again",
    "the read mark": None,
}


@pytest.mark.parametrize("job", JOBS)
def test_a_writes_login_never_tries_again_a_password_refused_since_it_asked(
    demo: DemoMailbox, job: str
) -> None:
    """A write's login never tries a refused password again, as only ctrl+r's does: when the
    refusal lands after the job has asked, as a refusal of a login already on its way would, the
    job's own login passes the password over, and the opener never gets it. The job says why in
    the reader's words, or the read mark nothing, pushes nothing, and leaves u's step on the
    stack, to try again (#238)."""
    words = Words()
    words.refused = Racing()
    sent: list[str] = []

    def opener(account: Account, *, password: str) -> NoReturn:
        sent.append(password)  # What a login sent, refused as the server refuses it.
        raise ImapLoginError("imap.fennick.test:993 refused the login: [AUTHENTICATIONFAILED] no")

    backends = dataclasses.replace(
        demo.backends, open_writable_session=opener, read_password=lambda account: REFUSED
    )
    config = config_of(demo.backends)
    (work,) = [one for one in config.accounts if one.id == "work"]
    change, stack = writing.Change(work, server_only()), UndoStack()
    step = Undoable(kind="flags", account="work", words="Starred it.", undo_words="Unstarred it.")
    if job == "u":
        stack.push(step)
    recorder, reporter = body()
    seen = dataclasses.replace(change, add=frozenset({"\\Seen"}))
    if job == "U":
        writing.flags(reporter, backends, config, stack, seen, logins=words)
    elif job == "m":
        moved = dataclasses.replace(change, target=MoveFolder("Archive"))
        writing.move(reporter, backends, config, stack, moved, logins=words)
    elif job == "#":
        trashed = dataclasses.replace(change, target=MoveFolder("Trash", special_use="\\Trash"))
        writing.delete(reporter, backends, config, stack, trashed, logins=words)
    elif job == "u":
        writing.undo(reporter, backends, config, stack, work, step, logins=words)
    else:
        writing.flags(reporter, backends, config, stack, seen, logins=words, quiet=True)
    assert sent == []  # Its login passed REFUSED over: it never reached the opener.
    said = JOBS[job]
    assert recorder.notes == ([] if said is None else [(said, "error")])
    kept = [step] if job == "u" else []  # The undo's step stays, to try again.
    assert len(stack) == len(kept) and stack.last is (kept[0] if kept else None)


def test_no_frame_of_a_writes_failed_login_holds_the_password(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write's login that fails, as it does offline, leaves the password in no frame that its
    traceback keeps, from the write's job down through the run's own writable session opener,
    which logs in with the password read for it, not the keychain's: a crash screen that shows
    local variables, as Textual's does, can't show it (D16, #238)."""

    def unreachable(*args: object, **options: object) -> NoReturn:
        raise ConnectionRefusedError(61, "Connection refused")  # Offline, with no network.

    def keychain(account: Account) -> NoReturn:
        raise AssertionError("the writable opener read the keychain itself")

    def write(*args: object) -> None:
        raise AssertionError("the write ran without a session")

    monkeypatch.setattr(imap_adapter, "GuardedIMAPClient", unreachable)
    monkeypatch.setattr(cli, "get_password", keychain)
    backends = dataclasses.replace(
        demo.backends,
        open_writable_session=cli.open_writable_session,
        read_password=lambda account: TAKEN,
    )
    app = app_on(demo, backends=backends)
    (work,) = [one for one in app.config.accounts if one.id == "work"]
    with pytest.raises(ImapConnectionError, match="couldn't connect") as error:
        writing._attempt(backends, app.config, app.logins, work, write, vault=False)
    here = inspect.currentframe()  # This test's own, whose locals hold the password to look for.
    frames = [frame for frame in frames_of(error.value) if frame is not here]
    names = {frame.f_code.co_name for frame in frames}
    assert {
        "_attempt",
        "_log_in",
        "log_in",
        "_open_with",
        "open_writable_session",
        "connect_writable",
    } <= names
    shown = candidates(app.logins.refused, TAKEN)
    for frame in frames:
        for name, value in frame.f_locals.items():
            held = [text for text in shown if text in repr(value)]
            assert not held, f"{frame.f_code.co_name}() holds it in {name}"


# --- The vault's lock, and the opener's password (#320) ------------------------------------------

#: What a job that finds the vault held by another command says, after its own opening words.
BUSY = "another mail-archive command is using the vault; try again once it has finished"


def binned(demo: DemoMailbox) -> removing.BinItem:
    """Move personal's first vault file to the vault bin, as removing it from the vault does, for
    a restore to put back: a command that needs the vault, which no change to work's mail meets.

    Returns:
        Its entry, as the bin screen lists it.
    """
    vault = open_vault(demo.vault_root)
    with closing(vault.open_db()) as vault_db:
        (row,) = vault_db.execute(
            "SELECT id FROM messages WHERE account = 'personal' ORDER BY id LIMIT 1"
        ).fetchone()
        entry = vault_bin.remove(vault, vault_db, row)
    return removing.BinItem(entry, None, None, purge_after=entry.removed_at)


def restore(app: MailArchiveApp, item: removing.BinItem) -> list[tuple[str, str]]:
    """Put a vault bin entry back, as the bin screen's Enter does, on this thread: a command that
    needs the vault, started while a write or an archive waits for a login's answer.

    Returns:
        What it said, each with its severity.
    """
    recorder = Recorder()
    reporter = Reporter(recorder, Job("bin", "The vault bin"))  # type: ignore[arg-type]
    removing.restore(reporter, app.backends, app.config, item)
    return recorder.notes


def set_off(app: MailArchiveApp, gate: Gate) -> threading.Thread:
    """Set a login of work's off as its watcher does, on a thread named as the watcher's, and
    wait until the gate holds it at the server: a login on its way.

    Returns:
        The login's thread.
    """
    (work,) = [one for one in app.config.accounts if one.id == "work"]

    def log_in() -> None:
        with app.logins.log_in(work):
            pass

    thread = threading.Thread(target=log_in, name="live:work", daemon=True)
    thread.start()
    assert gate.reached.wait(10), "work's login never reached its server"
    return thread


def after_asking(monkeypatch: pytest.MonkeyPatch, then: Callable[[], object]) -> None:
    """Do something on the thread that first asks whether a login of work's would be refused,
    once it has its answer: as a write, or an archive, asks before it logs in (#151, #238)."""
    ask = RefusedLogins.refuses
    done = threading.Event()

    def refuses(self: RefusedLogins, account: str, read_password: Callable[[], str]) -> bool:
        answer = ask(self, account, read_password)
        if account == "work" and not done.is_set():
            done.set()
            then()
        return answer

    monkeypatch.setattr(RefusedLogins, "refuses", refuses)


@pytest.mark.parametrize("when", ["before U", "after U asked"])
async def test_while_a_write_waits_for_a_login_on_its_way_the_vault_is_free(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """While a login of work's is held at its server, U waits for its answer without the vault's
    lock: a restore from the vault bin begun meanwhile, a command that needs the vault, isn't
    turned away as busy. So whether that login set off before U, as a watcher's does as the app
    starts, so that U's question waits for it (#239), or just after U asked, as a watcher's
    reconnection may, so that U's login waits for its turn. Once that login has its answer, U
    logs in and marks the message, as ever (#320)."""
    item = binned(demo)
    logins, gate = Logins(demo), Gate()
    logins.hold = gate.hold
    app = app_on(demo, backends=logins.backends())
    turns = watched(app.logins.refused)
    held: list[threading.Thread] = []
    if when == "after U asked":
        after_asking(monkeypatch, lambda: held.append(set_off(app, gate)))
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        row = await on_archived_mail(pilot, app)
        folder, uid = uid_of(demo, row)
        before = server_flags(demo, folder, uid)
        try:
            if when == "before U":
                held.append(set_off(app, gate))
            await pilot.press("U")
            # Less than the gate's own 30 seconds, so that a failure lets the held login go first.
            await until(turns.waiting.is_set, "U waiting for the held login's answer", seconds=20)
            said = await asyncio.to_thread(restore, app, item)
            assert said and said[0][0].startswith("Back in your vault:"), said
            assert logins.writes("work") == []  # U's login waits.
        finally:
            gate.opened.set()
        await until(lambda: not held[0].is_alive(), "the held login")
        await done(pilot, app)
        assert logins.writes("work") == [TAKEN]
        assert server_flags(demo, folder, uid) != before and len(app.undo_stack) == 1


@pytest.mark.parametrize("when", ["as U starts", "as its turn comes"])
async def test_a_vault_found_busy_stops_a_write_and_leaves_no_session_open(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """U on a message of work's, while another command holds the vault, changes nothing and
    says the vault is busy, as ever, with no login made and no session left open: whether the
    vault was held as U started, or taken while U waited for the answer of a login of work's
    that set off just after U asked, which U's own, under the lock, didn't wait for: U let the
    lock go to wait, and found it taken as its turn came (#320)."""
    logins, gate = Logins(demo), Gate()
    logins.hold = gate.hold
    opened: list[WritableSession] = []

    def opener(account: Account, *, password: str) -> WritableSession:
        session = logins.open_writable_session(account, password=password)
        opened.append(session)
        return session

    backends = dataclasses.replace(logins.backends(), open_writable_session=opener)
    app = app_on(demo, backends=backends)
    said = Said(app)
    turns = watched(app.logins.refused)
    held: list[threading.Thread] = []
    if when == "as its turn comes":
        after_asking(monkeypatch, lambda: held.append(set_off(app, gate)))
    lock_dir, vault = demo.backends.data_dir / LOCK_DIR, open_vault(demo.vault_root)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        row = await on_archived_mail(pilot, app)
        folder, uid = uid_of(demo, row)
        before = server_flags(demo, folder, uid)
        if when == "as U starts":
            with vault_lock(lock_dir, vault):  # As another command holds it.
                await pilot.press("U")
                await done(pilot, app)
        else:
            try:
                await pilot.press("U")
                await until(turns.waiting.is_set, "U waiting for the held login's answer", 20)
                with vault_lock(lock_dir, vault):  # Taken by another command meanwhile.
                    gate.opened.set()
                    await done(pilot, app)
            finally:
                gate.opened.set()
            await until(lambda: not held[0].is_alive(), "the held login")
        assert f"Can't change it yet: {BUSY}" in said.texts, said.texts
        assert server_flags(demo, folder, uid) == before and len(app.undo_stack) == 0
        assert logins.writes("work") == [] and opened == []  # No login made, so none left open.


#: Where a write's wait for another login's answer is, by whether the write holds the vault's
#: lock: a move, which holds none, waits as it logs in; a flag change's login, under the lock,
#: doesn't wait, but has the write let the lock go and wait as it asks again (#320).
WAITS = {
    False: {"_attempt", "_try", "_log_in", "log_in", "_take_turn"},
    True: {"_attempt", "refuses", "_await_answer"},
}


@pytest.mark.parametrize("vault", [False, True], ids=["holding no lock", "under the lock"])
def test_no_frame_of_a_writes_wait_for_its_turn_holds_the_password(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch, vault: bool
) -> None:
    """A write that gave up waiting for the answer of a login of work's, which set off just
    after the write asked and which its server holds, leaves the password, and its digest, in no
    frame that its traceback keeps, from the write's job down to the wait: the login's own wait
    for its turn, for a write that holds no lock; or, for one whose login under the vault's lock
    didn't wait, the wait as it asked again, with the lock let go (D16, #320)."""
    logins, gate = Logins(demo), Gate()
    logins.hold = gate.hold
    app = app_on(demo, backends=logins.backends())
    app.logins.refused.wait = 0.2  # How long a login waits for another's answer.
    (work,) = [one for one in app.config.accounts if one.id == "work"]
    held: list[threading.Thread] = []
    after_asking(monkeypatch, lambda: held.append(set_off(app, gate)))

    def write(*args: object) -> None:
        raise AssertionError("the write ran without its login")

    try:
        with pytest.raises(ImapConnectionError, match="another login in 0.2 seconds") as error:
            writing._attempt(app.backends, app.config, app.logins, work, write, vault=vault)
    finally:
        gate.opened.set()
    held[0].join(10)
    here = inspect.currentframe()  # This test's own, whose locals hold the password to look for.
    frames = [frame for frame in frames_of(error.value) if frame is not here]
    names = {frame.f_code.co_name for frame in frames}
    assert WAITS[vault] <= names, names
    shown = candidates(app.logins.refused, TAKEN)
    for frame in frames:
        for name, value in frame.f_locals.items():
            kept = [text for text in shown if text in repr(value)]
            assert not kept, f"{frame.f_code.co_name}() holds it in {name}"


@pytest.mark.parametrize("met", ["passed over", "refused"])
def test_a_refusal_met_as_a_delete_logs_in_leaves_no_vault_made(
    demo: DemoMailbox, tmp_path: Path, met: str
) -> None:
    """With no vault yet, # makes none when its login meets a refusal: one that lands just after
    the job asked, as a refusal of a login on its way would, which its login takes for its own,
    sending nothing; or the server's, of its own login. The login comes before the vault that a
    delete makes, so nothing is left behind (#320), where an empty vault was (#238)."""
    words = Words()
    if met == "passed over":
        words.refused = Racing()
    sent: list[str] = []

    def opener(account: Account, *, password: str) -> NoReturn:
        sent.append(password)  # What a login sent, refused as the server refuses it.
        raise ImapLoginError("imap.fennick.test:993 refused the login: [AUTHENTICATIONFAILED] no")

    backends = dataclasses.replace(
        demo.backends, open_writable_session=opener, read_password=lambda account: REFUSED
    )
    config = dataclasses.replace(config_of(demo.backends), vault=tmp_path / "no vault yet")
    (work,) = [one for one in config.accounts if one.id == "work"]
    trash = MoveFolder("Trash", special_use="\\Trash")
    recorder, reporter = body()
    change = writing.Change(work, server_only(), target=trash)
    writing.delete(reporter, backends, config, UndoStack(), change, logins=words)
    assert recorder.notes == [
        ("Can't delete it: the server refused work's login; ctrl+r tries again", "error")
    ]
    assert sent == ([] if met == "passed over" else [REFUSED])
    assert not config.vault.exists()


def test_a_delete_that_finds_the_vault_it_made_busy_logs_out(
    demo: DemoMailbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no vault yet, # logs in first, as there is no lock to hold, then makes the vault and
    takes its lock: found busy then, as by another command that made the vault meanwhile, it
    moves nothing, says the vault is busy, as ever, and its session logs out, sending nothing
    else, so that none is left open (#320)."""
    server = demo.servers["work"]
    opened: list[WritableSession] = []

    def opener(account: Account, *, password: str) -> WritableSession:
        session = server.connect_writable()
        opened.append(session)
        return session

    def held(*args: object) -> NoReturn:  # As another command holds the vault it just made.
        raise VaultBusy("another mail-archive command is using the vault")

    monkeypatch.setattr(writing, "vault_lock", held)
    backends = dataclasses.replace(
        demo.backends, open_writable_session=opener, read_password=lambda account: TAKEN
    )
    config = dataclasses.replace(config_of(demo.backends), vault=tmp_path / "no vault yet")
    (work,) = [one for one in config.accounts if one.id == "work"]
    trash = MoveFolder("Trash", special_use="\\Trash")
    recorder, reporter = body()
    change = writing.Change(work, server_only(), target=trash)
    writing.delete(reporter, backends, config, UndoStack(), change, logins=Words())
    assert recorder.notes == [(f"Can't delete it yet: {BUSY}", "warning")]
    (session,) = opened
    assert isinstance(session, FakeWritableImapSession)
    calls = [call.method for call in server.calls.matching(session=session.number)]
    assert calls == ["logout"], calls  # Logged out, with nothing else sent.


def test_the_writable_openers_take_only_the_password_they_are_handed(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The writable opener takes the password as a keyword it must be given (#320): a real
    run's, cli.open_writable_session(), and the demo's refuse a call without one, with a
    TypeError, before anything reads a password or connects; and neither reads the account's
    own, which a call with one never asks the keychain for (#238)."""

    def keychain(account: Account) -> NoReturn:
        raise AssertionError("the writable opener read the account's own password")

    def unreachable(*args: object, **options: object) -> NoReturn:
        raise ConnectionRefusedError(61, "Connection refused")  # Offline, with no network.

    monkeypatch.setattr(cli, "get_password", keychain)
    monkeypatch.setattr(imap_adapter, "GuardedIMAPClient", unreachable)
    (work,) = [one for one in config_of(demo.backends).accounts if one.id == "work"]
    openers: list[WritableSessionOpener] = [
        cli.open_writable_session,
        demo.backends.open_writable_session,
    ]
    for opener in [WritableSessionOpener.__call__, *openers]:
        keyword = inspect.signature(opener).parameters["password"]
        assert keyword.kind is inspect.Parameter.KEYWORD_ONLY
        assert keyword.default is inspect.Parameter.empty and keyword.annotation is str
    for opener in openers:
        with pytest.raises(TypeError, match="password"):
            opener(work)  # type: ignore[call-arg]
    with pytest.raises(ImapConnectionError, match="couldn't connect"):
        cli.open_writable_session(work, password=TAKEN)  # Never the keychain's.
    with demo.backends.open_writable_session(work, password=TAKEN) as writer:
        assert isinstance(writer, WritableSession)
