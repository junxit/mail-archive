"""Live updates' watcher (#13): IDLE on the background connection, the folder syncs it makes, the
sweeps that borrow it, and what happens when the connection drops or a lock is held.

Each test runs a watcher on a thread of its own, against the fake server, with short timings.
"""

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.imap import ImapConnectionError, ImapLoginError, ImapSession
from mail_archive.core.live import (
    AccountWatcher,
    Ended,
    FolderSynced,
    LiveEvent,
    Offline,
    Watching,
)
from mail_archive.core.sync import LOCK_DIR, SyncAlreadyRunning, account_lock
from mail_archive.demo.fake_server import FakeImapServer
from tests.messages import note

ACCOUNT = "work"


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
    open_session: Callable[[], ImapSession], data_dir: Path, **timings: float
) -> Iterator[tuple[AccountWatcher, Events]]:
    """Run a watcher on a thread, and stop it afterwards.

    Args:
        open_session: How it connects.
        data_dir: Its app data dir.
        **timings: Its timings, short ones by default.

    Yields:
        The watcher and what it reports.
    """
    events = Events()
    timings = {"retry_seconds": 0.2, "first_backoff": 0.05, "max_backoff": 0.4, **timings}
    watcher = AccountWatcher(ACCOUNT, open_session, data_dir, events, **timings)
    thread = threading.Thread(target=watcher.run)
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
    watcher waits meanwhile, then syncs again and goes back to IDLE."""
    with watching(server.connect, tmp_path) as (watcher, events):
        events.wait_for(Watching)
        synced = len(events.wait_for(FolderSynced))
        with watcher.lend() as session:
            assert session.status("INBOX").messages == 1
            with pytest.raises(SyncAlreadyRunning):
                with account_lock(tmp_path / LOCK_DIR, ACCOUNT):
                    pass
            idles = server.calls.count("idle")
            time.sleep(0.2)
            assert server.calls.count("idle") == idles  # The watcher waits for it.
        events.wait_for(FolderSynced, synced + 1)
        until(lambda: server.calls.count("idle") > idles, "the next IDLE")
    assert {call.session for call in server.calls} == {1}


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


@pytest.mark.parametrize(
    "error",
    [ImapLoginError("the server refused the login"), RuntimeError("no password in the keychain")],
    ids=["refused", "no-password"],
)
def test_a_login_that_cant_succeed_ends_the_watching(tmp_path: Path, error: Exception) -> None:
    """A refused login, or a password that can't be had, ends the watching, saying why, rather
    than trying again: a server may lock an account that keeps failing to log in."""
    tries = 0

    def open_session() -> ImapSession:
        nonlocal tries
        tries += 1
        raise error

    with watching(open_session, tmp_path) as (_, events):
        (ended,) = events.wait_for(Ended)
        assert ended.reason == str(error)
        time.sleep(0.2)
    assert tries == 1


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
