"""The archive's logins for an account whose login a server refused (#151).

``e`` logs in through the same refused logins as the reader (#125), the watchers and the syncs
(#112), the app's own: an account whose login the server refused is left out of the archive,
with no login and nothing written to the vault, and the archive's own note says the login was
refused and which key tries the account again, without repeating what the refusal's own
notification said. The other accounts of the same ``e`` are archived as ever. A login the
server refuses as the archive makes it is recorded and said once, and leaves that account the
same way. ``ctrl+r``'s login, once it works, or a changed password ends the refusal, and the
next ``e`` archives. Once a password that couldn't be had is back, the archive's login that works
ends the wait of the account's watcher, which logs in on its own and watches again (#221). An
``e`` begun while a login of the account is on its way waits for its answer before it journals
anything, so that a refusal it brings leaves the account out with nothing written too (#239).
That login read the password before ``e`` asked, so once it is refused, the archive's question
reads the password itself, once: a password changed in the keychain meanwhile is archived with,
and the same one leaves the account out, as before (#346). It waits without the vault's lock
(#320): it asks before it takes the lock, and its login, made under the lock, doesn't wait for
one that set off since it asked, but lets the lock go to wait, so that a command that needs the
vault meanwhile isn't turned away as busy.

Each test builds a small demo of its own, and stands in for reading passwords and logging in
with tests/tui/test_live.py's :class:`~tests.tui.test_live.Logins`, which counts the logins, or
with :class:`StandIn` where the archive runs without an app.
"""

import asyncio
import logging
import threading
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest
from textual.pilot import Pilot

from mail_archive.config import Account, Config
from mail_archive.core.db import CACHE_FILE
from mail_archive.core.imap import ImapSession
from mail_archive.core.listing import Folder
from mail_archive.core.logins import REREAD_AFTER, LoginInFlight, LoginRefused
from mail_archive.core.state import Place
from mail_archive.core.sync import LOCK_DIR
from mail_archive.core.vault import VaultBusy, open_vault, vault_lock
from mail_archive.credentials import CredentialError
from mail_archive.demo import MIN_SIZE
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import archiving
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.archiving import ArchiveRequest
from mail_archive.tui.live import Logins as LiveLogins
from mail_archive.tui.widgets.sidebar import AllInboxes, Sidebar
from mail_archive.tui.widgets.status_bar import StatusBar
from mail_archive.tui.work import Job, Reporter
from tests.conftest import DEMO_SEED
from tests.core.test_logins import Clock, candidates, watched
from tests.messages import note
from tests.tui.helpers import SIZE, app_on, config_of, settle
from tests.tui.test_actions import Recorder, to_folder, vault_rows
from tests.tui.test_live import (
    CHANGED,
    REFUSED,
    TAKEN,
    WORK_REFUSED,
    WORK_WAITING,
    Logins,
    live_app,
    notes,
    refusals,
    subjects,
    until,
)
from tests.tui.test_live import refused as work_refused
from tests.tui.test_reader_logins import (
    WORK_PROBLEM,
    Gate,
    in_folder,
    left_in,
    listed,
    open_row,
)
from tests.tui.test_write_logins import Said, after_asking, binned, restore, set_off

#: What the archive says of work's INBOX while work's login is refused: its own opening, then
#: the words the reader uses for the same refusal, and no word of the server's.
WORK_NOTE = f"Nothing archived from INBOX · Work: {WORK_PROBLEM}"


@pytest.fixture
def demo(tmp_path: Path) -> DemoMailbox:
    """A small demo of the test's own, whose servers it may change.

    Returns:
        The demo, built.
    """
    built = DemoMailbox(tmp_path / "demo", size=MIN_SIZE, seed=DEMO_SEED)
    built.build()
    return built


def archive_jobs(demo: DemoMailbox, account: str) -> list[tuple[int, str, int]]:
    """An account's archive jobs in the vault: each one's id, state and how many messages it
    holds. An account the archive left out before it journaled has none."""
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        return vault_db.execute(
            "SELECT j.id, j.state, (SELECT count(*) FROM job_items i WHERE i.job_id = j.id) "
            "FROM jobs j WHERE j.kind = 'archive' AND j.account = ? ORDER BY j.id",
            (account,),
        ).fetchall()


def saved(demo: DemoMailbox, account: str) -> tuple[int, list[tuple[int, str, int]]]:
    """What an account has in the vault: how many messages, and its archive jobs."""
    return len(vault_rows(demo, account)), archive_jobs(demo, account)


def request_for(config: Config, account: str, label: str) -> ArchiveRequest:
    """Ask for an account's INBOX, as ``e`` on the folder does."""
    (found,) = [one for one in config.accounts if one.id == account]
    return ArchiveRequest(found, label, "INBOX", folder="INBOX")


def body() -> tuple[Recorder, Reporter]:
    """A reporter for an archive run on its own, with what it says kept.

    Returns:
        The recorder and the reporter.
    """
    recorder = Recorder()
    return recorder, Reporter(recorder, Job("archive", "Archiving"))  # type: ignore[arg-type]


async def to_inboxes(pilot: Pilot[None], app: MailArchiveApp) -> None:
    """Put the sidebar's cursor on All Inboxes, so that ``e`` asks to archive every account's
    INBOX: one request per account, in one job (#12)."""
    await pilot.press("g", "a", "h")
    await settle(pilot)
    node = app.query_one(Sidebar).cursor_node
    assert node is not None and isinstance(node.data, AllInboxes)


async def archive_ended(pilot: Pilot[None], app: MailArchiveApp) -> list[str]:
    """Wait until the archive job has ended, and the screen has caught up.

    Returns:
        What the run's notifications have said.
    """
    await until(lambda: "archive" not in app.jobs, "the archive")
    await settle(pilot)
    return notes(app)


async def test_an_archive_leaves_out_an_account_whose_login_was_refused(
    demo: DemoMailbox, caplog: pytest.LogCaptureFixture
) -> None:
    """With work's login refused, e on All Inboxes archives personal's INBOX as ever and leaves
    work's out: no login to work's server, not a call on it, and nothing of work's in the
    vault, not even a journaled job. The archive's note says the login was refused and which
    key tries work again, and the refusal's own notification isn't repeated. No log record
    holds the password, or a keyed or plain digest of it (#151, D16)."""
    caplog.set_level(logging.DEBUG)
    logins = Logins(demo, refused="work")
    app = live_app(demo, backends=logins.backends())
    async with app.run_test(size=SIZE) as pilot:
        status = await work_refused(app)
        # Counted once the reader's login is made too: the first message it opens can be new
        # mail synced as the app started, which it fetches on a worker of its own (#245).
        await settle(pilot)
        server, before = demo.servers["work"], saved(demo, "work")
        calls, personal = server.calls.count(), len(logins.tried("personal"))
        await to_inboxes(pilot, app)
        await pilot.press("e")
        said = await archive_ended(pilot, app)
        assert WORK_NOTE in said, said
        assert not [one for one in said if one.startswith("Archive stopped")], said
        assert refusals(app) == [WORK_REFUSED]  # Said once, where it was refused.
        assert status.live == "Work: login refused"
        assert logins.tried("work") == [REFUSED]  # The first sync's alone: e made no login.
        assert server.calls.count() == calls and saved(demo, "work") == before
        # Personal's INBOX was archived in the same e, through a login of its own.
        assert len(logins.tried("personal")) == personal + 1
        assert [one for one in said if " from INBOX · Personal" in one], said
    shown = candidates(app.logins.refused, REFUSED)
    assert caplog.records
    for record in caplog.records:
        logged = f"{record.getMessage()} {record.args!r} {record.exc_text}"
        assert not [text for text in shown if text in logged], record.getMessage()


async def test_a_login_the_server_refuses_as_the_archive_makes_it_stops_that_account(
    demo: DemoMailbox,
) -> None:
    """When nothing is recorded yet and work's server refuses the login the archive makes, as
    after the password was changed elsewhere, that login is recorded and said once, as a sync's
    is; the archive says which key tries work again, and no mail of work's reaches the vault.
    It had journaled work's messages before it logged in, and left that job for the next
    archive, which makes no login at all, as the refusal is recorded by then (#151).

    The app runs without live updates, and the password is changed only once its folder is
    open, so the archive's is the next login there is to make."""
    logins = Logins(demo, refused="work")
    logins.refused.clear()  # Work's server takes its password, until it is changed elsewhere.
    app = app_on(demo, backends=logins.backends())
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        rows = len(vault_rows(demo, "work"))
        await to_folder(pilot, app, "work", "INBOX")
        logins.refused.add(REFUSED)  # Changed elsewhere: the keychain's is refused now.
        before = archive_jobs(demo, "work")
        tried = len(logins.tried("work"))
        await pilot.press("e")
        said = await archive_ended(pilot, app)
        assert WORK_NOTE in said, said
        assert not [one for one in said if one.startswith("Archive stopped")], said
        assert refusals(app) == [WORK_REFUSED] and "work" in app.logins.refused
        assert logins.tried("work")[tried:] == [REFUSED]  # The archive's own, refused.
        assert len(vault_rows(demo, "work")) == rows
        journaled = archive_jobs(demo, "work")
        states = [state for _, state, _ in journaled]
        assert states == [*(state for _, state, _ in before), "active"], journaled
        await pilot.press("e")
        said = await archive_ended(pilot, app)
        assert WORK_NOTE in said and refusals(app) == [WORK_REFUSED]  # Still said once.
        assert logins.tried("work")[tried:] == [REFUSED]  # No login this time.
        assert len(vault_rows(demo, "work")) == rows
        assert archive_jobs(demo, "work") == journaled  # Nothing journaled either.


async def test_an_archive_begun_while_a_refused_login_is_on_its_way_journals_nothing(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """e on work's INBOX while a login of work's with the password its server refuses is on its
    way, as work's first is as the app starts, waits for that login's answer before it journals
    anything: once the server refuses it, the archive leaves work out as for a refusal recorded
    before, with nothing of work's in the vault, not even a journaled job, and says why in its
    own words. That one login is all work's server sees, and its refusal is said once (#151,
    #239)."""
    left_in(demo, "work", "INBOX")
    logins, gate, reached = Logins(demo, refused="work"), threading.Event(), threading.Event()

    def hold(account: Account) -> None:  # Work's first login at the server, whoever makes it.
        if account.id == "work":
            reached.set()
            assert gate.wait(30), "the test never let work's login go"

    logins.hold = hold
    app = live_app(demo, backends=logins.backends())
    turns = watched(app.logins.refused)
    asking: list[int] = []
    ask = LiveLogins.refuses

    def asked(self: LiveLogins, account: Account) -> bool:  # Whose question, so as to see it wait.
        asking.append(threading.get_ident())
        return ask(self, account)

    monkeypatch.setattr(LiveLogins, "refuses", asked)
    async with app.run_test(size=SIZE) as pilot:
        sidebar = app.query_one(Sidebar)

        def on_inbox() -> bool:  # The sidebar has the focus, on the folder: e archives all of it.
            node = sidebar.cursor_node
            under = node.data if node is not None else None
            folder = isinstance(under, Folder) and (under.account, under.name) == ("work", "INBOX")
            return folder and app.focused is sidebar

        try:
            await until(reached.is_set, "a login of work's at the server")
            await in_folder(app, "work", "INBOX")
            await pilot.press("h")
            await until(on_inbox, "the sidebar on work's INBOX")
            before = archive_jobs(demo, "work")
            await pilot.press("e")
            await until(
                lambda: bool(asking) and asking[0] in turns.waiters,
                "the archive waiting for that login's answer",
            )
            assert archive_jobs(demo, "work") == before  # Nothing journaled while it waits.
        finally:
            gate.set()
        said = await archive_ended(pilot, app)
        assert WORK_NOTE in said, said
        assert not [one for one in said if one.startswith("Archive stopped")], said
        assert archive_jobs(demo, "work") == before  # Nor once the refusal came.
        assert logins.tried("work") == [REFUSED]
        assert refusals(app) == [WORK_REFUSED]


@pytest.mark.parametrize("keychain", ["changed", "unchanged"])
async def test_an_archive_begun_while_a_login_since_refused_is_on_its_way_reads_the_password(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch, keychain: str
) -> None:
    """e on work's INBOX while a login of work's is on its way with a password its server now
    refuses, as after the password was changed elsewhere, waits for that login's answer with
    nothing journaled, and then, as that login read the password before e asked, reads it
    itself, once. With the keychain's password changed meanwhile, e journals work's INBOX and
    archives it, logging in with the new one, which ends the refusal; with it unchanged, e
    leaves work out, with nothing journaled and no login, as before. The refusal is said once
    (#346).

    The app runs without live updates, and the reader moves to a message in the vault first, so
    that work's only logins are the one held, on a thread named as its watcher's, and e's."""
    logins, gate = Logins(demo, refused="work"), Gate()
    logins.refused.clear()  # Work's server takes its password, until it is changed elsewhere.
    logins.hold = gate.hold
    app = app_on(demo, backends=logins.backends())
    noted = Said(app)  # Kept however soon the screen drops them, as on a busy machine.
    turns = watched(app.logins.refused)
    asking: list[int] = []
    ask = LiveLogins.refuses

    def asked(self: LiveLogins, account: Account) -> bool:  # Whose question, so as to see it wait.
        asking.append(threading.get_ident())
        return ask(self, account)

    monkeypatch.setattr(LiveLogins, "refuses", asked)
    (work,) = [one for one in app.config.accounts if one.id == "work"]
    answers: list[object] = []

    def log_in() -> None:  # As work's watcher logs in, on a thread of its own.
        try:
            with app.logins.log_in(work):
                answers.append("logged in")
        except LoginRefused as error:
            answers.append(error)

    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        rows = len(vault_rows(demo, "work"))
        await to_folder(pilot, app, "work", "INBOX")
        reader = await open_row(app, listed(app, Place.IN_VAULT)[0])
        assert reader.loaded is not None  # From the vault: the reader logs in no more.
        await settle(pilot)
        logins.refused.add(REFUSED)  # Changed elsewhere: the keychain's is refused now.
        before, tried = archive_jobs(demo, "work"), len(logins.tried("work"))
        watcher = threading.Thread(target=log_in, name="live:work", daemon=True)
        watcher.start()
        try:
            await until(gate.reached.is_set, "the login held at work's server")
            if keychain == "changed":
                logins.passwords["work"] = CHANGED  # The keychain has the new one now.
            reads = logins.reads("work")
            await pilot.press("e")
            # Less than the gate's own 30 seconds, so that a failure lets the held login go first.
            await until(
                lambda: bool(asking) and asking[0] in turns.waiters,
                "e waiting for the held login's answer",
                seconds=20,
            )
            assert archive_jobs(demo, "work") == before and logins.reads("work") == reads
        finally:
            gate.opened.set()
        await until(lambda: not watcher.is_alive(), "the held login")
        await archive_ended(pilot, app)
        said = noted.texts
        (refusal,) = answers
        assert isinstance(refusal, LoginRefused) and refusal.tried
        assert noted.refusals() == [WORK_REFUSED]  # Said once, by the login refused.
        assert not [one for one in said if one.startswith("Archive stopped")], said
        if keychain == "changed":
            assert [one for one in said if one.startswith("Archived ") and "INBOX · Work" in one]
            assert logins.tried("work")[tried:] == [REFUSED, CHANGED]  # The held one's, e's.
            assert logins.reads("work") == reads + 2  # E's question's own read, then its login's.
            assert "work" not in app.logins.refused
        else:
            assert WORK_NOTE in said, said
            assert logins.tried("work")[tried:] == [REFUSED]  # The held one's alone.
            assert logins.reads("work") == reads + 1  # E's question's own read.
            assert "work" in app.logins.refused
    jobs = archive_jobs(demo, "work")
    if keychain == "changed":
        assert len(jobs) == len(before) + 1 and jobs[-1][1] == "done", jobs
        assert len(vault_rows(demo, "work")) > rows
    else:
        assert jobs == before and len(vault_rows(demo, "work")) == rows


@pytest.mark.parametrize("when", ["before e", "after e asked"])
async def test_while_an_archive_waits_for_a_login_on_its_way_the_vault_is_free(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """While a login of work's is held at its server, e on work's INBOX waits for its answer
    without the vault's lock: a restore from the vault bin begun meanwhile, a command that needs
    the vault, isn't turned away as busy. So whether that login set off before e, as the
    watcher's does as the app starts, so that e's question waits for it (#239); or just after e
    asked, as a watcher's reconnection may, so that e's login, made under the lock once the
    messages are journaled, finds it on its way, and e lets the lock go and asks again, which
    waits. Once that login has its answer, e archives work's INBOX, in the one job it journaled,
    which the second try resumes; and e's own login goes once (#320)."""
    item = binned(demo)
    logins, gate = Logins(demo), Gate()
    logins.hold = gate.hold
    app = app_on(demo, backends=logins.backends())
    turns = watched(app.logins.refused)
    asking: list[int] = []
    ask = LiveLogins.refuses

    def asked(self: LiveLogins, account: Account) -> bool:  # Whose question, so as to see it wait.
        asking.append(threading.get_ident())
        return ask(self, account)

    monkeypatch.setattr(LiveLogins, "refuses", asked)
    held: list[threading.Thread] = []
    if when == "after e asked":
        after_asking(monkeypatch, lambda: held.append(set_off(app, gate)))
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        rows = len(vault_rows(demo, "work"))
        await to_folder(pilot, app, "work", "INBOX")
        before, tried = archive_jobs(demo, "work"), len(logins.tried("work"))
        try:
            if when == "before e":
                held.append(set_off(app, gate))
            await pilot.press("e")
            # Less than the gate's own 30 seconds, so that a failure lets the held login go first.
            await until(
                lambda: bool(asking) and asking[0] in turns.waiters,
                "e waiting for the held login's answer",
                seconds=20,
            )
            said = await asyncio.to_thread(restore, app, item)
            assert said and said[0][0].startswith("Back in your vault:"), said
        finally:
            gate.opened.set()
        await until(lambda: not held[0].is_alive(), "the held login")
        noted = await archive_ended(pilot, app)
        assert [one for one in noted if one.startswith("Archived ") and "INBOX · Work" in one]
        assert logins.tried("work")[tried:] == [TAKEN, TAKEN]  # The held login's, then e's.
    jobs = archive_jobs(demo, "work")
    assert len(jobs) == len(before) + 1 and jobs[-1][1] == "done", jobs  # One job, not two.
    assert len(vault_rows(demo, "work")) > rows


@pytest.mark.parametrize("how", ["ctrl+r", "password"])
async def test_the_next_archive_logs_in_once_the_refusal_is_over(
    demo: DemoMailbox, how: str
) -> None:
    """While work's login is refused, e archives nothing of work's. Once ctrl+r's sweep logs in,
    as once the provider lets the account in again, or once the keychain's password changes and
    the last read's wait is over (#152), the next e logs in once, with the password that works,
    and archives work's INBOX (#151).

    The app runs without live updates, so every login here is one the archive, ctrl+r or the
    reader made. The reader moves to a message in the vault before the refusal ends, so that it
    has nothing to open again then, as it would a message it showed as refused (#155)."""
    logins, clock = Logins(demo, refused="work"), Clock()
    app = app_on(demo, backends=logins.backends())
    app.logins.refused.clock = clock
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        rows = len(vault_rows(demo, "work"))
        await to_folder(pilot, app, "work", "INBOX")
        await pilot.press("e")
        assert WORK_NOTE in await archive_ended(pilot, app)
        await pilot.press("e")
        assert WORK_NOTE in await archive_ended(pilot, app)
        # One login in all, whoever made it: the reader's, as it opened the folder's first
        # message, else the first archive's. Neither e after it logs in again.
        assert logins.tried("work") == [REFUSED] and len(vault_rows(demo, "work")) == rows
        reader = await open_row(app, listed(app, Place.IN_VAULT)[0])
        assert reader.loaded is not None and logins.tried("work") == [REFUSED]
        if how == "ctrl+r":
            logins.refused.clear()  # The provider lets the account in again.
            await pilot.press("ctrl+r")
            await until(lambda: "sync" not in app.jobs, "ctrl+r's sync")
            assert "work" not in app.logins.refused
        else:
            logins.passwords["work"] = CHANGED  # The keychain has the new password.
            clock.advance(REREAD_AFTER)
        tried = len(logins.tried("work"))
        await pilot.press("e")
        said = await archive_ended(pilot, app)
        assert logins.tried("work")[tried:] == [logins.passwords["work"]]  # One login, its own.
        assert [one for one in said if " from INBOX · Work" in one], said
        assert "work" not in app.logins.refused
    assert len(vault_rows(demo, "work")) > rows


async def test_once_a_password_is_back_an_archives_login_ends_the_watchers_wait(
    demo: DemoMailbox,
) -> None:
    """While work's password can't be had, its watcher waits, reading it no more, and the status
    bar names work. Once the keychain has it again, and the failed read's half-minute is over
    (#236), e on work's INBOX makes the first login that works, which ends the watcher's wait:
    the watcher logs in on its own, the status bar says live, and new mail in work's INBOX comes
    in without a key, with no sync run. Each login reads the password once, the archive's and
    then the watcher's (#221).

    The reader moves to a message in the vault first, so that it makes no login of its own."""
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
        reader = await open_row(app, listed(app, Place.IN_VAULT)[0])
        assert reader.loaded is not None
        reads, rows = logins.reads("work"), len(vault_rows(demo, "work"))
        await pilot.pause(2 * live.first_backoff)  # A watcher that tried again would have read.
        assert logins.reads("work") == reads and logins.tried("work") == []
        server = demo.servers["work"]
        sweeps = server.calls.count("status", folder="Archive")  # Only a sweep looks there.
        logins.missing.clear()  # As once the keychain is unlocked,
        clock.advance(REREAD_AFTER)  # and the failed read's half-minute is over.
        await pilot.press("e")
        said = await archive_ended(pilot, app)
        assert [one for one in said if " from INBOX · Work" in one], said
        await until(lambda: status.live == "live", "work watched again")
        server.add_message("INBOX", note(906))  # Only IDLE can bring it in now.
        cache_path = demo.backends.data_dir / CACHE_FILE
        await until(lambda: "Note 906" in subjects(cache_path, "work", "INBOX"), "work's new mail")
        await pilot.pause()
        assert server.calls.count("status", folder="Archive") == sweeps and "sync" not in app.jobs
        assert logins.tried("work") == [TAKEN, TAKEN]  # The archive's, then the watcher's own.
        assert logins.reads("work") == reads + 2
    assert len(vault_rows(demo, "work")) > rows


class StandIn:
    """The run's logins as a test stands them in, for an archive run without an app: one
    account's login is refused, either before it is tried or as it is tried.

    Attributes:
        asked: Each account it was asked about, in order.
        logins: Each account a login was made for, in order.
    """

    def __init__(self, demo: DemoMailbox, *, recorded: str = "", refused: str = "") -> None:
        """Stand in for a run's logins.

        Args:
            demo: The demo, whose servers the logins reach.
            recorded: The account whose refusal is recorded already, so no login is made for it.
            refused: The account whose server refuses the login as it is made.
        """
        self._demo = demo
        self._recorded = recorded
        self._refused = refused
        self.asked: list[str] = []
        self.logins: list[str] = []

    def refuses(self, account: Account) -> bool:
        """Whether a login would be refused without being tried."""
        self.asked.append(account.id)
        return account.id == self._recorded

    def problem(self, account: str) -> str:
        """What a refused login's note says, as the app's logins word it."""
        return f"the server refused {account}'s login; ctrl+r tries again"

    def log_in(self, account: Account, *, waits: bool = True) -> ImapSession:
        """Log in to an account's server, or raise as a refused login does."""
        assert not waits, "the archive's login, under the vault's lock, waited for its turn"
        self.logins.append(account.id)
        if account.id == self._refused:
            raise LoginRefused("imap.fennick.test:993 refused the login", tried=True)
        return self._demo.servers[account.id].connect()


@pytest.mark.parametrize("stopped", ["recorded", "refused"])
def test_the_account_a_refusal_stops_leaves_the_requests_after_it_alone(
    demo: DemoMailbox, stopped: str
) -> None:
    """An archive asked for work and then personal archives personal either way work's refusal
    stops it: recorded before, so no login is made for work, or refused as that login is made.
    Work's note names work alone, the archive doesn't say it stopped, and work's own refusal
    doesn't stop it asking about personal (#151)."""
    logins = StandIn(
        demo,
        recorded="work" if stopped == "recorded" else "",
        refused="work" if stopped == "refused" else "",
    )
    config = config_of(demo.backends)
    (personal,) = [one for one in config.accounts if one.id == "personal"]
    requests = [
        request_for(config, "work", "INBOX · Work"),
        # Personal is Gmail, whose mail is archived from All Mail (D2): its whole account.
        ArchiveRequest(personal, "Personal", "Personal"),
    ]
    recorder, reporter = body()
    kept, (rows, was) = len(vault_rows(demo, "personal")), saved(demo, "work")
    archiving.archive(reporter, demo.backends, config, requests, logins=logins)
    said = [text for text, _ in recorder.notes]
    assert said[0] == (
        "Nothing archived from INBOX · Work: the server refused work's login; ctrl+r tries again"
    )
    assert recorder.notes[0][1] == "error"
    assert not [one for one in said if one.startswith("Archive stopped")], said
    assert logins.asked == ["work", "personal"]
    assert logins.logins == (["work", "personal"] if stopped == "refused" else ["personal"])
    assert len(said) > 1 and len(vault_rows(demo, "personal")) > kept
    after_rows, jobs = saved(demo, "work")
    assert after_rows == rows  # Nothing of work's reached the vault either way.
    if stopped == "recorded":
        assert jobs == was  # Journaled nothing: the refusal came before any write.
    else:  # Journaled before the login the server refused: the next archive takes that up.
        assert [state for _, state, _ in jobs] == [*(s for _, s, _ in was), "active"], jobs


class InFlight(StandIn):
    """The run's logins for an archive run without an app, whose first login finds another of
    the account on its way, as one that set off since the archive asked would (#320).

    Attributes:
        free: Whether the vault's lock was free at each question, as a command started then
            would find it.
        turned: Called as the first login finds the other on its way.
    """

    def __init__(self, demo: DemoMailbox, turned: Callable[[], object]) -> None:
        """Stand in for a run's logins whose first login doesn't go.

        Args:
            demo: The demo, whose servers the logins reach.
            turned: Called as the first login finds the other on its way.
        """
        super().__init__(demo)
        self._lock_dir = demo.backends.data_dir / LOCK_DIR
        self._vault = open_vault(demo.vault_root)
        self.free: list[bool] = []
        self.turned = turned
        self._found = False

    def refuses(self, account: Account) -> bool:
        """Answer as ever, noting whether the vault's lock is free as it is asked."""
        try:
            with vault_lock(self._lock_dir, self._vault):
                self.free.append(True)
        except VaultBusy:
            self.free.append(False)
        return super().refuses(account)

    def log_in(self, account: Account, *, waits: bool = True) -> ImapSession:
        """Raise as a login that doesn't wait does while another is on its way, the first time;
        then log in as ever."""
        assert not waits, "the archive's login, under the vault's lock, waited for its turn"
        if not self._found:
            self._found = True
            self.turned()
            raise LoginInFlight("another login of the account is on its way to the server")
        return super().log_in(account, waits=waits)


@pytest.mark.parametrize("stopped", [False, True], ids=["as ever", "asked to stop meanwhile"])
def test_an_archives_login_that_finds_another_on_its_way_lets_the_lock_go_and_tries_again(
    demo: DemoMailbox, stopped: bool
) -> None:
    """An archive's login, made under the vault's lock once work's INBOX is journaled, that finds
    another login of work's on its way isn't sent: the archive lets the lock go, asks again with
    the lock free, which is where it waits for that login's answer, then journals again, which
    resumes the job it made, and logs in, once, and archives. Asked to stop meanwhile, it goes on
    to its run, which cancels the job and says so, as ever (#320)."""
    recorder, reporter = body()
    stop = reporter.job.event.set if stopped else (lambda: None)
    logins = InFlight(demo, stop)
    config = config_of(demo.backends)
    rows, was = saved(demo, "work")
    archiving.archive(
        reporter, demo.backends, config, [request_for(config, "work", "Work")], logins=logins
    )
    said = [text for text, _ in recorder.notes]
    assert logins.asked == ["work", "work"] and logins.free == [True, True]
    assert logins.logins == ["work"]  # Its one login that went, the second.
    after_rows, jobs = saved(demo, "work")
    assert len(jobs) == len(was) + 1, jobs  # One job, resumed by the second try.
    if stopped:
        assert said and said[0].startswith("Archive cancelled: archived 0 "), said
        assert jobs[-1][1] == "cancelled" and after_rows == rows
    else:
        assert said and said[0].startswith("Archived ") and " from Work" in said[0], said
        assert jobs[-1][1] == "done" and after_rows > rows


def test_an_archive_without_the_runs_logins_logs_in_as_ever(demo: DemoMailbox) -> None:
    """Given no logins, an archive opens each session with the account's own password, as the
    command line does, and no refusal is recorded anywhere: what the TUI's other tests, and
    any run without the app, rely on (#151)."""
    config = config_of(demo.backends)
    recorder, reporter = body()
    before = len(vault_rows(demo, "work"))
    archiving.archive(reporter, demo.backends, config, [request_for(config, "work", "Work")])
    said = [text for text, _ in recorder.notes]
    assert said and not [one for one in said if "refused" in one], said
    assert len(vault_rows(demo, "work")) > before


def test_a_password_that_cant_be_read_stops_the_archive_with_the_reason(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asking whether a login would be refused reads the account's password: what that raises
    is said as the archive says any other error, with no traceback, no login and nothing
    archived (#151)."""
    logins = StandIn(demo)

    def unreadable(account: Account) -> bool:
        raise CredentialError("the keychain has no password for account 'work'")

    monkeypatch.setattr(logins, "refuses", unreadable)
    config = config_of(demo.backends)
    recorder, reporter = body()
    before = saved(demo, "work")
    archiving.archive(
        reporter, demo.backends, config, [request_for(config, "work", "Work")], logins=logins
    )
    assert recorder.notes == [
        (
            "Archive stopped: the keychain has no password for account 'work'; archive again to "
            "carry on",
            "error",
        )
    ]
    assert logins.logins == [] and saved(demo, "work") == before
