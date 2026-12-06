"""The TUI's actions (#29): archive with ``e``, search with ``/``, sync with ``ctrl+r``, the
refresh when another process writes, and errors as notifications; all driven with Pilot
against demo mailboxes, the work on thread workers (D6)."""

import asyncio
import asyncio.events
import dataclasses
import errno
import gc
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from functools import partial
from pathlib import Path

import pytest
from textual import events
from textual.pilot import Pilot

from mail_archive.config import Account
from mail_archive.core import search as search_module
from mail_archive.core import vault as vault_module
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.imap import ImapConnectionError
from mail_archive.core.jobs import JobState
from mail_archive.core.listing import SERVER, VAULT, Folder, Row, Scope
from mail_archive.core.search import BodyText
from mail_archive.core.state import Place
from mail_archive.core.sync import LOCK_DIR, account_lock
from mail_archive.core.vault import VaultGone, open_vault, vault_lock
from mail_archive.credentials import CredentialError
from mail_archive.demo import MIN_SIZE
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import app as tui_app
from mail_archive.tui import archiving, syncing
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.archiving import ArchiveRequest
from mail_archive.tui.screens import Confirmation
from mail_archive.tui.screens.bin import BinScreen
from mail_archive.tui.widgets.list_header import ListHeader
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.search_box import SearchBox
from mail_archive.tui.widgets.sidebar import Sidebar
from mail_archive.tui.widgets.status_bar import StatusBar
from mail_archive.tui.work import Job, JobEnded, JobNote, Reporter, run_body
from tests.conftest import DEMO_SEED, DEMO_SIZE, copy_demo
from tests.tui.helpers import SIZE, app_on, config_of, said, screen_text, settle
from tests.tui.test_app import CONTROLS

#: The big demo's size: its All Mail holds more than 1,000 messages that aren't archived.
BIG = 3_000

#: How many files a batch of indexing reads, in the tests that stop it: fewer than index_vault()'s
#: own, so that the shared demo's mail takes many batches.
INDEX_BATCH = 10

#: The repository's root, where ``python -m tests...`` finds the tests' modules.
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def big_demo(tmp_path_factory: pytest.TempPathFactory) -> Iterator[DemoMailbox]:
    """A demo of :data:`BIG` messages, built once for the module, which tests copy.

    Yields:
        The demo, built.
    """
    root = tmp_path_factory.mktemp("big-demo")
    with pytest.MonkeyPatch.context() as patch:
        for name in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
            patch.setenv(name, str(root / "elsewhere" / name))
        built = DemoMailbox(root / "demo", size=BIG, seed=DEMO_SEED)
        built.build()
    yield built


@pytest.fixture(autouse=True)
def no_flush_to_the_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip flushing each vault file to the disk itself, which these tests don't need, so that
    an archive of a thousand messages takes a second or two, and its thread competes with the
    UI's for the CPU all the time, as it would with a fast disk."""
    monkeypatch.setattr(vault_module, "full_fsync", lambda descriptor: None)


@pytest.fixture(autouse=True)
def reader_aside(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the reader (#8) from fetching and indexing what the cursor lands on: the calls these
    tests count on a server, and hold at a gate, are the jobs' alone, and so are the bodies
    they find indexed."""

    def offline(app: MailArchiveApp, account_id: str) -> None:
        raise ImapConnectionError("the reader stays offline in these tests")

    monkeypatch.setattr(MailArchiveApp, "_open_session", offline)
    monkeypatch.setattr(tui_app, "index_opened", lambda cache, where, raw: False)


def with_servers(demo: DemoMailbox, root: Path) -> Iterator[DemoMailbox]:
    """Copy a demo, sharing its in-memory servers, which archive and sync only read.

    Yields:
        The copy. Any call scripted on a server and left over is dropped afterwards.
    """
    copy = copy_demo(demo, root)
    copy.servers.update(demo.servers)
    try:
        yield copy
    finally:
        for server in demo.servers.values():
            server._rules.clear()


@pytest.fixture
def big(big_demo: DemoMailbox, tmp_path: Path) -> Iterator[DemoMailbox]:
    """A copy of the big demo, with its servers."""
    yield from with_servers(big_demo, tmp_path / "big")


@pytest.fixture
def small(demo_mailbox: DemoMailbox, tmp_path: Path) -> Iterator[DemoMailbox]:
    """A copy of the shared demo, with its servers."""
    yield from with_servers(demo_mailbox, tmp_path / "small")


class Gate:
    """Holds a server's call until the test opens it: a scripted action (``before``)."""

    def __init__(self) -> None:
        """Make a closed gate."""
        self.reached = threading.Event()
        self.opened = threading.Event()

    def __call__(self) -> None:
        """Wait at the gate, on the job's thread."""
        self.reached.set()
        assert self.opened.wait(60), "the test never opened the gate"


class Reads:
    """Stands in for indexing's reads of vault files: counts them, holds the next at a gate
    after :meth:`hold`, and while ``slow`` is set takes 20 ms over each, so that the rest of the
    indexing would take seconds, as on a big vault."""

    def __init__(self) -> None:
        """Count none yet."""
        self.count = 0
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
    batches = partial(search_module.index_vault, batch_size=INDEX_BATCH)
    monkeypatch.setattr(archiving, "index_vault", batches)
    return watched


async def until(
    pilot: Pilot[None], condition: Callable[[], bool], what: str, seconds: float = 60.0
) -> None:
    """Wait, letting the app run, until a condition holds. Unlike Pilot's waits, it doesn't
    wait for the process to be idle, which it isn't while a job's thread works.

    Raises:
        AssertionError: If it doesn't within ``seconds``.
    """
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.02)


def notes(app: MailArchiveApp) -> list[str]:
    """What the app's notifications have said, those whose time is over too (#245)."""
    return said(app)


async def key(app: MailArchiveApp, name: str, done: Callable[[], bool], within: float) -> float:
    """Press a key as Pilot does, but wait only for its effect, not for the process to be idle,
    which it isn't while a job's thread works.

    Returns:
        How long the effect took to show, in seconds.

    Raises:
        AssertionError: If it took longer than ``within`` seconds.
    """
    character = {"slash": "/"}.get(name, name if len(name) == 1 else None)
    event = events.Key(name, character)
    event.set_sender(app)
    started = time.perf_counter()
    app.post_message(event)
    while not done():
        took = time.perf_counter() - started
        assert took < within, f"{name} took longer than {within} s"
        await asyncio.sleep(0.002)
    return time.perf_counter() - started


async def to_folder(pilot: Pilot[None], app: MailArchiveApp, account: str, name: str) -> None:
    """Move the sidebar's cursor to a folder, which opens it; the sidebar keeps the focus. The
    account's own row opens its last folder too (#12), so the cursor must be on the folder."""
    await pilot.press("h")
    sidebar = app.query_one(Sidebar)
    for step in ("j", "k"):
        for _ in range(60):
            folder, node = app.folder, sidebar.cursor_node
            under = node.data if node is not None else None
            if all(
                isinstance(each, Folder) and (each.account, each.name) == (account, name)
                for each in (folder, under)
            ):
                assert isinstance(app.focused, Sidebar)
                return
            await pilot.press(step)
            await settle(pilot)
    raise AssertionError(f"no folder {name} of {account} in the sidebar")


def vault_rows(demo: DemoMailbox, account: str) -> list[tuple[int, int, int, str]]:
    """Each of an account's vault rows: its folder, UIDVALIDITY, UID and sha256."""
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        return vault_db.execute(
            "SELECT folder_id, uidvalidity, uid, sha256 FROM messages WHERE account = ?",
            (account,),
        ).fetchall()


def archive_jobs(demo: DemoMailbox) -> list[tuple[int, str, int, int]]:
    """Each archive job of the TUI's: its id, state, and how many items are done and pending."""
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        return vault_db.execute(
            "SELECT j.id, j.state, "
            "(SELECT count(*) FROM job_items i WHERE i.job_id = j.id AND i.state = 'done'), "
            "(SELECT count(*) FROM job_items i WHERE i.job_id = j.id AND i.state = 'pending') "
            "FROM jobs j WHERE j.kind = 'archive' AND j.params LIKE '%All Mail%' ORDER BY j.id"
        ).fetchall()


def bodies(demo: DemoMailbox) -> int:
    """How many bodies the search index holds."""
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        return cache.execute("SELECT count(*) FROM bodies").fetchone()[0]


# --- Archive -------------------------------------------------------------------------------------


async def test_while_a_big_archive_runs_its_progress_shows_and_keys_answer_at_once(
    big: DemoMailbox,
) -> None:
    """While an archive of more than a thousand messages runs, the status bar shows how far it
    has got, with the cancel key, and j, k and / answer at once, with the job's thread busy."""
    gate = Gate()
    big.servers["personal"].before("fetch_messages", gate, nth=2)
    app = app_on(big)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, "personal", "[Gmail]/All Mail")
        await pilot.press("e")
        await until(pilot, gate.reached.is_set, "the archive's second batch")
        await until(pilot, lambda: "(200/" in screen_text(app)[-1], "the first batch's progress")
        found = re.search(
            r"⟳ Archiving All Mail (\d+)% \(200/([\d,]+)\)  ctrl\+x cancel", screen_text(app)[-1]
        )
        assert found is not None, screen_text(app)[-1]
        total = int(found.group(2).replace(",", ""))
        assert total > 1_000 and int(found.group(1)) == 200 * 100 // total
        await pilot.press("l")
        messages = app.query_one(MessageList)
        gate.opened.set()  # The job's thread works on from here, as the keys are pressed.
        took = []
        for name, cursor in (("j", 1), ("j", 2), ("k", 1), ("j", 2), ("k", 1)):
            took.append(await key(app, name, lambda c=cursor: messages.cursor == c, within=0.5))
            await asyncio.sleep(0.05)
        box = app.query_one(SearchBox)
        took.append(await key(app, "slash", lambda: app.focused is box, within=0.5))
        assert "archive" in app.jobs, "the archive ended before the keys could be tried"
        await key(app, "escape", lambda: not box.display, within=0.5)
        await until(pilot, lambda: "archive" not in app.jobs, "the archive")
        await settle(pilot)
        said = notes(app)
        assert any(
            f"Archived {total:,} messages from [Gmail]/All Mail · Personal" in s for s in said
        ), said
    assert max(took) < 0.5


async def test_cancel_stops_the_job_cleanly_and_a_rerun_finishes_it_without_duplicates(
    small: DemoMailbox,
) -> None:
    """ctrl+x stops an archive after its batch; the job is cancelled, what it archived stays,
    and nothing is indexed. e on the same folder archives the rest once, with no message twice
    in the vault, and indexes it all."""
    gate = Gate()
    small.servers["personal"].before("fetch_messages", gate, nth=2)
    before = vault_rows(small, "personal")
    assert bodies(small) == 0  # The demo archives without indexing.
    app = app_on(small)
    app.archive_batch_size = 10
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, "personal", "[Gmail]/All Mail")
        await pilot.press("e")
        await until(pilot, gate.reached.is_set, "the archive's second batch")
        await pilot.press("ctrl+x")
        assert "stopping" in screen_text(app)[-1]
        gate.opened.set()
        await until(pilot, lambda: "archive" not in app.jobs, "the cancelled archive")
        await settle(pilot)
        assert any(
            note.startswith("Archive cancelled: archived 20 messages") for note in notes(app)
        )
        (first,) = archive_jobs(small)
        assert first[1:] == (JobState.CANCELLED, 20, first[3]) and first[3] > 20
        assert bodies(small) == 0
        await pilot.press("e")
        await until(pilot, lambda: "archive" not in app.jobs, "the rerun")
        await settle(pilot)
        rest = first[3]
        assert any(f"Archived {rest:,} messages" in note for note in notes(app)), notes(app)
    jobs = archive_jobs(small)
    assert [job[1:] for job in jobs] == [(JobState.CANCELLED, 20, rest), (JobState.DONE, rest, 0)]
    after = vault_rows(small, "personal")
    assert len(after) == len(before) + 20 + rest
    assert len({row[:3] for row in after}) == len(after)  # No message twice.
    assert len({row[3] for row in after}) == len(after)  # No bytes twice.
    assert bodies(small) > 0


async def test_ctrl_x_while_an_archive_indexes_ends_the_job_promptly(
    small: DemoMailbox, reads: Reads
) -> None:
    """ctrl+x once an archive has saved its mail and indexes it for search stops the indexing
    after the batch in hand, which is kept, so the job ends at once, though the rest would take
    seconds. The next search indexes the rest, even after an earlier search had indexed."""
    app = app_on(small)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        app._indexed = True  # As after an earlier search: the next wouldn't index again.
        await to_folder(pilot, app, "personal", "[Gmail]/All Mail")
        gate = reads.hold()
        await pilot.press("e")
        await until(pilot, gate.reached.is_set, "the indexing after the archive")
        await until(pilot, lambda: any(n.startswith("Archived ") for n in notes(app)), "its note")
        held = reads.count
        reads.slow.set()
        await pilot.press("ctrl+x")
        assert "stopping" in screen_text(app)[-1]
        gate.opened.set()
        await until(pilot, lambda: "archive" not in app.jobs, "the stopped job", seconds=2)
        reads.slow.clear()
        assert reads.count - held < INDEX_BATCH  # The rest of its batch, no more.
        await settle(pilot)
        assert notes(app)[-1] == "Indexing for search stopped; the next search indexes the rest."
        assert app.query_one(StatusBar).progress is None
        await pilot.press("l", "slash", *"state:vault", "enter")
        await until(pilot, lambda: app._indexed, "the search's indexing")
        await settle(pilot)
    searched = reads.count
    reporter = Reporter(Recorder(), Job("index", "Indexing"))  # type: ignore[arg-type]
    archiving.index(reporter, small.backends, small.vault_root)
    assert reads.count == searched  # The search left nothing to index.


async def test_quitting_while_an_archive_indexes_ends_the_app_promptly(
    small: DemoMailbox, reads: Reads
) -> None:
    """q while an archive indexes for search stops the indexing after the batch in hand, so the
    run ends at once, though the rest would take seconds: as app.run() returns, asyncio waits
    for every thread of its default executor, the job's included."""
    app = app_on(small)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, "personal", "[Gmail]/All Mail")
        gate = reads.hold()
        await pilot.press("e")
        await until(pilot, gate.reached.is_set, "the indexing after the archive")
        held = reads.count
        reads.slow.set()
        await pilot.press("q")
    gate.opened.set()
    started = time.monotonic()
    await asyncio.wait_for(asyncio.get_running_loop().shutdown_default_executor(), timeout=60)
    took = time.monotonic() - started
    assert took < 2, f"the run took {took:.1f} s to end"
    assert reads.count - held < INDEX_BATCH  # The rest of its batch, no more.


async def to_single(
    pilot: Pilot[None], app: MailArchiveApp, wanted: Callable[[Row], bool] = lambda row: True
) -> Row:
    """Move the list's cursor to its first row of one message that a test wants, rather than
    a conversation's of many (#10), and wait for it."""
    messages = app.query_one(MessageList)
    for index in range(messages.rows):
        messages.move_to(index)
        await settle(pilot)
        row = messages.current
        if row is not None and row.messages == 1 and wanted(row):
            return row
    raise AssertionError("the list has no such row of one message")


async def test_e_archives_the_cursors_message_or_the_selection(small: DemoMailbox) -> None:
    """In the list, e archives the selection, else the cursor's message; the rows then show
    in your vault, since the app reads them again when the job ends."""
    app = app_on(small)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)
        server_only = []
        for index in range(messages.rows):
            messages.move_to(index)
            await settle(pilot)
            row = messages.current
            assert row is not None
            single = row.messages == 1  # A conversation's row stands for all of it (#10).
            if single and row.kind == SERVER and row.state.place is Place.SERVER_ONLY:
                server_only.append(index)
            if len(server_only) == 3:
                break
        first, second, third = server_only
        for index in (first, second):
            messages.move_to(index)
            await pilot.press("x")
        await settle(pilot)
        await pilot.press("e")
        await until(pilot, lambda: "archive" not in app.jobs, "the archive of the selection")
        await settle(pilot)
        assert messages.selected == set()
        assert any(note.startswith("Archived 2 messages from Personal") for note in notes(app))
        messages.move_to(third)
        await settle(pilot)
        await pilot.press("e")
        await until(pilot, lambda: "archive" not in app.jobs, "the archive of the message")
        await settle(pilot)
        assert any(note.startswith("Archived 1 message from Personal") for note in notes(app))
        for index in (first, second, third):
            row = messages.row_at(index)
            assert row is not None and row.state.place is Place.IN_VAULT, index
        messages.move_to(third)
        await settle(pilot)
        await pilot.press("e")
        await settle(pilot)
        assert (
            notes(app)[-1]
            == "Nothing to archive from Personal: your vault holds its 1 message already."
        )


async def test_the_first_archive_makes_the_vault_and_the_list_shows_it(
    small: DemoMailbox,
) -> None:
    """Before the first archive there's no vault, only the empty stand-in; the archive makes
    the vault, which the TUI then reads in its place, so the message shows in your vault."""
    shutil.rmtree(small.vault_root)
    app = app_on(small)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)
        row = await to_single(pilot, app)
        assert row.state.place is Place.SERVER_ONLY
        await pilot.press("e")
        await until(pilot, lambda: "archive" not in app.jobs, "the first archive")
        await settle(pilot)
        assert notes(app)[-1].startswith("Archived 1 message from Personal")
        current = messages.current
        assert current is not None and current.id == row.id
        assert current.state.place is Place.IN_VAULT
        assert (small.vault_root / vault_module.MARKER).is_file()


async def test_e_in_the_sidebar_archives_a_gmail_view_by_its_rows(small: DemoMailbox) -> None:
    """On Gmail, INBOX is a view of All Mail (D2): e in the sidebar archives its mail, by its
    rows, and then the view has nothing left on the server only."""
    app = app_on(small)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, "personal", "INBOX")
        header = app.query_one(ListHeader).header
        assert header is not None and header.counts.in_vault < header.counts.messages
        await pilot.press("e")
        await until(pilot, lambda: "archive" not in app.jobs, "the archive of INBOX")
        await settle(pilot)
        assert any(
            note.startswith("Archived ") and "from INBOX · Personal" in note for note in notes(app)
        )
        header = app.query_one(ListHeader).header
        assert header is not None and header.counts.in_vault == header.counts.messages


async def test_an_archive_indexes_html_parts_too(small: DemoMailbox) -> None:
    """What e archives is indexed with its HTML parts' text, as the archive command indexes it
    (#8), so a search finds words that only an HTML part has."""
    app = app_on(small)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, "personal", "INBOX")
        await pilot.press("e")
        await until(pilot, lambda: "archive" not in app.jobs, "the archive of INBOX")
        await settle(pilot)
    with closing(connect(small.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        sources = {source for (source,) in cache.execute("SELECT source FROM bodies")}
    assert sources == {BodyText.HTML}


async def test_archive_errors_are_notifications_that_say_why(
    small: DemoMailbox, tmp_path: Path
) -> None:
    """A vault another command holds, and a connection that drops mid-archive, are each said
    in a notification, on one line and without control characters (D20); never a traceback."""
    app = app_on(small)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_single(pilot, app, lambda row: row.state.place is Place.SERVER_ONLY)
        with vault_lock(small.backends.data_dir / LOCK_DIR, open_vault(small.vault_root)):
            await pilot.press("e")
            await until(pilot, lambda: "archive" not in app.jobs, "the refused archive")
        await settle(pilot)
        assert notes(app)[-1].startswith("Can't archive yet: another mail-archive command")
        hostile = "dropped" + chr(0x1B) + "[2J" + chr(0x202E) + "\r\nforged"
        small.servers["personal"].fail("fetch_messages", error=ImapConnectionError(hostile))
        await pilot.press("e")
        await until(pilot, lambda: "archive" not in app.jobs, "the dropped archive")
        await settle(pilot)
        said = notes(app)[-1]
        assert said.startswith("Archive stopped after 0 of 1: dropped[2J forged."), said
        assert not CONTROLS.search(said) and "\n" not in said
        assert app.return_code is None  # Still running.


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


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (
            VaultGone("the vault's directory is gone"),
            "Can't archive: the vault's directory is gone",
        ),
        (
            OSError(errno.ENOSPC, "No space left on device"),
            "Archive stopped: the vault can't be written: No space left on device",
        ),
        (
            sqlite3.OperationalError("disk I/O error"),
            "Archive stopped: a database can't be used: disk I/O error",
        ),
    ],
)
def test_what_starting_an_archive_raises_is_said(
    demo_mailbox: DemoMailbox,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    said: str,
) -> None:
    """start_archive() and run_archive() raise VaultGone, OSError or sqlite3.Error: each is a
    notification with the reason."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")

    def fail(*args: object, **options: object) -> None:
        raise error

    monkeypatch.setattr(archiving, "start_archive", fail)
    config = config_of(demo.backends)
    account = config.accounts[0]
    recorder = Recorder()
    reporter = Reporter(recorder, Job("archive", "Archiving"))  # type: ignore[arg-type]
    request = ArchiveRequest(account, "Personal", "Personal", ids=(1,))
    archiving.archive(reporter, demo.backends, config, [request])
    assert recorder.notes == [(said, "error")]


def test_the_demos_jobs_never_read_fstab(
    small: DemoMailbox, fstab: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With an /etc/fstab that can't be read, the demo's first archive makes its vault, and the
    search's indexing and a sync open it, none of them reading fstab: the demo's own vault skips
    the mount check in the TUI's jobs too, as in the CLI (#89). A vault of your own is still
    checked as the archive makes it, which shows that a read would be seen."""
    fstab.mkdir(parents=True)  # Reading it fails, as for a file that can't be read.
    read: list[Path] = []
    real_read = vault_module._fstab_mount_points

    def reading(path: Path) -> list[vault_module._MountPoint]:
        read.append(path)
        return real_read(path)

    monkeypatch.setattr(vault_module, "_fstab_mount_points", reading)
    shutil.rmtree(small.vault_root)  # So that the first archive makes it.
    config = config_of(small.backends)
    account = config.accounts[0]
    request = ArchiveRequest(account, "Personal", "Personal")
    own = dataclasses.replace(small.backends, check_mounts=True)
    recorder = Recorder()
    reporter = Reporter(recorder, Job("archive", "Archiving"))  # type: ignore[arg-type]
    archiving.archive(reporter, own, config, [request])
    ((said, severity),) = recorder.notes
    assert said.startswith("Can't archive: ") and severity == "error"
    assert read == [fstab]

    read.clear()
    recorder = Recorder()
    demo = small.backends
    for body in (
        partial(archiving.archive, backends=demo, config=config, requests=[request]),
        partial(archiving.index, backends=demo, vault_root=config.vault),
        partial(syncing.sync, backends=demo, vault_root=config.vault, accounts=config.accounts),
    ):
        run_body(recorder, Job("job", "Working"), body)  # type: ignore[arg-type]
    assert read == []
    assert recorder.notes[0][0].startswith("Archived "), recorder.notes
    assert all(severity == "information" for _, severity in recorder.notes), recorder.notes
    # The indexing says a failure to the app apart from its notes (#131).
    assert not any(isinstance(m, archiving.IndexFailed) for m in recorder.messages)


def test_a_job_that_raises_what_it_didnt_expect_says_why_and_ends() -> None:
    """Whatever a body raises becomes a note with the reason, and the job still ends."""
    recorder = Recorder()

    def body(reporter: Reporter) -> None:
        raise ValueError("odd" + chr(0x1B) + "[31m\nstate")

    run_body(recorder, Job("sync", "Syncing"), body)  # type: ignore[arg-type]
    assert recorder.notes == [("Syncing stopped: odd[31m state", "error")]
    assert isinstance(recorder.messages[-1], JobEnded)


def test_what_follows_a_jobs_body_runs_on_its_thread_before_it_ends() -> None:
    """What follows a job's body, as the renames a busy vault left owed (#420), runs on the
    job's own thread once the body has ended, however it ended, and before the app is told that
    the job has ended; what it raises is logged, and the job ends all the same."""
    recorder = Recorder()
    ran: list[tuple[str, list[str]]] = []

    def body(reporter: Reporter) -> None:
        raise ValueError("odd")

    def after(reporter: Reporter) -> None:
        told = [type(message).__name__ for message in recorder.messages]
        ran.append((threading.current_thread().name, told))
        raise OSError("the disk")

    job = Job("write", "Changing mail")
    thread = threading.Thread(
        target=partial(run_body, recorder, job, body, after=after),  # type: ignore[arg-type]
        name="a job's thread",
    )
    thread.start()
    thread.join(10)
    assert ran == [("a job's thread", ["JobNote"])]  # After the body's note, before the end.
    assert recorder.notes == [("Changing mail stopped: odd", "error")]
    assert isinstance(recorder.messages[-1], JobEnded)


def test_a_sync_without_a_password_says_why(demo_mailbox: DemoMailbox, tmp_path: Path) -> None:
    """An account whose password can't be had is said, and the next account syncs on."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    demo.servers.update(demo_mailbox.servers)
    opened = demo.backends.open_session

    def open_session(account: Account) -> object:
        if account.id == "personal":
            raise CredentialError("no password for personal in the keychain")
        return opened(account)

    backends = dataclasses.replace(demo.backends, open_session=open_session)
    config = config_of(backends)
    recorder = Recorder()
    reporter = Reporter(recorder, Job("sync", "Syncing"))  # type: ignore[arg-type]
    syncing.sync(reporter, backends, config.vault, config.accounts)
    notes_said = recorder.notes
    assert notes_said[0] == (
        "Couldn't sync Personal: no password for personal in the keychain",
        "error",
    )
    assert notes_said[1][0].startswith("Synced Work: ") and notes_said[1][1] == "information"


def test_a_sync_stopped_as_the_app_quits_owes_the_renames_it_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sync asked to stop, as the app quits, once it has read a flag change of an archived
    message, owes that rename rather than drop it, since no later sync reads the change again;
    the end of the next job makes it (#420)."""
    demo = DemoMailbox(tmp_path / "demo", size=MIN_SIZE, seed=DEMO_SEED)
    demo.build()
    config = config_of(demo.backends)
    (work,) = [account for account in config.accounts if account.id == "work"]
    with demo.servers["work"].connect() as session:
        session.examine("INBOX")
        held = set(session.search_all_uids())
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        archived = vault_db.execute(
            "SELECT m.id, m.uid, m.file_name FROM messages m JOIN folders f ON f.id = m.folder_id "
            "WHERE m.account = 'work' AND f.name = 'INBOX' AND m.uid IS NOT NULL ORDER BY m.uid"
        ).fetchall()
    row, uid, name = next(each for each in archived if each[1] in held)
    demo.servers["work"].set_flags("INBOX", uid, ["\\Seen", "\\Answered"])
    job = Job("sync", "Syncing")
    collect = syncing._collect

    def and_stop(changes: list[syncing.FlagChange], *change: object) -> None:
        collect(changes, *change)  # type: ignore[arg-type]
        job.stop()  # As the app does as it quits: the sync stops at its next step.

    monkeypatch.setattr(syncing, "_collect", and_stop)
    recorder = Recorder()
    syncing.sync(Reporter(recorder, job), demo.backends, config.vault, [work])  # type: ignore[arg-type]
    assert recorder.notes == [("Sync of Work stopped; what it found is kept.", "warning")]

    def named() -> str:
        with closing(open_vault(demo.vault_root).open_db()) as vault_db:
            ((found,),) = vault_db.execute(
                "SELECT file_name FROM messages WHERE id = ?", (row,)
            ).fetchall()
        return found

    def owed() -> int:
        with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
            ((count,),) = cache.execute("SELECT count(*) FROM owed_renames").fetchall()
        return count

    assert (named(), owed()) == (name, 1)
    later = Reporter(recorder, Job("write", "Changing mail on the server"))  # type: ignore[arg-type]
    syncing.rename_owed(later, demo.backends, config.vault)
    assert (named(), owed()) == (name.partition(":")[0] + ":2,RS.eml", 0)


# --- The UI thread -------------------------------------------------------------------------------

#: The audit events of opening a file, a socket or a database, or listing a directory.
_IO_EVENTS = frozenset({"open", "socket.connect", "sqlite3.connect", "os.listdir", "os.scandir"})

#: What the audit hook records while a test watches the UI thread; None while none does.
_watched: list[str] | None = None
_hooked = False


def _audit(event: str, args: tuple[object, ...]) -> None:
    """Record the UI thread's file, socket and database opens, while a test watches."""
    watched = _watched
    if (
        watched is not None
        and event in _IO_EVENTS
        and threading.current_thread() is threading.main_thread()
    ):
        watched.append(f"{event} {args!r:.200}")


async def test_no_handler_blocks_the_ui_thread_for_more_than_50_ms(
    big: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through an archive, a search, a sync, a cancel, a removal from the vault, of a message
    and of a selection (#129), the vault bin's screen, moving about, All Inboxes, saved views
    and the refreshes they bring, the UI thread opens no file, socket or database (D6), and no
    callback of its event loop, a handler or the drawing that follows, takes more than 50 ms of
    its time.

    Time is the UI thread's own CPU time, which waiting for the GIL doesn't count: the jobs'
    threads hold it in turn. Garbage collection is held off while the test watches, since a
    collection's pause isn't any handler's."""
    global _watched, _hooked
    if not _hooked:
        sys.addaudithook(_audit)  # It can't be removed, so it only records while _watched is set.
        _hooked = True
    slowest: list[tuple[float, str]] = []
    original = asyncio.events.Handle._run
    collecting: list[float] = []  # When the collection under way on the UI thread began.
    collected = [0.0]  # The UI thread's time in collections during the callback being timed.

    def collection(phase: str, info: dict[str, int]) -> None:
        if threading.current_thread() is threading.main_thread():
            if phase == "start":
                collecting.append(time.thread_time())
            elif collecting:
                collected[0] += time.thread_time() - collecting.pop()

    def timed(handle: asyncio.Handle) -> None:
        if threading.current_thread() is not threading.main_thread() or _watched is None:
            return original(handle)
        resumes = _resumes(handle)  # Before it runs: where its task waits until then.
        collected[0] = 0.0
        started = time.thread_time()
        try:
            return original(handle)
        finally:
            spent = time.thread_time() - started
            if spent > 0.01:
                what = f"{repr(handle)[:120]}{resumes}, {collected[0] * 1000:.1f} ms collecting"
                slowest.append((spent, what))

    monkeypatch.setattr(asyncio.events.Handle, "_run", timed)
    app = app_on(big)
    app.poll_seconds = 0.5
    gc_enabled = gc.isenabled()
    try:
        async with app.run_test(size=SIZE, notifications=True) as pilot:
            await settle(pilot)
            gc.collect()
            gc.disable()
            gc.callbacks.append(collection)
            _watched = []
            try:
                await to_folder(pilot, app, "personal", "[Gmail]/All Mail")
                await pilot.press("e", "l", "j", "j", "k", "x", "j", "x", "escape", "z", "z", "z")
                await pilot.press("slash", *"from:a", "enter")
                # The search, read and drawn; not e's archive, which works on through the keys
                # below, and under load can take longer than a settle waits (#245).
                await settle(pilot, jobs=False)
                await pilot.press("j", "j", "x", "escape", "escape", "ctrl+r")
                for _ in range(5):
                    await pilot.press("j", "k", "pagedown", "pageup")
                await pilot.press("ctrl+x")
                await until(pilot, lambda: not app.jobs, "the jobs")
                await settle(pilot)
                # R on a message in the vault (#33), the Vault scope's first row of one message:
                # yes to its question and, for the last copy, to the second; then the job, which
                # removes it.
                for _ in range(3):
                    if app.scope is Scope.VAULT:
                        break
                    await pilot.press("z")
                    await settle(pilot)
                messages = app.query_one(MessageList)
                messages.focus()
                for index in range(messages.rows):
                    messages.move_to(index)
                    await settle(pilot)
                    current = messages.current
                    if current is not None and current.messages == 1:
                        break
                said = len(notes(app))
                await pilot.press("R")
                for _ in range(2):
                    await until(
                        pilot,
                        lambda: isinstance(app.screen, Confirmation) or len(notes(app)) > said,
                        "R's question or note",
                    )
                    if isinstance(app.screen, Confirmation):
                        await settle(pilot)  # Drawn, so its Enter says yes.
                        await pilot.press("enter")
                await until(pilot, lambda: "remove" not in app.jobs, "the removal")
                await settle(pilot)
                assert any(note.startswith("Removed from your vault: ") for note in notes(app))
                # R on a selection (#129): three more rows of one message, picked with x, read
                # on the data thread and asked about once, then a second time for the last
                # copies; then the job, which removes them all.
                picked = 0
                for index in range(messages.rows):
                    messages.move_to(index)
                    await settle(pilot)
                    current = messages.current
                    if current is not None and current.messages == 1:
                        await pilot.press("x")
                        picked += 1
                        if picked == 3:
                            break
                said = len(notes(app))
                await pilot.press("R")
                for _ in range(2):
                    await until(
                        pilot,
                        lambda: isinstance(app.screen, Confirmation) or len(notes(app)) > said,
                        "R's question or note, for the selection",
                    )
                    if isinstance(app.screen, Confirmation):
                        await settle(pilot)
                        await pilot.press("enter")
                await until(pilot, lambda: "remove" not in app.jobs, "the selection's removal")
                await settle(pilot)
                assert any(note.startswith("Removed 3 messages from your ") for note in notes(app))
                # g b: the vault bin's screen, with the entry R just made (#128). Reading the
                # bin is a thread worker's, so the UI thread opens nothing for it.
                await pilot.press("g", "b")
                await until(pilot, lambda: isinstance(app.screen, BinScreen), "the bin screen")
                await settle(pilot)
                await pilot.press("escape")
                await settle(pilot)
                await pilot.press("question_mark", "escape", "tab", "tab", "tab", "h", "j", "k")
                await settle(pilot)
                # All Inboxes, then two saved views from the top of the sidebar (#12).
                await pilot.press("g", "a", "l", "j", "pagedown", "pageup", "h", "home", "j", "j")
                await settle(pilot)
            finally:
                watched, _watched = _watched, None
                gc.callbacks.remove(collection)
    finally:
        # Here, not in the watch's last callback, whose time would count collecting all the
        # watch made; that is done now, at once.
        if gc_enabled:
            gc.enable()
        gc.collect()
    assert watched == [], watched
    worst = sorted(slowest, reverse=True)[:3] or [(0.0, "nothing over 10 ms")]
    assert worst[0][0] < 0.05, "; ".join(
        f"{spent * 1000:.1f} ms in {what}" for spent, what in worst
    )


def _resumes(handle: asyncio.Handle) -> str:
    """Say what a callback that steps a task resumes: the task, and where its coroutines wait."""
    task = getattr(getattr(handle, "_callback", None), "__self__", None)
    if not isinstance(task, asyncio.Task):
        return ""
    frames: list[str] = []
    awaited = task.get_coro()
    while awaited is not None:
        frame = getattr(awaited, "cr_frame", None) or getattr(awaited, "gi_frame", None)
        if frame is not None:
            frames.append(f"{frame.f_code.co_qualname}:{frame.f_lineno}")
        awaited = getattr(awaited, "cr_await", None) or getattr(awaited, "gi_yieldfrom", None)
    return f" ({task.get_name()[:60]}: {' > '.join(frames[:4])})"


# --- Search --------------------------------------------------------------------------------------


async def test_a_search_fills_the_list_and_escape_brings_back_the_folder(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """/ opens the box; a query, with #6's syntax, fills the list with every account's hits,
    newest first, gathered into conversations (#289), and the header says how many messages and
    how many conversations; the reader names each hit's folder. Esc gives back the folder, with
    the cursor where it was."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)
        folder, rows = app.folder, messages.rows
        await pilot.press("j", "j")
        await settle(pilot)
        await pilot.press("slash")
        box = app.query_one(SearchBox)
        assert box.display and app.focused is box
        await pilot.press(*"is:unread j", "enter")  # j and q type letters in the box.
        await settle(pilot)
        assert app.focused is messages and messages.cursor == 0
        found = [messages.row_at(index) for index in range(messages.rows)]
        assert found and all(isinstance(row, Row) and row.unread for row in found)
        assert {row.kind for row in found if row} <= {SERVER, VAULT}
        dates = [row.internal_date for row in found if row and row.internal_date is not None]
        assert dates == sorted(dates, reverse=True)
        text = "\n".join(screen_text(app))
        assert "Search is:unread j" in text
        search = app._search
        assert search is not None and search.found is not None
        matches, held = search.found.matches, search.found.conversations
        assert held <= len(found) <= matches and sum(len(row.keys) for row in found) == matches
        assert f"{matches:,} messages found in {held:,} conversations" in text or (
            f"The newest {matches:,} of more that match, in {held:,} conversations" in text
        )
        await to_single(pilot, app)  # A row of one message, as a conversation's row is not.
        assert re.search(r"Folder: .+ · (Personal|Work)", "\n".join(screen_text(app)))
        messages.move_to(0)
        await settle(pilot)
        await pilot.press("j")
        await settle(pilot)
        assert app.query_one(ReaderPane).row == messages.current == found[1]
        await pilot.press("escape")
        await settle(pilot)
        assert not box.display and app.folder == folder
        assert messages.rows == rows and messages.cursor == 2
        assert "Search" not in "\n".join(screen_text(app))


async def test_a_query_that_cant_be_read_says_why(demo_mailbox: DemoMailbox) -> None:
    """A query #6's parser refuses is said in a notification; the folder stays."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        rows = app.query_one(MessageList).rows
        await pilot.press("slash", *"is:nonsense", "enter")
        await settle(pilot)
        assert any(note.startswith("Can't read the query: ") for note in notes(app))
        assert app.query_one(MessageList).rows == rows
        await pilot.press("escape")
        await settle(pilot)
        assert not app.query_one(SearchBox).display


async def test_search_finds_archived_mail_by_its_body_once_indexed(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """The first search indexes the archived mail no archive indexed, as the search command
    does, then shows what the bodies hold: an only copy's, which only the vault has."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        (indexed,) = cache.execute("SELECT count(*) FROM bodies").fetchone()
    assert indexed == 0  # The demo archives without indexing.
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await pilot.press("slash", *"state:only", "enter")
        await settle(pilot)
        messages = app.query_one(MessageList)
        assert messages.rows and all(
            (row := messages.row_at(index)) is not None and row.state.place is Place.ONLY_COPY
            for index in range(messages.rows)
        )
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        (indexed,) = cache.execute("SELECT count(*) FROM bodies").fetchone()
    assert indexed > 0


# --- Sync, and writes from other processes ----------------------------------------------------


async def test_ctrl_r_syncs_and_says_when_another_sync_has_an_account(small: DemoMailbox) -> None:
    """ctrl+r sweeps each account: one whose lock another sync holds is said and left to it,
    and the other's new mail shows in the list once the sweep ends."""
    app = app_on(small)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, "work", "INBOX")
        await pilot.press("l")
        before = app.query_one(MessageList).rows
        with account_lock(small.backends.data_dir / LOCK_DIR, "personal"):
            await pilot.press("ctrl+r")
            await until(pilot, lambda: "sync" not in app.jobs, "the sync")
        await settle(pilot)
        said = notes(app)
        assert any(note.startswith("A sync of Personal is running already") for note in said)
        assert any(re.match(r"Synced Work: \d+ new", note) for note in said), said
        assert app.query_one(MessageList).rows > before


async def test_sync_errors_are_notifications_that_say_why(small: DemoMailbox) -> None:
    """A connection that drops during a sync is said on one line, without control characters
    (D20), and the other account syncs all the same."""
    hostile = "gone" + chr(0x1B) + "]0;owned" + chr(0x07) + chr(0x2066) + "\nforged"
    small.servers["personal"].fail("list_folders", error=ImapConnectionError(hostile))
    app = app_on(small)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await pilot.press("ctrl+r")
        await until(pilot, lambda: "sync" not in app.jobs, "the sync")
        await settle(pilot)
        said = notes(app)
        stopped = [note for note in said if note.startswith("Sync of Personal stopped: gone")]
        assert stopped and not CONTROLS.search(stopped[0]) and "\n" not in stopped[0], said
        assert any(note.startswith("Synced Work: ") for note in said), said


async def test_a_sync_in_another_process_shows_in_the_open_tui(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """A sync in another process that finds new mail shows in the open TUI within a few
    seconds, with nothing pressed, and the cursor stays on its message."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    app = app_on(demo)
    subject = "Written by another process"
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, "work", "INBOX")
        await pilot.press("l", "j", "j")
        await settle(pilot)
        messages = app.query_one(MessageList)
        rows, chosen = messages.rows, messages.current
        assert chosen is not None
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "tests.tui.other_process",
            str(demo.backends.data_dir),
            str(DEMO_SIZE),
            str(DEMO_SEED),
            subject,
            cwd=ROOT,
            env={**os.environ, "HOME": str(tmp_path / "other-home")},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(process.communicate(), timeout=120)
        assert process.returncode == 0, err.decode()
        synced = time.monotonic()
        await until(pilot, lambda: messages.rows > rows, "the other process's mail", seconds=10)
        await settle(pilot)
        assert time.monotonic() - synced < 5
        first = messages.row_at(0)
        assert first is not None and first.subject == subject
        assert any(subject in line for line in screen_text(app))
        assert messages.current is not None and messages.current.id == chosen.id
        assert messages.cursor == 2 + messages.rows - rows


async def test_writes_by_another_connection_refresh_the_rows_in_view(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """A flag another connection changes, as a sync's flags fetch does, shows within a poll."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    app = app_on(demo)
    app.poll_seconds = 0.2
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)
        row = messages.current
        assert row is not None and row.kind == SERVER
        flags = '["\\\\Seen"]' if row.unread else "[]"

        def change() -> None:
            with closing(sqlite3.connect(demo.backends.data_dir / CACHE_FILE)) as other:
                other.execute("UPDATE server_messages SET flags = ? WHERE id = ?", (flags, row.id))
                other.commit()

        await asyncio.to_thread(change)
        await until(
            pilot,
            lambda: messages.current is not None and messages.current.unread != row.unread,
            "the change",
            seconds=5,
        )
        await settle(pilot)
        assert app.query_one(ReaderPane).row == messages.current
