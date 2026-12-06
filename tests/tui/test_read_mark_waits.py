"""The read mark that opening a message sets (D21), while another job, or another command, holds
the vault's lock (#386).

A sync holds the vault's lock for a moment after its sweep, to rename vault files for flags it
found changed and to match archived mail by its bytes; so do an archive, the vault bin's jobs and
another process's commands. ``vault_lock()`` never waits, and a write that finds the lock held is
turned away: ``U``, ``s``, ``#`` and ``u`` still say so. The read mark doesn't. It says nothing,
holds up no other write, and is made once the vault is free, while it is still wanted: as the
app's own job that held the lock ends, or as the app's look at the vault, every
``mark_seconds``, finds it free; one at a time, the oldest first. One waits for each message, by
where it is on the server, whichever of its rows it was opened from, its vault row in the Vault
scope or its server row in the others; ``mark_most`` at most, past which the oldest is left. With
no job of the app's own running, each waits ``mark_wait`` seconds at most, for a lock another
command keeps, then leaves its message unread. ``U`` on the message, which the list shows read,
takes its read mark back: nothing is sent while the header cache has the message unread, else
``U`` takes ``\\Seen`` away, as on any read message; shown unread, ``U`` marks it read, and the
read mark, made later, sends nothing. ``u`` takes back the newest read mark that waits, naming its
message, before any change on the undo stack. ``s``, ``m`` and ``#`` on the message drop its read
mark, as do ``U`` taking ``\\Seen`` away and ``s`` on its other row, whose job tells the app where
the message is: so a read mark made late never undoes what the user did meanwhile.

The tests hold the lock as another command holds it, or hold a sync at the step after its sweep
that runs under the lock, ``link_by_bytes()``: in CI the read mark found the vault so held, and
was lost, so that tests/tui/test_reader_logins.py's
``test_a_message_shown_as_refused_opens_by_itself_once_a_login_works`` timed out (#369).
"""

import dataclasses
import json
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from textual.pilot import Pilot

from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.listing import SERVER, VAULT, Scope
from mail_archive.core.opening import Origin
from mail_archive.core.state import Place
from mail_archive.core.sync import LOCK_DIR
from mail_archive.core.vault import MAILDIR, open_vault, sha256_file, vault_lock
from mail_archive.core.writes import UndoStack
from mail_archive.demo import MIN_SIZE
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import syncing, writing
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.text import one_line, subject
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.work import Job, JobNote, Reporter
from tests.conftest import DEMO_SEED
from tests.tui.helpers import SIZE, app_on, config_of, settle
from tests.tui.test_actions import to_folder
from tests.tui.test_live import until
from tests.tui.test_reader_logins import Key, listed, open_row, rows_shown
from tests.tui.test_write_logins import (
    BUSY,
    Said,
    Words,
    body,
    move_to_archive,
    no_login,
    server_only,
)
from tests.tui.test_writes import done, server_flags, server_uids

#: The demo's plain IMAP account, whose INBOX the tests open.
WORK = "work"

#: What U says when it takes back a read mark that waits for the vault: nothing was sent.
TAKEN_BACK = "Left it unread: its read mark hadn't reached the server yet."


@pytest.fixture
def demo(tmp_path: Path) -> DemoMailbox:
    """A small demo of the test's own, whose servers it may change.

    Returns:
        The demo, built.
    """
    built = DemoMailbox(tmp_path / "demo", size=MIN_SIZE, seed=DEMO_SEED)
    built.build()
    return built


def marking(demo: DemoMailbox, *, every: float = 0.05, wait: float = 60.0) -> MailArchiveApp:
    """The app on the demo, with the read mark on (D21).

    Args:
        demo: The demo.
        every: How often a read mark that waits looks at the vault, in seconds.
        wait: How long it waits with no job of the app's own running, in seconds.

    Returns:
        The app, not yet running.
    """
    app = app_on(demo, mark_read=True)
    app.mark_seconds, app.mark_wait = every, wait
    return app


@contextmanager
def held(demo: DemoMailbox) -> Iterator[None]:
    """Hold the vault's lock for a block, as another command does, such as an archive in
    another terminal."""
    with vault_lock(demo.backends.data_dir / LOCK_DIR, open_vault(demo.vault_root)):
        yield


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
    reader shows first, if it is unread, so that the test's own has the write to itself."""
    await settle(pilot)
    await to_folder(pilot, app, WORK, "INBOX")
    await pilot.press("l")
    await settle(pilot)
    await done(pilot, app)


def unread(app: MailArchiveApp, place: Place) -> list[Key]:
    """The unread messages the open folder's list shows alone in a place, top to bottom, but the
    one the reader shows: opening one marks it read (D21)."""
    keys = set(listed(app, place))
    return [
        (row.kind, row.id)
        for row in rows_shown(app)
        if row is not None and row.unread and (row.kind, row.id) in keys
    ]


def place_of(demo: DemoMailbox, key: Key) -> tuple[str, int]:
    """The folder and UID that a list row's message has on work's server.

    Returns:
        Its folder's name and its UID.
    """
    assert key[0] == SERVER
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        ((folder, uid),) = cache.execute(
            "SELECT f.name, s.uid FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE s.id = ?",
            (key[1],),
        ).fetchall()
    return folder, uid


def stores(demo: DemoMailbox) -> list[tuple[str | None, tuple[int, ...]]]:
    """Each UID STORE work's server has taken, by its folder and UIDs."""
    return [(call.folder, call.uids) for call in demo.servers[WORK].calls.matching("store_flags")]


def seen_in_cache(demo: DemoMailbox, key: Key) -> bool:
    """Whether the header cache has a message's row read."""
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        (value,) = cache.execute(
            "SELECT flags FROM server_messages WHERE id = ?", (key[1],)
        ).fetchone()
    return "\\Seen" in json.loads(value)


def shown_unread(app: MailArchiveApp, key: Key) -> bool:
    """Whether the open folder's list shows a message unread."""
    row = next(one for one in rows_shown(app) if one is not None and (one.kind, one.id) == key)
    return row.unread


def vault_file(demo: DemoMailbox, folder: str, uid: int) -> tuple[str, str]:
    """The name and sha256 that vault.db records of a message's file.

    Returns:
        Its file name, and its sha256.
    """
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        ((name, digest),) = vault_db.execute(
            "SELECT m.file_name, m.sha256 FROM messages m JOIN folders f ON f.id = m.folder_id "
            "WHERE m.account = ? AND f.name = ? AND m.uid = ?",
            (WORK, folder, uid),
        ).fetchall()
    return name, digest


def letters(name: str) -> str:
    """The Maildir flag letters of a vault file's name, as ``RS`` of ``1-5:2,RS.eml`` (D2)."""
    return name.removesuffix(".eml").rsplit(",", 1)[1]


def vault_row(demo: DemoMailbox, folder: str, uid: int) -> Key:
    """The row that the Vault scope lists for a message of work's that the vault holds.

    Returns:
        Its key, as ``(kind, id)``.
    """
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        ((row,),) = vault_db.execute(
            "SELECT m.id FROM messages m JOIN folders f ON f.id = m.folder_id "
            "WHERE m.account = ? AND f.name = ? AND m.uid = ?",
            (WORK, folder, uid),
        ).fetchall()
    return VAULT, row


def unread_in_vault(app: MailArchiveApp, demo: DemoMailbox) -> Key:
    """The first unread message the open folder's list shows in the vault, whose file's name has
    no ``S``, but the one the reader shows: it is also the Vault scope's first row."""
    return next(
        key
        for key in unread(app, Place.IN_VAULT)
        if "S" not in letters(vault_file(demo, *place_of(demo, key))[0])
    )


async def came_to(app: MailArchiveApp, key: Key) -> None:
    """Wait until the reader has come to a message by itself, as to the first row of a scope just
    picked, and opened it."""
    reader = app.query_one(ReaderPane)

    def there() -> bool:
        row = reader.row
        return row is not None and (row.kind, row.id) == key and reader.loaded is not None

    await until(there, "the reader, on the message")


async def listing(app: MailArchiveApp, key: Key) -> None:
    """Wait until the open folder's list shows a message, as once a scope just picked is read."""
    await until(
        lambda: any(row is not None and (row.kind, row.id) == key for row in rows_shown(app)),
        "the message, listed",
    )


def took_back(app: MailArchiveApp, key: Key) -> str:
    """What u says as it takes back the read mark that waits for a message, which it names."""
    row = next(one for one in rows_shown(app) if one is not None and (one.kind, one.id) == key)
    return one_line(
        f"Took back the read mark that hadn't reached the server yet: {subject(row.subject)}."
    )


def complaints(said: Said) -> list[str]:
    """What the notifications said of a change that couldn't be made, or that was turned away
    as one running already."""
    return [text for text in said.texts if "Can't" in text or "running already" in text]


async def turned_away(started: list[str], app: MailArchiveApp) -> None:
    """Wait until the read mark's job has started, and ended, which a held vault turned away."""
    await until(
        lambda: started == [writing.KIND] and writing.KIND not in app.jobs,
        "the read mark's job, and its end",
    )


# --- Made once the vault is let go --------------------------------------------------------------


async def test_a_read_mark_that_finds_the_vault_held_is_made_once_it_is_let_go(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With mark_read_on_open on, another command holds the vault's lock, as a sync holds it
    after its sweep, as the reader comes to an unread message only on the server. Its read mark
    says nothing, sends nothing and holds up no write, while the list shows the message read.
    Once the lock is let go, one UID STORE sets \\Seen, and the message reads read on the server,
    in the cache and in the list, the read mark on the undo stack; nothing said "Can't change it
    yet" (#386)."""
    app = marking(demo)
    said, started = Said(app), writes_started(app, monkeypatch)
    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        key = unread(app, Place.SERVER_ONLY)[0]
        folder, uid = place_of(demo, key)
        demo.servers[WORK].calls.clear()
        started.clear()
        with held(demo):
            await open_row(app, key)
            await turned_away(started, app)
            await settle(pilot)
            assert stores(demo) == [] and complaints(said) == [], said.texts
            assert not shown_unread(app, key)  # Shown read, on its way, as a flag change is.
        await until(
            lambda: stores(demo) == [(folder, (uid,))] and writing.KIND not in app.jobs,
            "the read mark, made",
        )
        await settle(pilot)
        assert "\\Seen" in server_flags(demo, folder, uid) and seen_in_cache(demo, key)
        assert not shown_unread(app, key)
        assert started == [writing.KIND, writing.KIND]  # Turned away once, then made.
        last = app.undo_stack.last
        assert last is not None and last.words == "Marked it read"
        assert said.texts == []  # The read mark says nothing, waiting or made.


async def test_a_read_mark_of_a_message_in_the_vault_renames_its_file_once_the_vault_is_let_go(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same for an unread message the vault holds, which the reader opens from its file:
    while another command holds the vault's lock, its read mark sends nothing and leaves its
    file's name alone; once the lock is let go, one UID STORE sets \\Seen, and the file is
    renamed for it, its bytes the same (D2, #386)."""
    app = marking(demo)
    said, started = Said(app), writes_started(app, monkeypatch)
    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        key = unread(app, Place.IN_VAULT)[0]
        folder, uid = place_of(demo, key)
        name, digest = vault_file(demo, folder, uid)
        assert "S" not in letters(name)
        demo.servers[WORK].calls.clear()
        started.clear()
        with held(demo):
            reader = await open_row(app, key)
            assert reader.loaded is not None and reader.loaded.opened.origin is Origin.VAULT
            await turned_away(started, app)
            await settle(pilot)
            assert stores(demo) == [] and vault_file(demo, folder, uid) == (name, digest)
        await until(
            lambda: stores(demo) == [(folder, (uid,))] and writing.KIND not in app.jobs,
            "the read mark, made",
        )
        await settle(pilot)
        now, same = vault_file(demo, folder, uid)
        assert now != name and "S" in letters(now) and same == digest
        assert sha256_file(next((demo.vault_root / MAILDIR).rglob(now))) == digest
        assert complaints(said) == [], said.texts


async def test_a_read_mark_a_syncs_step_after_its_sweep_held_up_is_made_as_the_sync_ends(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ctrl+r's sync holds the vault's lock in its step after its sweep, as it matches archived
    mail by its bytes, as the reader comes to an unread message only on the server: as in CI,
    where the read mark was lost so (#369). The read mark waits, saying nothing, while the sync
    runs, and the sync's end makes it, with no look at the vault in between: one UID STORE, and
    the message reads read (#386)."""
    app = marking(demo, every=60.0)  # No look at the vault while the test runs: the sync's end.
    said, started = Said(app), writes_started(app, monkeypatch)
    reached, go = threading.Event(), threading.Event()
    link = syncing.link_by_bytes

    def held_link(*args: object, **options: object) -> object:  # Under the vault's lock.
        reached.set()
        assert go.wait(30), "the test never let the sync go"
        return link(*args, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(syncing, "link_by_bytes", held_link)
    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        key = unread(app, Place.SERVER_ONLY)[0]
        folder, uid = place_of(demo, key)
        demo.servers[WORK].calls.clear()
        try:
            await pilot.press("ctrl+r")
            await until(reached.is_set, "the sync's step after its sweep, under the vault's lock")
            started.clear()
            await open_row(app, key)
            await turned_away(started, app)
            assert "sync" in app.jobs and stores(demo) == []
            assert complaints(said) == [], said.texts
        finally:
            go.set()
        await until(
            lambda: not app.jobs and stores(demo) == [(folder, (uid,))],
            "the sync's end, and the read mark",
        )
        await settle(pilot)
        assert "\\Seen" in server_flags(demo, folder, uid) and seen_in_cache(demo, key)
        assert not shown_unread(app, key)
        assert complaints(said) == [], said.texts


async def test_one_look_at_the_vault_at_a_time(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A look at the vault for a read mark that waits is held up, as on a drive slow to answer,
    such as an automount whose drive went away: the looks asked for meanwhile, every
    mark_seconds, start no thread beside it, so that slow looks can't use up the thread workers
    that opening mail needs. Once it ends, finding the vault free, the read mark is made, once
    (#386)."""
    app = marking(demo)
    said, started = Said(app), writes_started(app, monkeypatch)
    gate, lock = threading.Event(), threading.Lock()
    looks, running, most = [0], [0], [0]
    free = writing.vault_free

    def slow(*args: object) -> bool:  # On a thread worker, as every look is.
        with lock:
            looks[0] += 1
            running[0] += 1
            most[0] = max(most[0], running[0])
        try:
            assert gate.wait(30), "the test never let the look go"
            return free(*args)  # type: ignore[arg-type]
        finally:
            with lock:
                running[0] -= 1

    monkeypatch.setattr(writing, "vault_free", slow)
    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        key = unread(app, Place.SERVER_ONLY)[0]
        folder, uid = place_of(demo, key)
        demo.servers[WORK].calls.clear()
        started.clear()
        try:
            with held(demo):
                await open_row(app, key)
                await turned_away(started, app)
                await until(lambda: looks[0] == 1, "a look at the vault, held up")
                await pilot.pause(0.5)  # Ten more asked for, none started.
                assert looks[0] == 1 and most[0] == 1 and stores(demo) == []
        finally:
            gate.set()  # The vault is let go first, so the look finds it free.
        await until(
            lambda: stores(demo) == [(folder, (uid,))] and writing.KIND not in app.jobs,
            "the read mark, made",
        )
        await settle(pilot)
        assert most[0] == 1 and started == [writing.KIND, writing.KIND]
        assert complaints(said) == [], said.texts


# --- Not made: taken back, dropped, or given up ------------------------------------------------


@pytest.mark.parametrize(
    "vault_held", [True, False], ids=["the vault held", "the vault let go, before a look at it"]
)
async def test_u_while_a_read_mark_waits_takes_it_back(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch, vault_held: bool
) -> None:
    """While the read mark of an unread message only on the server waits for the vault, U on
    the message, which the list shows read, isn't turned away as a change running already: it
    takes the read mark back, its job finding the message unread in the header cache, so it
    sends nothing and logs in to nothing; the message stays unread on the server, in the cache
    and in the list, and no read mark follows; whether the vault is still held, or let go but
    not yet looked at again (#386)."""
    app = marking(demo, every=0.05 if vault_held else 60.0)
    said, started = Said(app), writes_started(app, monkeypatch)
    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        key = unread(app, Place.SERVER_ONLY)[0]
        folder, uid = place_of(demo, key)
        demo.servers[WORK].calls.clear()
        started.clear()
        with held(demo):
            await open_row(app, key)
            await turned_away(started, app)
            await settle(pilot)
            assert not shown_unread(app, key)
            if vault_held:
                await pilot.press("U")
                await done(pilot, app)
        if not vault_held:
            await pilot.press("U")
            await done(pilot, app)
        await pilot.pause(0.5)  # Ten looks at the vault, for the first case: none makes it.
        await settle(pilot)
        assert said.texts == [TAKEN_BACK], said.texts
        assert started == [writing.KIND, writing.KIND]  # The read mark's, turned away; U's.
        assert demo.servers[WORK].calls.count("LOGOUT") == 0  # No write's session, so no login.
        assert stores(demo) == []
        assert "\\Seen" not in server_flags(demo, folder, uid) and not seen_in_cache(demo, key)
        assert shown_unread(app, key)


async def test_U_on_a_waiting_mark_shown_unread_marks_it_read(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the read mark of an unread message only on the server waits, the list is read
    again, as the poll reads it once another process has written, and shows the message unread,
    as the cache has it. U on it then marks it read, as U does on any unread message, rather than
    take the mark back: one UID STORE, U's, which says "Marked it read." The read mark that
    waits, wanting the same, is made as U's job ends, finds the message read in the cache, and
    sends nothing, not even a login (#386)."""
    app = marking(demo, every=60.0)  # No look at the vault: U's job's end makes the mark.
    said, started = Said(app), writes_started(app, monkeypatch)
    server = demo.servers[WORK]
    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        key = unread(app, Place.SERVER_ONLY)[0]
        folder, uid = place_of(demo, key)
        server.calls.clear()
        started.clear()
        with held(demo):
            await open_row(app, key)
            await turned_away(started, app)
            await settle(pilot)
        app.refresh_mail()  # As the poll does once another process has written.
        await until(lambda: shown_unread(app, key), "the message shown unread, as the cache has it")
        await settle(pilot)
        await pilot.press("U")
        await until(
            lambda: started.count(writing.KIND) == 3 and writing.KIND not in app.jobs,
            "U's job, then the read mark's, which sends nothing",
        )
        await settle(pilot)
        assert said.texts == ["Marked it read."], said.texts
        assert stores(demo) == [(folder, (uid,))]  # U's alone.
        assert server.calls.count("LOGOUT") == 1  # U's session alone: the mark logged in to none.
        assert "\\Seen" in server_flags(demo, folder, uid) and seen_in_cache(demo, key)
        assert not shown_unread(app, key)
        last = app.undo_stack.last
        assert last is not None and last.words == "Marked it read"


async def test_U_on_a_waiting_mark_after_another_client_read_it_marks_it_unread(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the read mark of an unread message only on the server waits for the vault, another
    client reads the message, and ctrl+r's sync brings \\Seen into the header cache. U on it,
    shown read, then does what U does on a read message: its job finds it read in the cache, and
    takes \\Seen away, one UID STORE, saying "Marked it unread."; the message ends unread on
    the server, in the cache and in the list, and no read mark follows (#386, review probe
    P10)."""
    app = marking(demo, every=60.0)  # Only the sync's end looks at the vault, held then.
    said, started = Said(app), writes_started(app, monkeypatch)
    server = demo.servers[WORK]
    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        key = unread(app, Place.SERVER_ONLY)[0]
        folder, uid = place_of(demo, key)
        server.calls.clear()
        started.clear()
        with held(demo):
            await open_row(app, key)
            await turned_away(started, app)
            server.set_flags(folder, uid, [*server_flags(demo, folder, uid), "\\Seen"])
            await pilot.press("ctrl+r")
            await until(
                lambda: "sync" not in app.jobs and seen_in_cache(demo, key),
                "ctrl+r's sync, which brings the other client's \\Seen in",
                seconds=20,
            )
            await settle(pilot)
            assert not shown_unread(app, key)  # Read, as the cache has it now.
        said.texts.clear()
        await pilot.press("U")
        await done(pilot, app)
        await pilot.pause(0.3)
        await settle(pilot)
        assert said.texts == ["Marked it unread."], said.texts
        assert stores(demo) == [(folder, (uid,))]  # U's, taking \Seen away.
        assert "\\Seen" not in server_flags(demo, folder, uid) and not seen_in_cache(demo, key)
        assert shown_unread(app, key)


async def test_u_while_a_read_mark_waits_takes_it_back_before_the_change_before_it(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """s stars a message that is read; then, while another command holds the vault, the reader
    comes to an unread message only on the server, whose read mark waits. u takes back the
    newest change, as it would a read mark made: the one that waits, sending nothing, and says
    so, naming the message; no read mark follows once the vault is let go. The star stays, and
    stays on the undo stack, for the next u (#386)."""
    app = marking(demo)
    said, started = Said(app), writes_started(app, monkeypatch)
    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        shown = app.query_one(ReaderPane).row
        first = next(
            (row.kind, row.id)
            for row in rows_shown(app)
            if row is not None
            and row.messages == 1
            and row.kind == SERVER
            and row.state.place is not Place.ONLY_COPY
            and not row.unread
            and not row.starred
            and (shown is None or (row.kind, row.id) != (shown.kind, shown.id))
        )
        await open_row(app, first)  # Read already: opening it marks nothing.
        await settle(pilot)
        starred = place_of(demo, first)
        await pilot.press("s")
        await done(pilot, app)
        assert "\\Flagged" in server_flags(demo, *starred)
        key = unread(app, Place.SERVER_ONLY)[0]
        folder, uid = place_of(demo, key)
        demo.servers[WORK].calls.clear()
        said.texts.clear()
        started.clear()
        with held(demo):
            await open_row(app, key)
            await turned_away(started, app)
            await pilot.press("u")
            await settle(pilot)
        await pilot.pause(0.5)  # Ten looks at the vault: none makes the read mark.
        await settle(pilot)
        assert said.texts == [took_back(app, key)], said.texts
        assert started == [writing.KIND] and stores(demo) == []  # u ran no job.
        assert "\\Seen" not in server_flags(demo, folder, uid) and shown_unread(app, key)
        assert "\\Flagged" in server_flags(demo, *starred)
        last = app.undo_stack.last
        assert last is not None and last.words == "Starred it"


@pytest.mark.parametrize("key_pressed", ["s", "m"])
async def test_s_or_m_on_a_message_whose_read_mark_waits_drops_it(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch, key_pressed: str
) -> None:
    """While the read mark of an unread message only on the server waits for the vault, s or m
    on the message isn't turned away as a change running already: s by the vault another command
    holds, as ever, which it says; m moves it, as a move needs no vault. Either drops the read
    mark, so that none follows once the vault is let go, which could undo what the user did
    meanwhile (#386)."""
    app = marking(demo)
    said, started = Said(app), writes_started(app, monkeypatch)
    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        key = unread(app, Place.SERVER_ONLY)[0]
        folder, uid = place_of(demo, key)
        demo.servers[WORK].calls.clear()
        said.texts.clear()
        with held(demo):
            started.clear()
            await open_row(app, key)
            await turned_away(started, app)
            if key_pressed == "s":
                await pilot.press("s")
                await done(pilot, app)
            else:
                await move_to_archive(pilot, app)
        await pilot.pause(0.5)  # Ten looks at the vault: none makes this read mark.
        await settle(pilot)
        await done(pilot, app)
        assert not [text for text in said.texts if "running already" in text], said.texts
        # Once moved, the reader shows the message in its place, whose own read mark may follow.
        assert (folder, (uid,)) not in stores(demo)
        assert not [one for one in stores(demo) if one[0] == "Archive"]
        if key_pressed == "s":
            assert said.texts == [f"Can't change it yet: {BUSY}"], said.texts
            assert stores(demo) == [] and not seen_in_cache(demo, key)
            assert "\\Seen" not in server_flags(demo, folder, uid)
        else:
            assert uid not in server_uids(demo, folder)


async def test_each_message_keeps_its_read_mark_while_the_apps_archive_holds_the_vault(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """e archives a message, whose fetch the server holds, under the vault's lock, as a long
    archive holds it; meanwhile the reader comes to three unread messages only on the server.
    Each one's read mark waits, saying nothing, each message shown read. Once the archive ends,
    the three are made, one at a time, the oldest first, with no look at the vault in between:
    three UID STOREs, one for each message, and each reads read on the server, in the cache and
    in the list (#386)."""
    app = marking(demo, every=60.0)  # No look at the vault: the archive's end makes them.
    said, started = Said(app), writes_started(app, monkeypatch)
    server = demo.servers[WORK]
    reached, go = threading.Event(), threading.Event()

    def hold() -> None:  # The archive's fetch, under the vault's lock.
        reached.set()
        assert go.wait(30), "the test never let the archive go"

    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        three = unread(app, Place.SERVER_ONLY)[:3]
        assert len(three) == 3
        shown = app.query_one(ReaderPane).row
        archived = next(
            (row.kind, row.id)
            for row in rows_shown(app)
            if row is not None
            and row.messages == 1
            and row.state.place is Place.SERVER_ONLY
            and (row.kind, row.id) not in three
            and (shown is None or (row.kind, row.id) != (shown.kind, shown.id))
        )
        places = [place_of(demo, key) for key in three]
        await open_row(app, archived)
        await done(pilot, app)
        server.calls.clear()
        server.before("fetch_messages", hold)
        try:
            await pilot.press("e")
            await until(reached.is_set, "the archive's fetch, under the vault's lock")
            for key in three:
                started.clear()
                await open_row(app, key)
                await turned_away(started, app)
            await settle(pilot, jobs=False)
            assert "archive" in app.jobs and stores(demo) == []
            assert not any(shown_unread(app, key) for key in three)  # Each one on its way.
            assert complaints(said) == [], said.texts
        finally:
            go.set()
        await until(
            lambda: not app.jobs and len(stores(demo)) == 3,
            "the archive's end, and the three read marks",
            seconds=30,
        )
        await pilot.pause(0.3)
        await settle(pilot)
        assert stores(demo) == [(folder, (uid,)) for folder, uid in places]  # Oldest first.
        for key, (folder, uid) in zip(three, places, strict=True):
            assert "\\Seen" in server_flags(demo, folder, uid) and seen_in_cache(demo, key)
            assert not shown_unread(app, key)
        assert complaints(said) == [], said.texts


async def test_U_and_u_take_back_the_marks_they_name_and_the_others_are_made(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While another command holds the vault, the reader comes to three unread messages only on
    the server, and each one's read mark waits. Back on the second, shown read, U takes back
    that one alone; u then takes back the newest that still waits, the third, naming it. Once
    the vault is let go, the first alone is made: one UID STORE (#386)."""
    app = marking(demo)
    said, started = Said(app), writes_started(app, monkeypatch)
    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        first, second, third = unread(app, Place.SERVER_ONLY)[:3]
        places = [place_of(demo, key) for key in (first, second, third)]
        demo.servers[WORK].calls.clear()
        with held(demo):
            for key in (first, second, third):
                started.clear()
                await open_row(app, key)
                await turned_away(started, app)
            started.clear()
            await open_row(app, second)  # Back to it, shown read: no read mark of its own.
            await settle(pilot)
            await pilot.press("U")
            await done(pilot, app)
            await pilot.press("u")
            await settle(pilot)
            assert said.texts == [TAKEN_BACK, took_back(app, third)], said.texts
        made = [(places[0][0], (places[0][1],))]
        await until(
            lambda: stores(demo) == made and writing.KIND not in app.jobs,
            "the first's read mark, made",
        )
        await pilot.pause(0.5)
        await settle(pilot)
        assert stores(demo) == made
        assert not shown_unread(app, first) and seen_in_cache(demo, first)
        for key, (folder, uid) in zip((second, third), places[1:], strict=True):
            assert "\\Seen" not in server_flags(demo, folder, uid) and not seen_in_cache(demo, key)
            assert shown_unread(app, key)
        assert not [text for text in said.texts if "running already" in text], said.texts


@pytest.mark.parametrize("back", [False, True], ids=["to the vault scope", "and back"])
@pytest.mark.parametrize("key_pressed", ["U", "u"])
async def test_U_or_u_takes_back_a_messages_read_mark_whichever_of_its_rows_it_waits_from(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch, key_pressed: str, back: bool
) -> None:
    """While another command holds the vault, the reader comes to an unread message the vault
    holds, in the All scope, and its read mark waits. The Vault scope lists the message as its
    vault row, which the reader comes to, its first: that opening's read mark waits in place of
    the first, as one waits for each message, by where it is on the server; and so does the next
    opening's, back in the All scope. U on the message, shown read, or u takes that read mark
    back: once the vault is let go, nothing is sent, and the message stays unread on the server,
    in the cache, in the list and in its file's name (#386, review NEW-1)."""
    app = marking(demo)
    said, started = Said(app), writes_started(app, monkeypatch)
    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        key = unread_in_vault(app, demo)
        folder, uid = place_of(demo, key)
        name, _ = vault_file(demo, folder, uid)
        twin = vault_row(demo, folder, uid)
        demo.servers[WORK].calls.clear()
        with held(demo):
            started.clear()
            await open_row(app, key)
            await turned_away(started, app)
            app.set_scope(Scope.VAULT)  # As z, z does, by way of the Server scope.
            await came_to(app, twin)
            await until(
                lambda: started == [writing.KIND] * 2 and writing.KIND not in app.jobs,
                "the vault row's read mark, turned away",
            )
            shown = twin
            if back:
                app.set_scope(Scope.ALL)  # As z does, once more.
                await listing(app, key)
                await open_row(app, key)
                await until(
                    lambda: started == [writing.KIND] * 3 and writing.KIND not in app.jobs,
                    "the server row's read mark, turned away",
                )
                shown = key
            await settle(pilot)
            assert not shown_unread(app, shown)
            note = TAKEN_BACK if key_pressed == "U" else took_back(app, shown)
            await pilot.press(key_pressed)
            await done(pilot, app)
        await pilot.pause(0.5)  # Ten looks at the vault, if a read mark waits: none should.
        await settle(pilot)
        assert said.texts == [note], said.texts
        assert stores(demo) == [] and demo.servers[WORK].calls.count("LOGOUT") == 0
        assert "\\Seen" not in server_flags(demo, folder, uid) and not seen_in_cache(demo, key)
        assert shown_unread(app, shown) and vault_file(demo, folder, uid)[0] == name


async def test_U_taking_seen_away_drops_the_read_mark_its_messages_other_row_waits_with(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While another command holds the vault, the reader comes to an unread message the vault
    holds as its vault row, the Vault scope's first, and its read mark waits. Another client
    reads the message, and ctrl+r's sync brings \\Seen into the header cache, so that the All
    scope shows the message read, with no read mark of its row's own. Once the vault is let go,
    U on it takes \\Seen away: one UID STORE, U's. The read mark that waits, opened from the vault
    row, isn't made after it, as U's job's end looks at the vault, which would undo U (#386)."""
    app = marking(demo, every=60.0)  # Only a job's end looks at the vault: U's does.
    said, started = Said(app), writes_started(app, monkeypatch)
    server = demo.servers[WORK]
    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        key = unread_in_vault(app, demo)
        folder, uid = place_of(demo, key)
        twin = vault_row(demo, folder, uid)
        server.calls.clear()
        with held(demo):
            started.clear()
            app.set_scope(Scope.VAULT)
            await came_to(app, twin)
            await turned_away(started, app)
            server.set_flags(folder, uid, [*server_flags(demo, folder, uid), "\\Seen"])
            await pilot.press("ctrl+r")
            await until(
                lambda: "sync" not in app.jobs and seen_in_cache(demo, key),
                "ctrl+r's sync, which brings the other client's \\Seen in",
                seconds=20,
            )
            app.set_scope(Scope.ALL)
            await listing(app, key)
            await open_row(app, key)  # Read, as the cache has it: its opening marks nothing.
            await settle(pilot)
            assert not shown_unread(app, key) and started.count(writing.KIND) == 1
        said.texts.clear()
        await pilot.press("U")
        await done(pilot, app)
        await pilot.pause(0.3)
        await settle(pilot)
        assert said.texts == ["Marked it unread."], said.texts
        assert stores(demo) == [(folder, (uid,))]  # U's alone, taking \Seen away.
        assert "\\Seen" not in server_flags(demo, folder, uid) and not seen_in_cache(demo, key)
        assert shown_unread(app, key)


async def test_past_the_bound_the_oldest_waiting_read_mark_is_left(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With room for two read marks to wait (mark_most), the reader comes to three unread
    messages only on the server while another command holds the vault: the third one's waiting
    leaves the first one's to the next opening of its message, or U, which shows unread again,
    as the cache has it. Once the vault is let go, the second and the third are made, once each,
    saying nothing (#386)."""
    app = marking(demo)
    app.mark_most = 2
    said, started = Said(app), writes_started(app, monkeypatch)
    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        first, second, third = unread(app, Place.SERVER_ONLY)[:3]
        places = [place_of(demo, key) for key in (first, second, third)]
        demo.servers[WORK].calls.clear()
        with held(demo):
            for key in (first, second, third):
                started.clear()
                await open_row(app, key)
                await turned_away(started, app)
            await settle(pilot)
            assert shown_unread(app, first)
            assert not shown_unread(app, second) and not shown_unread(app, third)
        made = [(folder, (uid,)) for folder, uid in places[1:]]
        await until(
            lambda: stores(demo) == made and writing.KIND not in app.jobs,
            "the second's and the third's read marks, made",
        )
        await pilot.pause(0.5)
        await settle(pilot)
        assert stores(demo) == made
        assert shown_unread(app, first) and not seen_in_cache(demo, first)
        assert said.texts == [], said.texts


async def test_a_read_mark_gives_up_on_a_vault_another_command_keeps(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no job of the app's own running, a read mark waits mark_wait seconds at most for a
    vault another command keeps: then it gives up, saying nothing, and the list shows the message
    unread again, as the cache has it; nothing is sent once the vault is let go (#386)."""
    app = marking(demo, wait=0.5)
    said, started = Said(app), writes_started(app, monkeypatch)
    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        key = unread(app, Place.SERVER_ONLY)[0]
        folder, uid = place_of(demo, key)
        demo.servers[WORK].calls.clear()
        started.clear()
        with held(demo):
            await open_row(app, key)
            await turned_away(started, app)
            await until(lambda: shown_unread(app, key), "the message shown unread again")
            await settle(pilot)
        await pilot.pause(0.5)
        await settle(pilot)
        assert started == [writing.KIND] and stores(demo) == []
        assert said.texts == [], said.texts
        assert "\\Seen" not in server_flags(demo, folder, uid) and shown_unread(app, key)


async def test_a_late_read_mark_whose_row_names_another_message_by_then_sends_nothing(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the read mark of an unread message waits for the vault, the row it was opened from
    comes to name another message, as a vault row's id can once its file has gone to the vault
    bin and another message is archived: here the cache row's UID changes under it. Made once
    the vault is let go, the mark finds the row no longer where its message was, and sends
    nothing, says nothing and logs in to nothing (#386)."""
    app = marking(demo)
    said, started = Said(app), writes_started(app, monkeypatch)
    server = demo.servers[WORK]
    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        key = unread(app, Place.SERVER_ONLY)[0]
        server.calls.clear()
        started.clear()
        with held(demo):
            await open_row(app, key)
            await turned_away(started, app)
            with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache, cache:
                cache.execute(
                    "UPDATE server_messages SET uid = uid + 100000 WHERE id = ?", (key[1],)
                )
        await until(
            lambda: started.count(writing.KIND) == 2 and writing.KIND not in app.jobs,
            "the read mark, made again",
        )
        await pilot.pause(0.3)
        await settle(pilot)
        assert stores(demo) == [] and server.calls.count("LOGOUT") == 0
        assert said.texts == [], said.texts


async def test_a_read_mark_whose_job_couldnt_find_its_message_isnt_kept_waiting(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read mark's job can't read the header cache for a moment, so it can't find where its
    message is on the server, as the vault, held by another command, turns it away. Not to be
    told from a read mark opened from the message's other row, it isn't kept: the list shows the
    message unread again, nothing is said, and nothing is sent once the vault is let go; the next
    opening, or U, marks it read, as before (#386)."""
    app = marking(demo)
    said, started = Said(app), writes_started(app, monkeypatch)
    cached = writing._cached

    def unreadable(*args: object) -> object:
        monkeypatch.setattr(writing, "_cached", cached)  # Once.
        raise sqlite3.OperationalError("database is locked")

    async with app.run_test(size=SIZE) as pilot:
        await on_work_inbox(pilot, app)
        key = unread(app, Place.SERVER_ONLY)[0]
        folder, uid = place_of(demo, key)
        demo.servers[WORK].calls.clear()
        started.clear()
        monkeypatch.setattr(writing, "_cached", unreadable)
        with held(demo):
            await open_row(app, key)
            await turned_away(started, app)
            await until(lambda: shown_unread(app, key), "the message shown unread again")
            await settle(pilot)
        await pilot.pause(0.5)  # Ten looks at the vault, if a read mark waits: none does.
        await settle(pilot)
        assert started == [writing.KIND] and stores(demo) == [] and said.texts == []
        assert "\\Seen" not in server_flags(demo, folder, uid) and not seen_in_cache(demo, key)


# --- The read mark's job on its own --------------------------------------------------------------


def inbox_rows(demo: DemoMailbox) -> list[tuple[int, frozenset[str]]]:
    """The header cache's rows of work's INBOX, by id, with each one's flags.

    Returns:
        Each present row's id and flags, oldest first.
    """
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        found = cache.execute(
            "SELECT s.id, s.flags FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE f.account = ? AND f.name = 'INBOX' AND s.present = 1 ORDER BY s.id",
            (WORK,),
        ).fetchall()
    return [(row, frozenset(json.loads(flags))) for row, flags in found]


def copy_at(demo: DemoMailbox, row_id: int) -> tuple[str, str, int, int]:
    """Where a header cache row's message is on the server.

    Returns:
        Its account, folder, the folder's UIDVALIDITY, and its UID.
    """
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        ((account, folder, uidvalidity, uid),) = cache.execute(
            "SELECT f.account, f.name, s.uidvalidity, s.uid FROM server_messages s "
            "JOIN folders f ON f.id = s.folder_id WHERE s.id = ?",
            (row_id,),
        ).fetchall()
    return account, folder, uidvalidity, uid


def test_the_read_marks_job_tells_the_app_the_vault_is_held_and_says_nothing(
    demo: DemoMailbox,
) -> None:
    """Run without an app, while another command holds the vault: the read mark's job makes no
    login, says nothing and pushes nothing, but tells the app, which makes it again once the
    vault is free, with where the message was, as the header cache has it; U's job, the same
    change not quiet, says the vault is busy, as ever. The app's look at the vault, taken and
    let go at once on a thread worker, finds it held, then free (#386)."""
    backends = dataclasses.replace(demo.backends, open_writable_session=no_login)
    config = config_of(demo.backends)
    (work,) = [one for one in config.accounts if one.id == WORK]
    unread_id = next(row for row, flags in inbox_rows(demo) if "\\Seen" not in flags)
    row = dataclasses.replace(server_only(), kind=SERVER, id=unread_id)
    seen = writing.Change(work, row, add=frozenset({"\\Seen"}))
    stack = UndoStack()
    with held(demo):
        recorder, reporter = body()
        writing.flags(reporter, backends, config, stack, seen, logins=Words(), quiet=True)
        assert recorder.notes == [] and len(stack) == 0
        (waits,) = recorder.messages
        assert isinstance(waits, writing.ReadMarkWaits) and waits.job is reporter.job
        assert waits.at == copy_at(demo, unread_id)
        recorder, reporter = body()
        writing.flags(reporter, backends, config, stack, seen, logins=Words())
        assert recorder.notes == [(f"Can't change it yet: {BUSY}", "warning")]
        assert not any(isinstance(one, writing.ReadMarkWaits) for one in recorder.messages)
        assert writing.vault_free(backends, config) is False
    assert writing.vault_free(backends, config) is True


@pytest.mark.parametrize("cached", ["read", "gone"])
def test_a_read_mark_sends_nothing_for_a_message_the_cache_has_read_or_lost(
    demo: DemoMailbox, cached: str
) -> None:
    """A read mark made for a message the header cache has read by the time it runs, as after
    another client's change that a sync brought in, or no longer has, as once it was moved
    elsewhere, sends nothing, says nothing and pushes nothing: it is wanted only while the
    message is unread. It asks the cache before it takes the vault's lock or logs in, so it
    makes no login for nothing either (#386)."""
    config = config_of(demo.backends)
    (work,) = [one for one in config.accounts if one.id == WORK]
    rows = inbox_rows(demo)
    read = next(row for row, flags in rows if "\\Seen" in flags)
    row_id = read if cached == "read" else max(row for row, _ in rows) + 1000
    row = dataclasses.replace(server_only(), kind=SERVER, id=row_id)  # As shown: unread.
    backends = dataclasses.replace(demo.backends, open_writable_session=no_login)
    stack = UndoStack()
    recorder, reporter = body()
    seen = writing.Change(work, row, add=frozenset({"\\Seen"}))
    writing.flags(reporter, backends, config, stack, seen, logins=Words(), quiet=True)
    assert recorder.notes == [] and recorder.messages == [] and len(stack) == 0
    assert stores(demo) == []


def test_a_late_read_mark_changes_only_the_message_it_was_opened_on(demo: DemoMailbox) -> None:
    """A read mark made late carries where its message was as it was first tried: if its row now
    names a message somewhere else, it sends nothing, says nothing, pushes nothing and makes no
    login; where it was, it is made, as ever (#386)."""
    config = config_of(demo.backends)
    (work,) = [one for one in config.accounts if one.id == WORK]
    unread_id = next(row for row, flags in inbox_rows(demo) if "\\Seen" not in flags)
    row = dataclasses.replace(server_only(), kind=SERVER, id=unread_id)
    account, folder, uidvalidity, uid = copy_at(demo, unread_id)
    elsewhere = writing.Change(
        work, row, add=frozenset({"\\Seen"}), at=(account, folder, uidvalidity, uid + 1)
    )
    backends = dataclasses.replace(demo.backends, open_writable_session=no_login)
    stack = UndoStack()
    recorder, reporter = body()
    writing.flags(reporter, backends, config, stack, elsewhere, logins=Words(), quiet=True)
    assert recorder.notes == [] and recorder.messages == [] and len(stack) == 0
    assert stores(demo) == []
    there = dataclasses.replace(elsewhere, at=(account, folder, uidvalidity, uid))
    recorder, reporter = body()
    writing.flags(reporter, demo.backends, config, stack, there, logins=Words(), quiet=True)
    assert recorder.notes == [] and len(stack) == 1
    assert stores(demo) == [(folder, (uid,))]


@pytest.mark.parametrize(
    ("add", "remove", "told"),
    [
        (frozenset(), frozenset({"\\Seen"}), True),
        (frozenset({"\\Flagged"}), frozenset(), True),
        (frozenset({"\\Seen"}), frozenset(), False),
    ],
    ids=["U taking seen away", "s", "U marking it read"],
)
def test_a_flag_change_of_the_users_tells_the_app_where_its_message_is_unless_it_marks_it_read(
    demo: DemoMailbox, add: frozenset[str], remove: frozenset[str], told: bool
) -> None:
    """A flag change of the user's, run without an app, other than marking a message read, tells
    the app where the message is on the server before it is stored, which it says once stored:
    so that the app drops the read mark that waits for the message, whichever of its rows it was
    opened from. Marking it read, which a read mark that waits wants too, doesn't (#386)."""
    config = config_of(demo.backends)
    (work,) = [one for one in config.accounts if one.id == WORK]
    row_id = next(
        row
        for row, flags in inbox_rows(demo)
        if ("\\Seen" in flags) == ("\\Seen" in remove) and "\\Flagged" not in flags
    )
    row = dataclasses.replace(server_only(), kind=SERVER, id=row_id)
    stack = UndoStack()
    recorder, reporter = body()
    change = writing.Change(work, row, add=add, remove=remove)
    writing.flags(reporter, demo.backends, config, stack, change, logins=Words())
    sent = [type(message) for message in recorder.messages]
    assert sent == ([writing.ReadMarkUnwanted] if told else []) + [JobNote], recorder.messages
    unwanted = [one for one in recorder.messages if isinstance(one, writing.ReadMarkUnwanted)]
    assert [one.at for one in unwanted] == ([copy_at(demo, row_id)] if told else [])
    assert len(stack) == 1 and len(stores(demo)) == 1
