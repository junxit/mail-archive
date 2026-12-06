"""Live updates' watcher (#13): IDLE on the background connection, the folder syncs it makes, the
flag changes they hand on (#400), the sweeps that borrow it, and what happens when the connection
drops, a lock is held, or the server can't check logins just now (#326).

Each test runs a watcher on a thread of its own, against the fake server, with short timings.
"""

import json
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from functools import partial
from pathlib import Path

import pytest

from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.imap import ImapConnectionError, ImapLoginError, ImapSession
from mail_archive.core.live import (
    AccountWatcher,
    Ended,
    FolderSynced,
    LiveEvent,
    LoginsDown,
    NoPassword,
    Offline,
    Refused,
    Watching,
)
from mail_archive.core.sync import LOCK_DIR, SyncAlreadyRunning, account_lock, sync_account
from mail_archive.demo.fake_server import FakeImapServer
from tests.messages import note

ACCOUNT = "work"

#: What reading the account's password says while the keychain has none for it (#126).
MISSING = "the keychain has no password for account 'work'"

#: What a server says as it fails a login only for now, as Dovecot does while its check of
#: logins is down (RFC 5530); and what the IMAP adapter makes of it, as of any login it fails.
FOR_NOW = "[UNAVAILABLE] Temporary authentication failure."
LOGINS_DOWN = f"imap.example.test:993 refused the login: {FOR_NOW}"

#: How a test scripts a login that the server fails only for now, and one that can't reach it.
DOWN = (ImapLoginError, LOGINS_DOWN)
GONE = (ImapConnectionError, "couldn't connect to imap.example.test:993: it timed out")


class PasswordError(Exception):
    """A password that can't be had, as the TUI's ``CredentialError`` says, which core doesn't
    import (#126)."""


class Events:
    """What a watcher reports, kept for a test, from the watcher's thread."""

    def __init__(self) -> None:
        """Hold none yet."""
        self._lock = threading.Lock()
        self._events: list[LiveEvent] = []

    def __call__(self, event: LiveEvent) -> None:
        """Keep an event."""
        with self._lock:
            self._events.append(event)

    def of[E](self, kind: type[E]) -> list[E]:
        """The events of a kind, oldest first."""
        with self._lock:
            return [event for event in self._events if isinstance(event, kind)]

    def wait_for[E](self, kind: type[E], count: int = 1, seconds: float = 10.0) -> list[E]:
        """Wait until a number of events of a kind have come.

        Returns:
            Them, oldest first.

        Raises:
            AssertionError: If they haven't within ``seconds``.
        """
        until(lambda: len(self.of(kind)) >= count, f"{count} {kind.__name__}", seconds)
        return self.of(kind)


def until(condition: Callable[[], bool], what: str, seconds: float = 10.0) -> None:
    """Wait until a condition holds.

    Raises:
        AssertionError: If it doesn't within ``seconds``.
    """
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.01)


@contextmanager
def watching(
    open_session: Callable[[], ImapSession],
    data_dir: Path,
    *,
    no_password: tuple[type[Exception], ...] = (),
    flags_changed: Callable[[Sequence[tuple[str, int, int, frozenset[str]]]], object] | None = None,
    **timings: float,
) -> Iterator[tuple[AccountWatcher, Events]]:
    """Run a watcher on a thread, named as the TUI names a watcher's, and stop it afterwards.

    Args:
        open_session: How it connects.
        data_dir: Its app data dir.
        no_password: What ``open_session`` raises when the password can't be had.
        flags_changed: Told of the flag changes each folder sync reads (#400); None for none.
        **timings: Its timings, short ones by default.

    Yields:
        The watcher and what it reports.
    """
    events = Events()
    timings = {"retry_seconds": 0.2, "first_backoff": 0.05, "max_backoff": 0.4, **timings}
    watcher = AccountWatcher(
        ACCOUNT,
        open_session,
        data_dir,
        events,
        no_password=no_password,
        flags_changed=flags_changed,
        **timings,
    )
    thread = threading.Thread(target=watcher.run, name=f"live:{ACCOUNT}")
    thread.start()
    try:
        yield watcher, events
    finally:
        watcher.stop()
        thread.join(10)
        assert not thread.is_alive(), "the watcher didn't stop"


def subjects(data_dir: Path, folder: str = "INBOX") -> list[str]:
    """The subjects of the mail the cache holds as present in a folder."""
    with closing(connect(data_dir / CACHE_FILE, CACHE)) as cache:
        rows = cache.execute(
            "SELECT m.subject FROM server_messages m JOIN folders f ON f.id = m.folder_id "
            "WHERE f.account = ? AND f.name = ? AND m.present = 1 ORDER BY m.uid",
            (ACCOUNT, folder),
        ).fetchall()
    return [row[0] for row in rows]


def flags(data_dir: Path, uid: int = 1) -> list[str]:
    """The flags the cache holds for a message in INBOX."""
    with closing(connect(data_dir / CACHE_FILE, CACHE)) as cache:
        (value,) = cache.execute(
            "SELECT m.flags FROM server_messages m JOIN folders f ON f.id = m.folder_id "
            "WHERE f.account = ? AND f.name = 'INBOX' AND m.uid = ?",
            (ACCOUNT, uid),
        ).fetchone()
    return json.loads(value)


def sweep(watcher: AccountWatcher, data_dir: Path, *, then: Callable[[], object]) -> None:
    """Sweep the account on the watcher's connection, as the TUI's periodic sync does, then run
    ``then`` while the sweep still holds the connection."""
    with closing(connect(data_dir / CACHE_FILE, CACHE)) as cache, watcher.lend() as session:
        assert sync_account(session, cache, ACCOUNT).swept
        then()


@pytest.fixture
def server() -> FakeImapServer:
    """A plain server with one note in INBOX."""
    built = FakeImapServer()
    built.add_message("INBOX", note(1))
    return built


def test_new_mail_is_synced_as_it_arrives(server: FakeImapServer, tmp_path: Path) -> None:
    """The watcher syncs INBOX as it starts, then waits in IDLE; new mail is in the cache within
    moments of arriving, on the same one connection."""
    with watching(server.connect, tmp_path) as (_, events):
        (watching_event,) = events.wait_for(Watching)
        assert watching_event == Watching(ACCOUNT, "INBOX")
        assert subjects(tmp_path) == ["Note 1"]
        server.add_message("INBOX", note(2))
        started = time.monotonic()
        until(lambda: subjects(tmp_path) == ["Note 1", "Note 2"], "the new mail")
        assert time.monotonic() - started < 2
        synced = events.of(FolderSynced)[-1]
        assert [one.new for one in synced.result.folders] == [1]
        assert not synced.sweep_wanted
        # The watcher goes back into IDLE once it has synced; wait for it, rather than leave
        # the block, which stops the watcher before it gets there on a loaded machine.
        until(lambda: server.calls.count("idle") >= 2, "the IDLE after the sync")
    assert server.calls.count("idle") >= 2
    assert {call.session for call in server.calls} == {1}


def test_on_gmail_it_watches_all_mail(tmp_path: Path) -> None:
    """On Gmail, INBOX is a view of All Mail, so All Mail is the folder watched and synced."""
    server = FakeImapServer(gmail=True)
    with watching(server.connect, tmp_path) as (_, events):
        (event,) = events.wait_for(Watching)
        assert event.folder == "[Gmail]/All Mail"
        server.add_message("INBOX", note(5))
        until(lambda: subjects(tmp_path, "[Gmail]/All Mail") == ["Note 5"], "the new mail")


def test_a_dropped_connection_comes_back_after_a_wait_without_duplicate_rows(
    server: FakeImapServer, tmp_path: Path
) -> None:
    """When the connection drops during IDLE, the watcher says so, waits, reconnects and syncs
    what came meanwhile; each message is in the cache once."""
    with watching(server.connect, tmp_path) as (_, events):
        events.wait_for(Watching)
        # The next IDLE drops, once mail comes; the new mail ends the one under way.
        server.before("idle", lambda: server.add_message("INBOX", note(3)))
        server.fail("idle")
        server.add_message("INBOX", note(2))
        (offline,) = events.wait_for(Offline)
        assert offline.retry_in == 0.05
        events.wait_for(Watching, 2)
        notes = ["Note 1", "Note 2", "Note 3"]
        until(lambda: subjects(tmp_path) == notes, "the mail from meanwhile")
        server.add_message("INBOX", note(4))
        until(lambda: subjects(tmp_path) == [*notes, "Note 4"], "the new mail")
    assert len({call.session for call in server.calls}) == 2


def test_each_failure_in_a_row_doubles_the_wait_up_to_the_longest(tmp_path: Path) -> None:
    """A server that can't be reached is tried again after a wait that doubles each time, up to
    the longest; once a connection works, the wait starts over."""
    server = FakeImapServer()
    failures = 5

    def open_session() -> ImapSession:
        nonlocal failures
        if failures:
            failures -= 1
            raise ImapConnectionError("couldn't connect to imap.example.test:993: it timed out")
        return server.connect()

    with watching(open_session, tmp_path, first_backoff=0.01, max_backoff=0.04) as (_, events):
        events.wait_for(Watching)
        waits = [event.retry_in for event in events.of(Offline)]
        assert waits == [0.01, 0.02, 0.04, 0.04, 0.04]
        assert "timed out" in events.of(Offline)[0].reason
        server.fail("idle")  # The next IDLE drops, after the one that new mail ends.
        server.add_message("INBOX", note(1))
        assert events.wait_for(Offline, 6)[-1].retry_in == 0.01


def test_it_yields_to_another_sync_and_tries_again(server: FakeImapServer, tmp_path: Path) -> None:
    """While another sync holds the account's lock, the watcher's sync of new mail waits, and
    goes ahead soon after the lock is free."""
    with watching(server.connect, tmp_path) as (_, events):
        events.wait_for(Watching)
        with account_lock(tmp_path / LOCK_DIR, ACCOUNT):
            server.add_message("INBOX", note(2))
            time.sleep(0.5)  # More than the retry's wait: it tried, and yielded.
            assert subjects(tmp_path) == ["Note 1"]
        until(lambda: subjects(tmp_path) == ["Note 1", "Note 2"], "the sync after the lock")


def test_a_sweep_borrows_the_one_connection(server: FakeImapServer, tmp_path: Path) -> None:
    """lend() hands the sweep the watcher's own connection, with the account's lock held; the
    watcher waits meanwhile, then goes back to IDLE."""
    with watching(server.connect, tmp_path) as (watcher, events):
        events.wait_for(Watching)
        with watcher.lend() as session:
            assert session.status("INBOX").messages == 1
            with pytest.raises(SyncAlreadyRunning):
                with account_lock(tmp_path / LOCK_DIR, ACCOUNT):
                    pass
            idles = server.calls.count("idle")
            time.sleep(0.2)
            assert server.calls.count("idle") == idles  # The watcher waits for it.
        until(lambda: server.calls.count("idle") > idles, "the next IDLE")
    assert {call.session for call in server.calls} == {1}


@pytest.mark.parametrize("without", [(), ("CONDSTORE",)], ids=["condstore", "no-condstore"])
def test_after_a_quiet_sweep_the_watcher_sends_no_list_or_status(
    tmp_path: Path, without: tuple[str, ...]
) -> None:
    """After a sweep that found nothing new, the watcher opens its folder again, sees it holds
    what the sweep left in the cache, and goes back to IDLE without a sync of its own: a quiet
    cycle costs one STATUS per folder, the sweep's (D15), with CONDSTORE or without."""
    server = FakeImapServer(without=without)
    server.add_message("INBOX", note(1))
    with watching(server.connect, tmp_path) as (watcher, events):
        events.wait_for(Watching)
        synced = len(events.of(FolderSynced))
        sweep(watcher, tmp_path, then=server.calls.clear)
        until(lambda: server.calls.count("idle") == 1, "the next IDLE")
        assert [call.command for call in server.calls] == ["EXAMINE", "IDLE"]
        assert len(events.of(FolderSynced)) == synced


def test_mail_that_comes_between_a_sweep_and_the_examine_is_synced(
    server: FakeImapServer, tmp_path: Path
) -> None:
    """Mail delivered after the sweep's STATUS, just before the watcher opens its folder again,
    is in the folder as opened, which IDLE never reports; the EXAMINE's counters aren't those
    the sweep left in the cache, so the watcher syncs it."""
    with watching(server.connect, tmp_path) as (watcher, events):
        events.wait_for(Watching)
        deliver = partial(server.add_message, "INBOX", note(2))
        sweep(watcher, tmp_path, then=partial(server.before, "examine", deliver))
        until(lambda: subjects(tmp_path) == ["Note 1", "Note 2"], "the mail from between")


def test_a_flag_change_between_a_sweep_and_the_examine_is_synced(
    server: FakeImapServer, tmp_path: Path
) -> None:
    """With CONDSTORE, a flag another client changes after the sweep's STATUS, just before the
    watcher opens its folder again, raises the HIGHESTMODSEQ the EXAMINE reports, so the
    watcher syncs the change, which IDLE never reports either."""
    with watching(server.connect, tmp_path) as (watcher, events):
        events.wait_for(Watching)
        assert flags(tmp_path) == []
        flag = partial(server.set_flags, "INBOX", 1, {"\\Flagged"})
        sweep(watcher, tmp_path, then=partial(server.before, "examine", flag))
        until(lambda: flags(tmp_path) == ["\\Flagged"], "the flag change")


def test_a_folder_syncs_flag_changes_go_to_its_hook_before_it_lets_the_lock_go(
    server: FakeImapServer, tmp_path: Path
) -> None:
    """The flag changes a folder sync reads go to the caller's hook, all at once, on the
    watcher's thread, while it still holds the account's sync lock, and before it reports the
    sync: so that no later sync, which can read a newer change, renames vault files for it first
    (#400). A sync that changes no flags, as one of new mail, tells it so, with none, so that
    the renames a busy vault left owed are made at the next sync that finds it free (#420)."""
    told: list[tuple[str, list[tuple[str, int, frozenset[str]]], bool, int]] = []

    def hook(changes: Sequence[tuple[str, int, int, frozenset[str]]]) -> None:
        try:
            with account_lock(tmp_path / LOCK_DIR, ACCOUNT):
                held = False
        except SyncAlreadyRunning:
            held = True
        read = [(folder, uid, flags) for folder, _, uid, flags in changes]
        told.append((threading.current_thread().name, read, held, len(events.of(FolderSynced))))

    thread = f"live:{ACCOUNT}"
    with watching(server.connect, tmp_path, flags_changed=hook) as (_, events):
        events.wait_for(Watching)
        server.add_message("INBOX", note(2))
        events.wait_for(FolderSynced, 2)  # As it started, then the new mail.
        assert told == [(thread, [], True, 0), (thread, [], True, 1)]
        with account_lock(tmp_path / LOCK_DIR, ACCOUNT):  # So that one sync reads both.
            server.set_flags("INBOX", 1, {"\\Flagged"})
            server.set_flags("INBOX", 2, {"\\Seen", "\\Answered"})
        events.wait_for(FolderSynced, 3)
    assert told[2:] == [
        (
            thread,
            [("INBOX", 1, {"\\Flagged"}), ("INBOX", 2, {"\\Answered", "\\Seen"})],
            True,
            2,
        )
    ]
    assert [one.changed for one in events.of(FolderSynced)[2].result.folders] == [2]


def test_a_sweep_is_refused_at_once_while_another_sync_holds_the_lock(
    server: FakeImapServer, tmp_path: Path
) -> None:
    """While another sync holds the account's lock, lend() refuses at once, and the watcher goes
    on with its connection."""
    with watching(server.connect, tmp_path) as (watcher, events):
        events.wait_for(Watching)
        with account_lock(tmp_path / LOCK_DIR, ACCOUNT):
            with pytest.raises(SyncAlreadyRunning):
                with watcher.lend():
                    raise AssertionError("lent while another sync held the lock")
        server.add_message("INBOX", note(2))
        until(lambda: subjects(tmp_path) == ["Note 1", "Note 2"], "the new mail")


def test_idle_is_issued_again_when_its_time_is_up(server: FakeImapServer, tmp_path: Path) -> None:
    """Each IDLE ends when its time is up, and another begins: RFC 2177's 29 minutes, here
    shortened."""
    with watching(server.connect, tmp_path, idle_seconds=0.1) as (_, events):
        events.wait_for(Watching)
        until(lambda: server.calls.count("idle") >= 4, "IDLE issued again")
    assert len(events.of(Watching)) == 1


def test_mail_gone_asks_for_a_sweep(server: FakeImapServer, tmp_path: Path) -> None:
    """When mail leaves the folder, the sync of it says a sweep is wanted, since "only copy"
    can't be shown again until one completes (D9, invariant 3)."""
    with watching(server.connect, tmp_path) as (_, events):
        events.wait_for(Watching)
        server.expunge("INBOX", [1])
        until(lambda: events.of(FolderSynced)[-1].sweep_wanted, "a sweep wanted")
        assert subjects(tmp_path) == []


def test_another_error_as_it_logs_in_ends_the_watching(tmp_path: Path) -> None:
    """An error that logging in raises, of a kind that doesn't say the password can't be had,
    ends the watching, saying why, rather than trying again."""
    tries = 0
    error = RuntimeError("the keychain's backend broke")

    def open_session() -> ImapSession:
        nonlocal tries
        tries += 1
        raise error

    with watching(open_session, tmp_path, no_password=(PasswordError,)) as (_, events):
        (ended,) = events.wait_for(Ended)
        assert ended.reason == str(error)
        time.sleep(0.2)
    assert tries == 1


def test_a_password_that_cant_be_had_waits_for_a_sweeps_login(
    server: FakeImapServer, tmp_path: Path
) -> None:
    """A password that can't be had, as when the keychain has none for the account, doesn't end
    the watching (#126): the watcher says why, and waits, reading the password no more on its
    own, since each sweep reads it anyway. A sweep whose own read fails leaves it waiting; once
    a sweep's login works, the watcher takes that connection, with no login of its own, and new
    mail is synced as it arrives."""
    reads = 0
    logins: list[ImapSession] = []

    def unreadable() -> ImapSession:
        nonlocal reads
        reads += 1
        raise PasswordError(MISSING)

    def works() -> ImapSession:
        logins.append(server.connect())
        return logins[-1]

    with watching(unreadable, tmp_path, no_password=(PasswordError,), max_backoff=0.05) as (
        watcher,
        events,
    ):
        assert events.wait_for(NoPassword) == [NoPassword(ACCOUNT, MISSING)]
        time.sleep(0.3)  # Several of the longest waits before reconnecting.
        assert reads == 1 and events.of(Watching) == [] and events.of(Ended) == []
        with pytest.raises(PasswordError), watcher.lend():  # The watcher's own way: unreadable.
            pass
        time.sleep(0.2)
        assert reads == 2 and events.of(Watching) == []
        with closing(connect(tmp_path / CACHE_FILE, CACHE)) as cache, watcher.lend(works) as lent:
            assert sync_account(lent, cache, ACCOUNT).swept
        events.wait_for(Watching)
        server.add_message("INBOX", note(2))
        until(lambda: subjects(tmp_path) == ["Note 1", "Note 2"], "the new mail")
        assert watcher._session is logins[0]
    assert (reads, len(logins)) == (2, 1)
    assert events.of(NoPassword) == [NoPassword(ACCOUNT, MISSING)]
    assert events.of(Ended) == [Ended(ACCOUNT, None)]


class Keychain:
    """Reading the account's password and logging in, as a test stands them in: the password
    can be missing, as when the keychain has none for the account, and each read is counted.

    Attributes:
        missing: Whether the password can't be had: a read raises :class:`PasswordError`.
        reads: How many times the password has been read.
        logins: The sessions logged in, oldest first.
    """

    def __init__(self, server: FakeImapServer, *, missing: bool) -> None:
        """Stand in for an account's logins to a server.

        Args:
            server: The server the logins reach.
            missing: Whether the password can't be had at first.
        """
        self._server = server
        self._lock = threading.Lock()
        self.missing = missing
        self.reads = 0
        self.logins: list[ImapSession] = []

    def open_session(self) -> ImapSession:
        """Read the password, then log in with it, as the watcher's opener does."""
        with self._lock:
            self.reads += 1
            if self.missing:
                raise PasswordError(MISSING)
        session = self._server.connect()
        with self._lock:
            self.logins.append(session)
        return session


def test_any_login_that_works_ends_the_wait_for_a_password(
    server: FakeImapServer, tmp_path: Path
) -> None:
    """While the account's password can't be had, the watcher waits, reading it no more on its
    own, and the password coming back changes nothing by itself. Once a login of the account
    works on another thread, as the reader's or an archive's, which keep their sessions, the
    watcher is told so, and ends its wait: it logs in on its own, once, with no sweep, and new
    mail is synced as it arrives (#126, #221)."""
    keychain = Keychain(server, missing=True)
    with watching(
        keychain.open_session, tmp_path, no_password=(PasswordError,), max_backoff=0.05
    ) as (watcher, events):
        assert events.wait_for(NoPassword) == [NoPassword(ACCOUNT, MISSING)]
        keychain.missing = False  # Back, as once the keychain is unlocked,
        time.sleep(0.3)  # which the watcher can't see: several of the longest waits.
        assert (keychain.reads, keychain.logins) == (1, []) and events.of(Watching) == []
        told = threading.Thread(target=watcher.login_worked)  # As the reader's thread tells it.
        told.start()
        told.join(5)
        events.wait_for(Watching)
        server.add_message("INBOX", note(2))
        until(lambda: subjects(tmp_path) == ["Note 1", "Note 2"], "the new mail")
        assert watcher._session is keychain.logins[0]
    assert (keychain.reads, len(keychain.logins)) == (2, 1)
    assert events.of(NoPassword) == [NoPassword(ACCOUNT, MISSING)]
    assert events.of(Ended) == [Ended(ACCOUNT, None)]


def test_a_login_that_worked_before_the_watchers_own_doesnt_end_its_wait(
    server: FakeImapServer, tmp_path: Path
) -> None:
    """A login that worked before the watcher's own began, as the reader's while the watcher
    still had its connection, doesn't end the wait that the watcher's own failure starts: when
    the connection drops and the password can no longer be had, the watcher reads it once, and
    waits, rather than log in again at once. A login that works after does end it (#221)."""
    keychain = Keychain(server, missing=False)
    with watching(
        keychain.open_session, tmp_path, no_password=(PasswordError,), max_backoff=0.05
    ) as (watcher, events):
        events.wait_for(Watching)
        watcher.login_worked()  # The reader's, say, while the watcher has its connection.
        keychain.missing = True  # The keychain locks,
        server.fail("idle")  # and the next IDLE drops,
        server.add_message("INBOX", note(2))  # once the new mail ends the one under way.
        events.wait_for(NoPassword)
        time.sleep(0.3)  # Several of the longest waits before reconnecting.
        assert keychain.reads == 2 and len(events.of(NoPassword)) == 1
        assert len(events.of(Watching)) == 1
        keychain.missing = False
        watcher.login_worked()  # One that works now.
        events.wait_for(Watching, 2)
        until(lambda: subjects(tmp_path) == ["Note 1", "Note 2"], "the mail from meanwhile")
    assert (keychain.reads, len(keychain.logins)) == (3, 2)


def test_a_login_that_works_leaves_a_refused_watcher_waiting_for_a_sweeps_login(
    tmp_path: Path,
) -> None:
    """A login of the account that works elsewhere doesn't end the wait after a refused login,
    which a sweep's login alone ends, as before: after a refusal, the watcher never logs in again
    on its own (#112, #221)."""
    refusals = 0

    def refused() -> ImapSession:
        nonlocal refusals
        refusals += 1
        raise ImapLoginError("the server refused the login")

    with watching(refused, tmp_path, max_backoff=0.05) as (watcher, events):
        events.wait_for(Refused)
        watcher.login_worked()
        time.sleep(0.3)  # Several of the longest waits before reconnecting.
        assert refusals == 1 and len(events.of(Refused)) == 1 and events.of(Watching) == []


def test_after_a_refused_login_the_watcher_waits_for_a_sweeps_login(
    server: FakeImapServer, tmp_path: Path
) -> None:
    """A refused login doesn't end the watching, but the watcher never logs in again on its own,
    since a server may lock an account that keeps failing to (#112): it says why, and waits. A
    sweep whose own login is refused leaves it waiting; once a sweep's login works, the watcher
    takes that connection, with no login of its own, and new mail is synced as it arrives."""
    refusals = 0
    logins: list[ImapSession] = []

    def refused() -> ImapSession:
        nonlocal refusals
        refusals += 1
        raise ImapLoginError("the server refused the login")

    def works() -> ImapSession:
        logins.append(server.connect())
        return logins[-1]

    with watching(refused, tmp_path, max_backoff=0.05) as (watcher, events):
        assert events.wait_for(Refused) == [Refused(ACCOUNT, "the server refused the login")]
        time.sleep(0.3)  # Several of the longest waits before reconnecting.
        assert refusals == 1 and events.of(Watching) == [] and events.of(Ended) == []
        with pytest.raises(ImapLoginError), watcher.lend():  # The watcher's own way: refused.
            pass
        time.sleep(0.2)
        assert refusals == 2 and events.of(Watching) == []
        with closing(connect(tmp_path / CACHE_FILE, CACHE)) as cache, watcher.lend(works) as lent:
            assert sync_account(lent, cache, ACCOUNT).swept
        events.wait_for(Watching)
        server.add_message("INBOX", note(2))
        until(lambda: subjects(tmp_path) == ["Note 1", "Note 2"], "the new mail")
        assert watcher._session is logins[0]
    assert (refusals, len(logins)) == (2, 1)
    assert events.of(Ended) == [Ended(ACCOUNT, None)]


class Answers:
    """Logging in as a server answers each try in turn, its last answer again after that: an
    error, made anew for each try, or, for None, a session (#326).

    Attributes:
        tries: When each try was made, on the monotonic clock, oldest first.
        sessions: The sessions logged in, oldest first.
    """

    def __init__(
        self, server: FakeImapServer, *answers: tuple[type[Exception], str] | None
    ) -> None:
        """Script the answers.

        Args:
            server: The server that a try which isn't failed logs in to.
            *answers: Each try's answer: an error's kind and words, or None to log in.
        """
        self._server = server
        self._answers = answers
        self._lock = threading.Lock()
        self.tries: list[float] = []
        self.sessions: list[ImapSession] = []

    def open_session(self) -> ImapSession:
        """Log in, or fail, as the next answer says."""
        with self._lock:
            self.tries.append(time.monotonic())
            answer = self._answers[min(len(self.tries), len(self._answers)) - 1]
        if answer is not None:
            kind, said = answer
            raise kind(said)
        session = self._server.connect()
        with self._lock:
            self.sessions.append(session)
        return session


def test_a_login_failed_only_for_now_is_tried_again_on_its_own(
    server: FakeImapServer, tmp_path: Path
) -> None:
    """A login the server fails only for now, saying [UNAVAILABLE] as its check of logins is
    down, isn't a refusal (#326): the watcher says so, with the server's words from the code on
    and its wait, then logs in again on its own once the wait is over, with no sweep, and
    watches: new mail is synced as it arrives."""
    answers = Answers(server, DOWN, None)
    with watching(answers.open_session, tmp_path, unavailable_backoff=0.3) as (watcher, events):
        events.wait_for(Watching)
        assert events.of(LoginsDown) == [LoginsDown(ACCOUNT, FOR_NOW, 0.3)]
        assert events.of(Refused) == [] and events.of(Offline) == []
        waited = answers.tries[1] - answers.tries[0]
        assert 0.3 <= waited < 5, f"it logged in again {waited:.2f} s later"
        server.add_message("INBOX", note(2))
        until(lambda: subjects(tmp_path) == ["Note 1", "Note 2"], "the new mail")
        assert watcher._session is answers.sessions[0]
    assert len(answers.tries) == 2


def test_each_login_failed_only_for_now_doubles_the_wait_up_to_the_longest(
    tmp_path: Path,
) -> None:
    """Each login in a row that the server fails only for now doubles the wait before the
    watcher's next, from a first wait of its own, longer than a dropped connection's, up to the
    longest. A connection that can't be made meanwhile doubles the same wait, as one more
    failure in the row; once a login works, and an IDLE ends as it should, it starts over
    (#326)."""
    server = FakeImapServer()
    answers = Answers(server, DOWN, DOWN, GONE, DOWN, DOWN, DOWN, None)
    timings = {"first_backoff": 0.005, "unavailable_backoff": 0.01, "max_backoff": 0.08}
    with watching(answers.open_session, tmp_path, **timings) as (_, events):
        events.wait_for(Watching)
        waits = [
            (type(event), event.retry_in)
            for event in events.of(object)
            if isinstance(event, LoginsDown | Offline)
        ]
        assert waits == [
            (LoginsDown, 0.01),
            (LoginsDown, 0.02),
            (Offline, 0.04),
            (LoginsDown, 0.08),
            (LoginsDown, 0.08),
            (LoginsDown, 0.08),
        ]
        assert {event.reason for event in events.of(LoginsDown)} == {FOR_NOW}
        server.fail("idle")  # The next IDLE drops, after the one that new mail ends.
        server.add_message("INBOX", note(1))
        assert events.wait_for(Offline, 2)[-1].retry_in == 0.005


def test_once_the_server_refuses_the_login_the_watcher_waits_for_a_sweeps_login(
    tmp_path: Path,
) -> None:
    """Once the server checks logins again and refuses the watcher's, the watcher logs in no
    more on its own, as after any refusal (#112): it says the login was refused, and waits for a
    sweep's login (#326)."""
    refusal = (ImapLoginError, "the server refused the login")
    answers = Answers(FakeImapServer(), DOWN, refusal)
    timings = {"unavailable_backoff": 0.05, "max_backoff": 0.05}
    with watching(answers.open_session, tmp_path, **timings) as (_, events):
        assert events.wait_for(Refused) == [Refused(ACCOUNT, "the server refused the login")]
        time.sleep(0.3)  # Several of the longest waits.
        assert len(answers.tries) == 2 and len(events.of(LoginsDown)) == 1
        assert events.of(Watching) == [] and events.of(Ended) == []


def test_a_sweeps_login_that_works_ends_the_wait_to_log_in_again(
    server: FakeImapServer, tmp_path: Path
) -> None:
    """While the watcher waits to log in again, as the server failed its login only for now, a
    sweep whose own login the server fails so too leaves it waiting; one whose login works lends
    it the connection, on which it watches at once, with no login of its own, rather than once
    its wait is over (#326)."""
    answers = Answers(server, DOWN)
    logins: list[ImapSession] = []

    def works() -> ImapSession:
        logins.append(server.connect())
        return logins[-1]

    timings = {"unavailable_backoff": 60.0, "max_backoff": 60.0}
    with watching(answers.open_session, tmp_path, **timings) as (watcher, events):
        assert events.wait_for(LoginsDown) == [LoginsDown(ACCOUNT, FOR_NOW, 60.0)]
        with pytest.raises(ImapLoginError), watcher.lend():  # The watcher's own way: down.
            pass
        time.sleep(0.2)
        assert len(answers.tries) == 2 and events.of(Watching) == []
        with closing(connect(tmp_path / CACHE_FILE, CACHE)) as cache, watcher.lend(works) as lent:
            assert sync_account(lent, cache, ACCOUNT).swept
        events.wait_for(Watching, seconds=5)
        server.add_message("INBOX", note(2))
        until(lambda: subjects(tmp_path) == ["Note 1", "Note 2"], "the new mail")
        assert watcher._session is logins[0]
    assert (len(answers.tries), len(logins)) == (2, 1)
    assert len(events.of(LoginsDown)) == 1


def test_a_try_that_cant_reach_the_server_or_read_the_password_says_so(tmp_path: Path) -> None:
    """A try of the watcher's own to log in again, after the server failed its login only for
    now, that can't reach the server says the watcher is offline, and another follows once the
    wait is over; one whose password can't be had says so, and the watcher then waits for a
    sweep's login, reading it no more on its own (#126, #326)."""
    answers = Answers(FakeImapServer(), DOWN, GONE, DOWN, (PasswordError, MISSING))
    open_session = answers.open_session
    timings = {"first_backoff": 0.01, "unavailable_backoff": 0.01, "max_backoff": 0.05}
    with watching(open_session, tmp_path, no_password=(PasswordError,), **timings) as (_, events):
        events.wait_for(NoPassword)
        time.sleep(0.3)  # Several of the longest waits.
        assert [type(event) for event in events.of(object)] == [
            LoginsDown,
            Offline,
            LoginsDown,
            NoPassword,
        ]
        assert len(answers.tries) == 4


def test_without_idle_watching_ends_but_sweeps_still_borrow(tmp_path: Path) -> None:
    """A server without IDLE can't be watched; a sweep still gets a connection, its own, which
    is logged out after."""
    server = FakeImapServer(without={"IDLE"})
    with watching(server.connect, tmp_path) as (watcher, events):
        (ended,) = events.wait_for(Ended)
        assert ended.reason is not None and "IDLE" in ended.reason
        with watcher.lend() as session:
            assert session.status("INBOX").messages == 0
    assert server.calls.count("LOGOUT") == 2


def test_stop_ends_an_idle_at_once(server: FakeImapServer, tmp_path: Path) -> None:
    """stop() ends the watching within moments, closing the connection without DONE or
    LOGOUT; the last event says it was asked."""
    events = Events()
    watcher = AccountWatcher(ACCOUNT, server.connect, tmp_path, events)
    thread = threading.Thread(target=watcher.run)
    thread.start()
    events.wait_for(Watching)
    started = time.monotonic()
    watcher.stop()
    thread.join(5)
    assert not thread.is_alive()
    assert time.monotonic() - started < 1
    assert events.of(Ended) == [Ended(ACCOUNT, None)]
    assert server.calls.count("abort") == 1
    assert server.calls.count("LOGOUT") == 0


def test_stop_ends_a_wait_to_log_in_again_at_once(tmp_path: Path) -> None:
    """stop() ends the watching within a second while the watcher waits to log in again, as the
    server failed its login only for now, however long its wait, as quitting does (#326)."""
    events = Events()
    answers = Answers(FakeImapServer(), DOWN)
    watcher = AccountWatcher(
        ACCOUNT, answers.open_session, tmp_path, events, unavailable_backoff=60.0
    )
    thread = threading.Thread(target=watcher.run)
    thread.start()
    assert events.wait_for(LoginsDown) == [LoginsDown(ACCOUNT, FOR_NOW, 60.0)]
    started = time.monotonic()
    watcher.stop()
    thread.join(5)
    assert not thread.is_alive()
    assert time.monotonic() - started < 1
    assert events.of(Ended) == [Ended(ACCOUNT, None)]
    assert len(answers.tries) == 1
