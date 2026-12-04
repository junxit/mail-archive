"""The TUI's indexing at the start (#94): once the first folder is open, the vault files not
indexed yet are indexed for search on a job's thread (D6), as ``mail-archive search`` indexes
before it searches, so that a vault copy the header cache has no row for shows its sender and
subject, which then come from its indexed body (docs/PLAN.md §6.1). An indexing that fails
doesn't count as run: the next search, view or other job's end tries it again (#131).

Each test works on a copy of the shared demo, which archives without indexing, so each vault
copy waits to be indexed. No cache row names a copy once ``cache.db`` is deleted, its account
retired or not (#92), nor after ``rebuild-index``, whose folders have no names until a sync
confirms them. The reader is kept off the servers, so that any session opened would be the
start's: none is. Archived mail still opens from its vault file.
"""

import asyncio
import dataclasses
import hashlib
import logging
import signal
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from datetime import UTC
from functools import partial
from pathlib import Path

import pytest
from textual.pilot import Pilot

from mail_archive.backends import Backends
from mail_archive.config import Account, remove_account
from mail_archive.core import listing
from mail_archive.core import search as search_module
from mail_archive.core.db import CACHE, CACHE_FILE, VAULT, cache_transaction, connect
from mail_archive.core.imap import ImapConnectionError
from mail_archive.core.listing import VAULT as VAULT_ROW
from mail_archive.core.listing import Row, Scope
from mail_archive.core.opening import locate
from mail_archive.core.search import IndexResult
from mail_archive.core.state import attach_vault
from mail_archive.core.sync import LOCK_DIR
from mail_archive.core.vault import DB_FILE, MAILDIR, Vault, VaultError, open_vault, rebuild_index
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import archiving
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.archiving import ArchiveRequest
from mail_archive.tui.text import NO_SENDER, NO_SUBJECT
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.status_bar import StatusBar
from mail_archive.tui.work import Job, JobNote, Reporter
from tests.tui.helpers import NOW, SIZE, app_on, config_of, screen_text, settle
from tests.tui.test_app import CONTROLS
from tests.tui.test_reader import body_word

#: How many files a batch of indexing reads in the tests that stop it: fewer than
#: index_vault()'s own, so that the demo's vault takes many batches.
INDEX_BATCH = 10


@pytest.fixture(autouse=True)
def reader_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the reader (#8) from fetching what the cursor lands on from a server."""

    def offline(app: MailArchiveApp, account_id: str) -> None:
        raise ImapConnectionError("the reader stays offline in these tests")

    monkeypatch.setattr(MailArchiveApp, "_open_session", offline)


class Gate:
    """Holds indexing's next read of a file until the test opens it."""

    def __init__(self) -> None:
        """Make a closed gate."""
        self.reached = threading.Event()
        self.opened = threading.Event()

    def __call__(self) -> None:
        """Wait at the gate, on the job's thread."""
        self.reached.set()
        assert self.opened.wait(60), "the test never opened the gate"


class Reads:
    """Stands in for indexing's reads of vault files: counts them, notes the threads they're
    read on, holds the next at a gate after :meth:`hold`, and while ``slow`` is set takes 20 ms
    over each, so that the rest of the indexing would take seconds, as on a big vault."""

    def __init__(self) -> None:
        """Count none yet."""
        self.count = 0
        self.threads: set[threading.Thread] = set()
        self.slow = threading.Event()
        self._real = search_module.read_file
        self._gate: Gate | None = None

    def hold(self) -> Gate:
        """Have the next read wait at a gate, on the job's thread.

        Returns:
            The gate, closed.
        """
        self._gate = Gate()
        return self._gate

    def __call__(self, path: Path) -> bytes:
        """Read a file, as the job's thread does."""
        self.count += 1
        self.threads.add(threading.current_thread())
        gate, self._gate = self._gate, None
        if gate is not None:
            gate()
        if self.slow.is_set():
            time.sleep(0.02)
        return self._real(path)


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> Reads:
    """Watch indexing's reads, with batches of :data:`INDEX_BATCH`.

    Returns:
        What indexing reads.
    """
    watched = Reads()
    monkeypatch.setattr(search_module, "read_file", watched)
    monkeypatch.setattr(
        archiving, "index_vault", partial(search_module.index_vault, batch_size=INDEX_BATCH)
    )
    return watched


class Recorder:
    """Stands in for the app, for a job's body run on its own: keeps what it's sent."""

    def __init__(self) -> None:
        """Start with nothing sent."""
        self.messages: list[object] = []

    def post_message(self, message: object) -> bool:
        """Keep a message."""
        self.messages.append(message)
        return True

    @property
    def notes(self) -> list[tuple[str, str]]:
        """What the job said, with each note's severity."""
        return [(m.text, m.severity) for m in self.messages if isinstance(m, JobNote)]

    @property
    def failures(self) -> list[str]:
        """Why the indexing failed, each time it told the app (#131)."""
        return [m.text for m in self.messages if isinstance(m, archiving.IndexFailed)]


def index_all(demo: DemoMailbox) -> None:
    """Index the demo's vault as the start does, as an earlier run's start would have."""
    recorder = Recorder()
    reporter = Reporter(recorder, Job("index", "Indexing for search"))  # type: ignore[arg-type]
    archiving.index(reporter, demo.backends, demo.vault_root)
    assert recorder.notes == [] and recorder.failures == [], recorder.messages


# --- The vault copies the header cache doesn't know ---------------------------------------------


def new_cache(demo: DemoMailbox) -> None:
    """Delete the demo's ``cache.db``, which is disposable (D8): a new one has no rows."""
    data_dir = demo.backends.data_dir
    (data_dir / CACHE_FILE).unlink()
    for leftover in data_dir.glob(f"{CACHE_FILE}-*"):
        leftover.unlink()


def rebuilt_vault_db(demo: DemoMailbox) -> None:
    """Lose the demo's ``vault.db`` and rebuild it from the files, as ``rebuild-index`` does:
    its folder rows have no names until a sync confirms them, so no cache row matches a copy."""
    open_vault(demo.vault_root, check_mounts=False).db_path.unlink()
    vault = open_vault(demo.vault_root, rebuilding=True, check_mounts=False)
    with closing(vault.open_db()) as vault_db:
        rebuild_index(vault, vault_db)


def retired_with_a_new_cache(demo: DemoMailbox) -> None:
    """Take ``work`` out of the config file, as ``account remove`` does, which retires it (#92),
    then delete ``cache.db``."""
    backends = demo.backends
    remove_account(
        "work",
        backends.config_path,
        lock_dir=backends.data_dir / LOCK_DIR,
        default_vault=backends.default_vault,
        required=True,
    )
    new_cache(demo)


def copies(demo: DemoMailbox) -> tuple[int, list[tuple[str, str, int]]]:
    """Read every folder's vault copies as the list does, in the Vault scope, a retired
    account's folders included.

    Returns:
        How many copies the folders list, and each that has no sender or no subject, by its
        account, its folder and its row's id.
    """
    vault = open_vault(demo.vault_root, check_mounts=False)
    listed = 0
    unnamed: list[tuple[str, str, int]] = []
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with attach_vault(cache, vault):
            folders = [
                folder
                for account in config_of(demo.backends).accounts
                for folder in listing.account_folders(cache, account.id)
            ]
            folders += [folder for _, held in listing.retired_folders(cache) for folder in held]
            for folder in folders:
                if folder.source is None:
                    continue
                for row in listing.page(cache, folder.source, Scope.VAULT, limit=10_000):
                    listed += 1
                    if not (row.from_name or row.from_address) or not row.subject:
                        unnamed.append((folder.account, folder.name, row.id))
    return listed, unnamed


def vault_files(demo: DemoMailbox) -> dict[str, str]:
    """Every file in the vault, ``vault.db`` and the marker included, with its bytes' sha256."""
    root = demo.vault_root
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def recorded(demo: DemoMailbox) -> tuple[Backends, list[str]]:
    """The demo's backends, with each session they open recorded by its account's id."""
    opened: list[str] = []
    real = demo.backends.open_session

    def open_session(account: Account, **options: object) -> object:
        opened.append(account.id)
        return real(account, **options)  # type: ignore[arg-type]

    return dataclasses.replace(demo.backends, open_session=open_session), opened


async def until(
    pilot: Pilot[None], condition: Callable[[], bool], what: str, seconds: float = 60.0
) -> None:
    """Wait, letting the app run, until a condition holds; unlike settle(), while a job runs.

    Raises:
        AssertionError: If it doesn't within ``seconds``.
    """
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.02)


async def open_in_sidebar(pilot: Pilot[None], app: MailArchiveApp, account: str, name: str) -> None:
    """Go down the sidebar with j, from its cursor, until a folder opens, as a person would."""
    for _ in range(80):
        folder = app.folder
        if folder is not None and (folder.account, folder.name) == (account, name):
            return
        await pilot.press("j")
        await settle(pilot)
    raise AssertionError(f"j never opened {name!r} of {account!r}")


def notes(app: MailArchiveApp) -> list[str]:
    """What the app's notifications have said."""
    return [notification.message for notification in app._notifications]


def unnamed_on_screen(app: MailArchiveApp) -> list[str]:
    """The lines of the screen that say a sender or a subject is missing."""
    return [line for line in screen_text(app) if NO_SENDER in line or NO_SUBJECT in line]


# --- What the start shows ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "lose",
    [new_cache, rebuilt_vault_db, retired_with_a_new_cache],
    ids=["new-cache-db", "rebuilt-vault-db", "retired-with-a-new-cache-db"],
)
async def test_the_start_shows_each_vault_copys_sender_and_subject_with_no_search_or_archive(
    demo_mailbox: DemoMailbox,
    lose: Callable[[DemoMailbox], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no cache row for any vault copy, every one shows "(no sender)" and "(no subject)"
    until it is indexed. The app, made as a run of mail-archive makes it, indexes them all as
    it starts, with no other job, no search or archive: then every folder lists each copy with
    its sender and subject, and the screen shows no "(no sender)" in work's INBOX. Nothing logs
    in to a server, and no file in the vault changes (D2, D9)."""
    lose(demo_mailbox)
    listed, unnamed = copies(demo_mailbox)
    assert listed > 50 and len(unnamed) == listed  # Every copy waits for its index.
    before = vault_files(demo_mailbox)
    backends, opened = recorded(demo_mailbox)
    kinds: list[str] = []
    real_start_job = MailArchiveApp.start_job

    def start_job(app: MailArchiveApp, job: Job, body: Callable[[Reporter], None]) -> None:
        kinds.append(job.kind)
        real_start_job(app, job, body)

    monkeypatch.setattr(MailArchiveApp, "start_job", start_job)
    # mark_read_on_open off, as app_on() leaves it: the servers here are the session demo's,
    # which every other test shares, and this test's keys move the cursor over unread mail
    # (#9, D21).
    config = dataclasses.replace(config_of(backends), mark_read_on_open=False)
    app = MailArchiveApp(backends, config, now=lambda: NOW, tz=UTC, live=False)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        assert app._indexed and not app.jobs  # The start's indexing ran to its end.
        await pilot.press("h")
        await open_in_sidebar(pilot, app, "work", "INBOX")
        await pilot.press("l", "z", "z")  # Server, then Vault: the folder's own copies.
        await settle(pilot)
        assert app.scope is Scope.VAULT
        messages = app.query_one(MessageList)
        assert messages.rows > 10
        for index in range(messages.rows):
            row = messages.row_at(index)
            assert row is not None and (row.from_name or row.from_address) and row.subject
        assert unnamed_on_screen(app) == []
    assert kinds == ["index"]
    assert copies(demo_mailbox) == (listed, [])
    assert opened == []
    assert vault_files(demo_mailbox) == before


async def test_the_start_threads_a_retired_accounts_copies_by_their_own_files(
    demo_mailbox: DemoMailbox,
) -> None:
    """With a retired account and a new ``cache.db``, which holds no row of its mail at all,
    the start's indexing threads its copies by their own files, waiting for no complete sweep,
    since none will ever come (#116): its INBOX then lists its conversations, of its copies
    alone, and nothing logs in to its server (D7)."""
    retired_with_a_new_cache(demo_mailbox)
    backends, opened = recorded(demo_mailbox)
    app = app_on(demo_mailbox, backends=backends, index=True)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert app._indexed and not app.jobs  # The start's indexing ran to its end.
        await pilot.press("h")
        await open_in_sidebar(pilot, app, "work", "INBOX")
        await settle(pilot)
        messages = app.query_one(MessageList)
        rows = [messages.row_at(index) for index in range(messages.rows)]
        assert rows and all(row is not None and row.kind == VAULT_ROW for row in rows)
        assert max(row.messages for row in rows if row is not None) > 1
        assert all(
            edge.kind == VAULT_ROW for row in rows if row is not None for edge in row.members
        )
    assert opened == []


async def test_the_first_folder_shows_and_keys_answer_before_the_index_is_done(
    demo_mailbox: DemoMailbox, reads: Reads
) -> None:
    """While the start's indexing is held on its first file, on a job's thread of its own,
    neither the UI's nor the data's, the first folder and its first message show, still
    unnamed, and j moves the cursor; once the indexing goes on, the rows show who sent them."""
    new_cache(demo_mailbox)
    gate = reads.hold()
    app = app_on(demo_mailbox, index=True)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await until(pilot, gate.reached.is_set, "the start's indexing")
        messages = app.query_one(MessageList)
        reader = app.query_one(ReaderPane)
        await until(
            pilot,
            lambda: messages.current is not None and reader.loaded is not None,
            "the first folder and its first message",
        )
        assert "index" in app.jobs
        assert "Indexing for search" in screen_text(app)[-1]
        assert unnamed_on_screen(app) != []
        cursor = messages.cursor
        await pilot.press("j")
        await until(pilot, lambda: messages.cursor == cursor + 1, "j")
        data_thread = await app.data.call(lambda cache: threading.current_thread())
        gate.opened.set()
        await until(pilot, lambda: "index" not in app.jobs, "the start's indexing")
        await settle(pilot)
        assert unnamed_on_screen(app) == []
    (thread,) = reads.threads
    assert thread is not threading.main_thread() and thread is not data_thread


async def test_a_start_with_nothing_to_index_reads_no_vault_file(
    demo_mailbox: DemoMailbox, reads: Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the vault is indexed, as after an earlier start, the next start's indexing runs,
    finds nothing to index, reads no vault file, and reads nothing on the screen again."""
    index_all(demo_mailbox)
    done = reads.count
    ran: list[IndexResult] = []
    batches = archiving.index_vault

    def index_vault(*args: object, **options: object) -> IndexResult:
        ran.append(batches(*args, **options))  # type: ignore[arg-type]
        return ran[-1]

    monkeypatch.setattr(archiving, "index_vault", index_vault)
    refreshes: list[None] = []
    real_refresh = MailArchiveApp.refresh_mail
    monkeypatch.setattr(
        MailArchiveApp,
        "refresh_mail",
        lambda app: (refreshes.append(None), real_refresh(app))[-1],
    )
    app = app_on(demo_mailbox, index=True)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        assert app._indexed
        assert app.query_one(MessageList).rows > 0
    assert [(result.indexed, result.failed) for result in ran] == [(0, [])]
    assert reads.count == done
    assert refreshes == []


async def test_a_vault_file_that_cant_be_read_stops_neither_the_tui_nor_the_rest(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A vault file that is gone, and one whose contents the reader can't make out, are each
    passed over and named in the log, and one notification says so; every other copy is
    indexed, and the TUI goes on."""
    new_cache(demo_mailbox)
    with closing(connect(demo_mailbox.vault_root / DB_FILE, VAULT)) as vault_db:
        picked = vault_db.execute(
            "SELECT v.id, v.account, vf.path, v.file_name FROM messages v "
            "JOIN folders vf ON vf.id = v.folder_id WHERE v.account = 'personal' "
            "ORDER BY v.id LIMIT 2"
        ).fetchall()
    places = [f"{account}/{path}/cur/{name}" for _, account, path, name in picked]
    gone, garbled = (demo_mailbox.vault_root / MAILDIR / place for place in places)
    gone.unlink()
    unreadable = garbled.read_bytes()
    real_reader = archiving.read_document

    def reader(raw: bytes) -> search_module.Document:
        if raw == unreadable:
            raise ValueError("a bug this message triggers")
        return real_reader(raw)

    monkeypatch.setattr(archiving, "read_document", reader)
    caplog.set_level(logging.WARNING, logger=search_module.__name__)
    app = app_on(demo_mailbox, index=True)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        said = "Couldn't read 2 files in the vault to index for search; the log says which."
        assert notes(app) == [said]
        messages = app.query_one(MessageList)
        cursor = messages.cursor
        await pilot.press("j")
        await settle(pilot)
        assert messages.cursor == cursor + 1
    logged = [record.getMessage() for record in caplog.records]
    assert all(any(place in line for line in logged) for place in places), logged
    _, unnamed = copies(demo_mailbox)
    assert sorted(row_id for _, _, row_id in unnamed) == sorted(row[0] for row in picked)


def test_threading_what_the_indexing_read_that_fails_is_only_logged(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Should threading the copies just indexed fail (#103), the indexing stands and says
    nothing, and the log says why by its kind alone, never quoting a message: the copies wait
    for the next sync, which threads them."""
    new_cache(demo_mailbox)

    def broken(cache: object, **options: object) -> object:
        raise KeyError("<secret-plans@example.com>")

    monkeypatch.setattr(archiving.conversations, "update_indexed", broken)
    with caplog.at_level(logging.WARNING, logger="mail_archive"):
        index_all(demo_mailbox)
    assert "couldn't thread the archived mail into conversations (KeyError)" in caplog.text
    assert "secret" not in caplog.text
    assert copies(demo_mailbox)[1] == []  # Indexed all the same.


async def test_a_sender_or_subject_with_control_characters_is_drawn_safely(
    demo_mailbox: DemoMailbox,
) -> None:
    """The generator's message with escape sequences, control characters and every
    bidirectional control in its sender and subject, archived and then known only by its vault
    file, shows its sender and subject once the start has indexed it, and none of those
    characters reaches the screen (D20)."""
    backends = demo_mailbox.backends
    with closing(connect(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        (row_id,) = cache.execute(
            "SELECT s.id FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE f.account = 'work' AND f.name = 'INBOX' AND s.subject LIKE ?",
            (f"%{chr(0x1B)}%",),
        ).fetchone()
    config = config_of(backends)
    (work,) = [account for account in config.accounts if account.id == "work"]
    recorder = Recorder()
    reporter = Reporter(recorder, Job("archive", "Archiving"))  # type: ignore[arg-type]
    request = ArchiveRequest(work, "INBOX · Work", "INBOX", ids=(row_id,))
    archiving.archive(reporter, backends, config, [request])
    assert recorder.notes[0][0].startswith("Archived 1 message"), recorder.notes
    new_cache(demo_mailbox)  # So its sender and subject come from its indexed body alone.
    app = app_on(demo_mailbox, index=True)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        assert app.folder is not None and (app.folder.account, app.folder.name) == ("work", "INBOX")
        messages = app.query_one(MessageList)
        (hostile,) = [
            index
            for index in range(messages.rows)
            if (row := messages.row_at(index)) is not None and CONTROLS.search(row.subject or "")
        ]
        row = messages.row_at(hostile)
        assert row is not None and CONTROLS.search(row.from_name or "")
        messages.move_to(hostile)
        await settle(pilot)
        lines = screen_text(app)
        assert not [line for line in lines if CONTROLS.search(line)]
        assert any("IT Support" in line for line in lines)
        assert any("Password reset" in line for line in lines)
        assert app.query_one(ReaderPane).loaded is not None


def test_the_main_screen_with_a_new_cache_db_once_the_start_has_indexed(
    demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]
) -> None:
    """A snapshot: with ``cache.db`` deleted, before a sync, work's INBOX lists its vault
    copies, each with its sender and subject from its indexed body, and the reader shows the
    first, opened from its vault file."""
    new_cache(demo_mailbox)
    assert snap_compare(app_on(demo_mailbox, index=True), terminal_size=SIZE, run_before=settle)


# --- Stopping it ---------------------------------------------------------------------------------


async def test_ctrl_x_stops_the_starts_indexing_and_the_next_search_does_the_rest(
    demo_mailbox: DemoMailbox, reads: Reads
) -> None:
    """ctrl+x while the start indexes stops it after the batch in hand, which is kept, so the
    job ends at once, though the rest would take seconds; the next search indexes the rest."""
    new_cache(demo_mailbox)
    gate = reads.hold()
    app = app_on(demo_mailbox, index=True)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await until(pilot, gate.reached.is_set, "the start's indexing")
        held = reads.count
        reads.slow.set()
        await pilot.press("ctrl+x")
        assert "stopping" in screen_text(app)[-1]
        gate.opened.set()
        await until(pilot, lambda: "index" not in app.jobs, "the stopped indexing", seconds=2)
        reads.slow.clear()
        assert reads.count - held < INDEX_BATCH  # The rest of its batch, no more.
        await settle(pilot)
        assert notes(app)[-1] == "Indexing for search stopped; the next search indexes the rest."
        assert app.query_one(StatusBar).progress is None
        assert copies(demo_mailbox)[1] != []
        await pilot.press("l", "slash", *"state:vault", "enter")
        await until(pilot, lambda: app._indexed, "the search's indexing")
        await settle(pilot)
    assert copies(demo_mailbox)[1] == []


@pytest.mark.parametrize("how", ["q", "hangup"])
async def test_quitting_or_a_hangup_while_the_start_indexes_ends_the_run_promptly(
    demo_mailbox: DemoMailbox, reads: Reads, how: str
) -> None:
    """q, or the terminal going away without a SIGHUP (#93), while the start indexes stops the
    indexing after the batch in hand, so the run ends at once, though the rest would take
    seconds: as app.run() returns, asyncio waits for every thread of its default executor."""
    new_cache(demo_mailbox)
    gate = reads.hold()
    app = app_on(demo_mailbox, index=True)
    async with app.run_test(size=SIZE) as pilot:
        await until(pilot, gate.reached.is_set, "the start's indexing")
        held = reads.count
        reads.slow.set()
        if how == "q":
            await pilot.press("q")
        else:
            app._on_hangup()  # As the watch calls it, once the terminal has gone.
    gate.opened.set()
    started = time.monotonic()
    await asyncio.wait_for(asyncio.get_running_loop().shutdown_default_executor(), timeout=60)
    took = time.monotonic() - started
    assert took < 2, f"the run took {took:.1f} s to end"
    assert reads.count - held < INDEX_BATCH  # The rest of its batch, no more.
    assert app.signalled == (signal.SIGHUP if how == "hangup" else None)


# --- An indexing that fails (#131) ---------------------------------------------------------------

#: How long the indexing's connection waits for ``cache.db``'s write lock, in milliseconds, in
#: the tests where another connection holds it: BUSY_TIMEOUT, cut short.
LOCK_WAIT_MS = 100

#: What the indexing says when ``cache.db``'s write lock is held past that wait.
LOCKED = (
    "Couldn't index the archived mail for search, so its bodies may not be found yet: "
    "database is locked"
)


class Locked:
    """Stands in for index_vault(), counting its calls. While :attr:`held` is set, each runs
    while a connection of its own holds ``cache.db``'s write lock, as another command's long
    write would, and waits :data:`LOCK_WAIT_MS` for it rather than BUSY_TIMEOUT: it fails as it
    writes its first batch, having written nothing. Otherwise it indexes as index_vault() does.
    """

    def __init__(self, demo: DemoMailbox) -> None:
        """Hold the lock from the first call.

        Args:
            demo: The demo whose ``cache.db`` is locked.
        """
        self.calls = 0
        self.held = threading.Event()
        self.held.set()
        self._path = demo.backends.data_dir / CACHE_FILE
        self._real = archiving.index_vault

    def __call__(self, cache: sqlite3.Connection, vault: Vault, **options: object) -> IndexResult:
        """Index, on the job's thread, unless the lock is held."""
        self.calls += 1
        if not self.held.is_set():
            return self._real(cache, vault, **options)  # type: ignore[arg-type]
        cache.execute(f"PRAGMA busy_timeout = {LOCK_WAIT_MS}")
        with closing(connect(self._path, CACHE)) as writer, cache_transaction(writer):
            return self._real(cache, vault, **options)  # type: ignore[arg-type]


def failing(error: Exception) -> Callable[..., IndexResult]:
    """A stand-in for index_vault() that fails at once, whatever is left to index.

    Args:
        error: What it raises.

    Returns:
        The stand-in.
    """

    def index_vault(cache: sqlite3.Connection, vault: Vault, **options: object) -> IndexResult:
        raise error

    return index_vault


@pytest.fixture
def locked(demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch) -> Locked:
    """Have the indexing fail, from the start's, while ``cache.db``'s write lock is held.

    Returns:
        What holds it: clearing :attr:`Locked.held` lets it go.
    """
    stand_in = Locked(demo_mailbox)
    monkeypatch.setattr(archiving, "index_vault", stand_in)
    return stand_in


def started(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Keep the kind of each job the app starts, in order.

    Returns:
        The kinds, as the jobs start.
    """
    kinds: list[str] = []
    real_start_job = MailArchiveApp.start_job

    def start_job(app: MailArchiveApp, job: Job, body: Callable[[Reporter], None]) -> None:
        kinds.append(job.kind)
        real_start_job(app, job, body)

    monkeypatch.setattr(MailArchiveApp, "start_job", start_job)
    return kinds


def unindexed_copy(app: MailArchiveApp, demo: DemoMailbox) -> tuple[Row, str]:
    """A message of the open folder's, alone in its row, whose vault copy's body isn't indexed
    yet, with a word that its body holds and its headers don't.

    Returns:
        Its row, and the word.
    """
    assert app.folder is not None and app.folder.source is not None
    source = app.folder.source
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root, check_mounts=False)):
            for row in listing.page(cache, source, app.scope, limit=10_000, conversations=True):
                where = locate(cache, row.kind, row.id) if row.messages == 1 else None
                if where is not None and where.vault_file is not None and not where.indexed:
                    raw = (demo.vault_root / MAILDIR / where.vault_file).read_bytes()
                    return row, body_word(raw)
    raise AssertionError("the open folder has no vault copy waiting to be indexed")


async def search_again(pilot: Pilot[None], app: MailArchiveApp) -> None:
    """Run the search shown again, as / then Enter does, and wait for its indexing to end."""
    await pilot.press("slash", "enter")
    await until(pilot, lambda: not app.jobs, "the search's indexing")
    await settle(pilot)


async def test_a_start_whose_indexing_failed_indexes_at_the_next_search_which_finds_the_copy(
    demo_mailbox: DemoMailbox, locked: Locked
) -> None:
    """While another connection holds cache.db's write lock, as another command's long write
    would, the start's indexing waits for it, fails, and says why: it doesn't count as run.
    Once the lock is let go, the next search starts it again, and then finds a vault copy by a
    word only its body holds, which the start had left unindexed."""
    app = app_on(demo_mailbox, index=True)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        assert locked.calls == 1 and not app._indexed and not app.jobs
        assert notes(app) == [LOCKED]
        row, word = unindexed_copy(app, demo_mailbox)
        locked.held.clear()
        await pilot.press("slash", *word, "enter")
        await until(pilot, lambda: app._indexed, "the search's indexing")
        await settle(pilot)
        messages = app.query_one(MessageList)
        hits = [messages.row_at(index) for index in range(messages.rows)]
        assert any(hit is not None and (hit.kind, hit.id) == (row.kind, row.id) for hit in hits)
        assert locked.calls == 2 and notes(app) == [LOCKED]


async def test_a_failed_indexing_waits_for_another_jobs_end_or_a_view_never_its_own(
    demo_mailbox: DemoMailbox, locked: Locked, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An indexing that fails doesn't start again on its own: not at its own end, nor later,
    nor at the end of a job ctrl+x stopped. The next try waits for something else: the end of
    a sync, as live updates start one every sync_minutes (#13), or a view (#12)."""
    kinds = started(monkeypatch)
    app = app_on(demo_mailbox, index=True)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await pilot.pause(0.5)
        assert kinds == ["index"] and not app.jobs
        assert app.start_sync(app.config.accounts, automatic=True)  # As every sync_minutes.
        await until(pilot, lambda: not app.jobs, "the sync, then the indexing")
        await settle(pilot)
        assert kinds == ["index", "sync", "index"]
        assert app.start_sync(app.config.accounts)
        app.action_cancel()  # As ctrl+x does, before the sync can end on its own.
        await until(pilot, lambda: not app.jobs, "the stopped sync")
        await settle(pilot)
        assert kinds == ["index", "sync", "index", "sync"]
        (starred,) = [view for view in app._views if view.name == "Starred"]
        assert app.open_view(starred)
        await until(pilot, lambda: not app.jobs, "the view's indexing")
        await settle(pilot)
        await pilot.pause(0.5)
        assert kinds == ["index", "sync", "index", "sync", "index"] and not app.jobs
        assert not app._indexed
    assert locked.calls == 3


async def test_a_failure_that_lasts_through_three_tries_is_said_once(
    demo_mailbox: DemoMailbox, locked: Locked, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The start's indexing, then a search's, then the one at a sync's end each fail the same
    way, and the failure is said once, at the first. A try that fails another way says so. Once
    a try has run to its end, a failure is news again, even the last one said: as after ctrl+x
    stopped an archive's indexing, which the next search does the rest of."""
    app = app_on(demo_mailbox, index=True)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await pilot.press("slash", *"state:vault", "enter")
        await until(pilot, lambda: locked.calls == 2 and not app.jobs, "the search's indexing")
        assert app.start_sync(app.config.accounts, automatic=True)
        await until(pilot, lambda: locked.calls == 3 and not app.jobs, "the sync's end")
        await settle(pilot)
        assert notes(app) == [LOCKED] and locked.calls == 3
        malformed = failing(sqlite3.DatabaseError("database disk image is malformed"))
        monkeypatch.setattr(archiving, "index_vault", malformed)
        await search_again(pilot, app)
        other = (
            "Couldn't index the archived mail for search, so its bodies may not be found yet: "
            "database disk image is malformed"
        )
        assert notes(app) == [LOCKED, other]
        monkeypatch.setattr(archiving, "index_vault", locked)
        locked.held.clear()
        await search_again(pilot, app)
        assert app._indexed and notes(app) == [LOCKED, other]
        app._indexed = False  # As after ctrl+x stopped an archive's indexing.
        monkeypatch.setattr(archiving, "index_vault", malformed)
        await search_again(pilot, app)
        assert notes(app) == [LOCKED, other, other]


@pytest.mark.parametrize(
    ("broken", "said"),
    [
        ("index_vault", "Couldn't index the archived mail for search, so its bodies may not be"),
        ("open_vault", "Couldn't index the archived mail for search:"),
    ],
)
def test_a_failure_comes_to_the_app_apart_from_the_notes_on_one_line_drawn_safely(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch, broken: str, said: str
) -> None:
    """Whether its batches fail or the vault can't be opened, the indexing tells the app why
    apart from its notes, so that the app says a failure that lasts once; the reason, which can
    name a folder from a server, has its control characters taken out and its line break made
    a space (D20)."""
    odd = "odd" + chr(0x1B) + "[31m\nstate"

    def fail(*args: object, **options: object) -> object:
        raise VaultError(odd)

    monkeypatch.setattr(archiving, broken, fail)
    recorder = Recorder()
    reporter = Reporter(recorder, Job("index", "Indexing for search"))  # type: ignore[arg-type]
    archiving.index(reporter, demo_mailbox.backends, demo_mailbox.vault_root)
    assert recorder.notes == []
    (failure,) = recorder.failures
    assert failure.startswith(said) and failure.endswith(" odd[31m state"), failure
