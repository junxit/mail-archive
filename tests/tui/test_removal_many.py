"""Remove from vault, several messages at once (#129): ``R`` on the list's selection, or on a
conversation from its row or the thread view, asks once for all of them, counting what goes and
what it loses, and a second time for the last copies; the job reads every plan again under the
vault's lock; and a removal that stops partway names what it removed and what it didn't."""

import errno
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest
from textual.pilot import Pilot
from textual.widgets import Static

from mail_archive.backends import Backends
from mail_archive.core import bin as vault_bin
from mail_archive.core.db import CACHE, CACHE_FILE, transaction
from mail_archive.core.db import connect as connect_database
from mail_archive.core.listing import SERVER, VAULT, Row, Scope
from mail_archive.core.removal import Loss, RemovalPlan, VaultFile, plan_removals
from mail_archive.core.state import Detail, MessageState, Place, attach_vault
from mail_archive.core.vault import MARKER, open_vault
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import removing
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.removing import Removals, last_copies
from mail_archive.tui.screens.removal import ConfirmLastCopy, ConfirmRemoval, _many
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.sidebar import Sidebar
from mail_archive.tui.widgets.status_bar import StatusBar
from mail_archive.tui.work import Job, Reporter
from tests.conftest import copy_demo
from tests.tui.helpers import SIZE, add_keys, app_on, config_of, settle
from tests.tui.test_actions import Recorder, notes, until
from tests.tui.test_conversations import START, app_of, made_backends, message
from tests.tui.test_removal import (
    add_twin,
    asked,
    entries,
    in_vault,
    input_output_error,
    moved_to_trash,
    removed_elsewhere,
    text,
    to_row,
    to_scope,
    trashable_rows,
    vault_file_count,
    work_rows,
)
from tests.tui.test_retired import open_in_sidebar

# --- R on the list's selection ----------------------------------------------------------------


async def choose(pilot: Pilot[None], app: MailArchiveApp, wanted: dict[Place, int]) -> list[Row]:
    """Select with ``x`` the list's first rows of one message in each place a test wants, as
    many as it wants of each, with no detail, as a person would.

    Returns:
        The rows selected, in the order of their ids.
    """
    messages = app.query_one(MessageList)
    picked: dict[Place, list[Row]] = {place: [] for place in wanted}
    for index in range(messages.rows):
        messages.move_to(index)
        await settle(pilot)
        row = messages.current
        if row is None or row.messages != 1 or row.state.detail is not Detail.NONE:
            continue
        place = row.state.place
        if place in wanted and len(picked[place]) < wanted[place]:
            await pilot.press("x")
            picked[place].append(row)
        if all(len(picked[place]) == number for place, number in wanted.items()):
            return sorted((row for rows in picked.values() for row in rows), key=lambda r: r.id)
    raise AssertionError(f"the list has too few rows of one message for {wanted}")


def removed_rows(demo: DemoMailbox) -> set[int]:
    """The ``messages`` rows whose files wait in the demo's vault bin."""
    return {entry.message_row for entry in entries(demo) if entry.message_row is not None}


def files_of(demo: DemoMailbox, rows: list[Row]) -> set[int]:
    """The ``messages`` rows of the vault files that hold some rows' messages, as the question
    reads them."""
    return {
        file.row
        for plan in plans_of(demo, [(row.kind, row.id) for row in rows]).values()
        if plan is not None
        for file in plan.files
    }


async def test_r_on_a_selection_asks_once_then_names_its_last_copies_and_removes_them_all(
    demo_mailbox: DemoMailbox,
) -> None:
    """``R`` on a selection of five archived messages, two of them the last copy, asks once,
    counting them and saying it will ask again; the second question names two last copies;
    ``Enter`` there removes all five's files to the vault bin, and the selection is cleared
    (acceptance criterion 1)."""
    app = app_on(demo_mailbox)
    before = vault_file_count(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await open_in_sidebar(pilot, app, "work", "INBOX")
        await pilot.press("l")
        picked = await choose(pilot, app, {Place.ONLY_COPY: 2, Place.IN_VAULT: 3})
        files = files_of(demo_mailbox, picked)
        messages = app.query_one(MessageList)
        assert len(messages.selected) == 5 and len(files) == 5
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        shown = text(app)
        assert "Remove 5 messages from your vault?" in shown
        assert "Their 5 files go to the vault bin" in shown
        assert "2 of them are the last copy, so you'll be asked again." in shown
        await pilot.press("enter")
        await asked(pilot, app, ConfirmLastCopy)
        shown = text(app)
        assert "2 of these 5 messages are the last copy." in shown
        assert "2 are the last copy: no server has them" in shown
        assert "Remove all 5 messages?" in shown
        await pilot.press("enter")
        await until(
            pilot,
            lambda: "remove" not in app.jobs and len(entries(demo_mailbox)) == 5,
            "the removal of the five",
        )
        await settle(pilot)
        assert messages.selected == set()
        said = [note for note in notes(app) if note.startswith("Removed 5 messages from")]
        assert said and "Their 5 files wait in the vault bin for 30 days, as entries " in said[0]
    assert removed_rows(demo_mailbox) == files
    assert vault_file_count(demo_mailbox) == before - 5


async def test_escape_at_either_question_removes_nothing_and_keeps_the_selection(
    demo_mailbox: DemoMailbox,
) -> None:
    """``Esc`` at the first question, and at the second, removes nothing and leaves the
    selection as it was; the question counts the message that isn't in the vault, which it
    passes over (acceptance criterion 3)."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await open_in_sidebar(pilot, app, "work", "INBOX")
        await pilot.press("l")
        await choose(pilot, app, {Place.ONLY_COPY: 1, Place.IN_VAULT: 1, Place.SERVER_ONLY: 1})
        messages = app.query_one(MessageList)
        selected = set(messages.selected)
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        shown = text(app)
        assert "Remove 2 messages from your vault?" in shown
        assert "1 other message chosen isn't in your vault, so it is passed over." in shown
        assert "1 of them is the last copy, so you'll be asked again." in shown
        await pilot.press("escape")
        await settle(pilot)
        assert not isinstance(app.screen, ConfirmRemoval) and "remove" not in app.jobs
        assert messages.selected == selected

        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        await pilot.press("enter")
        await asked(pilot, app, ConfirmLastCopy)
        assert "1 of these 2 messages is the last copy." in text(app)
        await pilot.press("escape")
        await settle(pilot)
        assert not isinstance(app.screen, ConfirmRemoval | ConfirmLastCopy)
        assert "remove" not in app.jobs
        assert messages.selected == selected
    assert entries(demo_mailbox) == []


async def test_r_on_a_selection_with_nothing_in_the_vault_says_so(
    demo_mailbox: DemoMailbox,
) -> None:
    """A selection none of whose messages is in the vault asks nothing, and says so."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await open_in_sidebar(pilot, app, "work", "INBOX")
        await pilot.press("l")
        await choose(pilot, app, {Place.SERVER_ONLY: 2})
        before = len(notes(app))
        await pilot.press("R")
        await until(pilot, lambda: len(notes(app)) > before, "the note")
        await settle(pilot)
        assert notes(app)[-1] == (
            "Nothing to remove: none of the 2 messages chosen is in your vault."
        )
        assert not isinstance(app.screen, ConfirmRemoval)
        assert len(app.query_one(MessageList).selected) == 2


# --- R on a conversation ----------------------------------------------------------------------

#: How many messages the conversation of these tests holds: the third, a reply, in Sent.
TALK = 5


def talk_server() -> FakeImapServer:
    """A fake server with a conversation of :data:`TALK` messages, the account's replies in
    Sent, as #10's tests make it, and nothing else."""
    server = FakeImapServer()
    server.add_folder("Sent", special_use="\\Sent")
    for number in range(TALK):
        folder = "Sent" if number % 3 == 2 else "INBOX"
        flags = {"\\Seen"} if folder == "Sent" else set()
        server.add_message(
            folder, message(number), flags=flags, internal_date=START + timedelta(hours=number)
        )
    return server


@pytest.fixture
def talk(tmp_path: Path) -> Iterator[Backends]:
    """The conversation's backends, synced.

    Yields:
        The backends.
    """
    yield made_backends(tmp_path / "talk", talk_server())


def vault_rows(backends: Backends) -> int:
    """How many rows the vault's vault.db records: none before the first archive makes it."""
    root = load_vault(backends)
    if not (root / MARKER).is_file():
        return 0
    with closing(open_vault(root).open_db()) as vault_db:
        return vault_db.execute("SELECT count(*) FROM messages").fetchone()[0]


def bin_entries(backends: Backends) -> list[vault_bin.Entry]:
    """What the vault's bin holds."""
    with closing(open_vault(load_vault(backends)).open_db()) as vault_db:
        return vault_bin.entries(vault_db)


def load_vault(backends: Backends) -> Path:
    """The vault's directory, from the run's config."""
    return config_of(backends).vault


async def test_r_on_a_conversation_removes_every_message_of_it_after_one_question(
    talk: Backends,
) -> None:
    """A conversation archived with ``e``: ``R`` in the thread view asks once for every message
    of it, counting them, and ``Esc`` keeps them; ``R`` on its row in the list asks the same,
    and ``Enter`` removes every one of its messages' files, Sent's too (acceptance
    criterion 2)."""
    app = app_of(talk)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot, seconds=30)
        messages = app.query_one(MessageList)
        row = messages.current
        assert row is not None and row.messages == TALK
        await pilot.press("e")
        await until(pilot, lambda: "archive" not in app.jobs, "the archive of the conversation")
        await settle(pilot, seconds=30)
        assert vault_rows(talk) == TALK

        reader = app.query_one(ReaderPane)
        reader.focus()
        await settle(pilot)
        assert reader.in_conversation
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        shown = text(app)
        assert f"Remove {TALK} messages of this conversation from your vault?" in shown
        assert "Garden plans for the spring" in shown
        assert f"Their {TALK} files go to the vault bin" in shown
        assert "Nothing changes on the server." in shown
        await pilot.press("escape")
        await settle(pilot)
        assert bin_entries(talk) == [] and vault_rows(talk) == TALK

        messages.focus()
        await settle(pilot)
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        assert f"Remove {TALK} messages of this conversation from your vault?" in text(app)
        await pilot.press("enter")
        await until(
            pilot,
            lambda: "remove" not in app.jobs and len(bin_entries(talk)) == TALK,
            "the removal of the conversation",
        )
        await settle(pilot, seconds=30)
        assert any(note.startswith(f"Removed {TALK} messages from") for note in notes(app))
        assert not isinstance(app.screen, ConfirmLastCopy)  # The server has every one.
    assert vault_rows(talk) == 0
    # Maildir/work/<folder>/cur/<name>: Sent's messages of it went too.
    assert {entry.path.split("/")[2] for entry in bin_entries(talk)} == {"INBOX", "Sent"}


# --- The job, run on its own ------------------------------------------------------------------


def plans_of(demo: DemoMailbox, keys: list[tuple[int, int]]) -> dict[tuple[int, int], RemovalPlan]:
    """What removing some rows' messages together takes, read as the question reads it."""
    vault = open_vault(demo.vault_root)
    with (
        closing(connect_database(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache,
        attach_vault(cache, vault),
    ):
        found = plan_removals(cache, keys, vault.root)
    plans = {key: plan for key, plan in found.items() if plan is not None}
    assert len(plans) == len(found)
    return plans


def removals(
    plans: dict[tuple[int, int], RemovalPlan], *, passed_over: int = 0, bin_key: str = "g b"
) -> Removals:
    """A removal of several messages said yes to, as the questions read it."""
    return Removals(tuple(plans.items()), passed_over, 30, (("work", "Work"),), bin_key=bin_key)


def run(
    demo: DemoMailbox, removal: removing.Removal | Removals, *, job: Job | None = None
) -> list[tuple[str, str]]:
    """Run a removal's job on its own, as the app runs it on a thread worker.

    Returns:
        What it said, each with its severity.
    """
    recorder = Recorder()
    reporter = Reporter(recorder, job or Job("remove", "Removing from your vault"))  # type: ignore[arg-type]
    removing.remove(reporter, demo.backends, config_of(demo.backends), removal)
    return recorder.notes


def failing_at(call: int, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Make the vault bin's ``remove`` fail with an I/O error at one call, by number from 1,
    before it moves anything.

    Returns:
        The rows it was called for, a list that grows as it is.
    """
    called: list[int] = []
    real = vault_bin.remove

    def remove(vault: object, vault_db: object, row: int, **options: object) -> object:
        called.append(row)
        if len(called) == call:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real(vault, vault_db, row, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(vault_bin, "remove", remove)
    return called


def two_files(demo: DemoMailbox) -> tuple[int, RemovalPlan]:
    """A server row whose message a vault from before #90 holds in two files, and the server
    too.

    Returns:
        The row, and what removing its message takes.
    """
    rows = server_rows(demo)
    found = plans_of(demo, [(SERVER, row) for row in rows])
    row = next(row for row in rows if len(found[SERVER, row].files) == 1)
    (file,) = found[SERVER, row].files
    add_twin(demo, file.row)
    plan = plans_of(demo, [(SERVER, row)])[SERVER, row]
    assert len(plan.files) == 2 and plan.loss is Loss.NONE
    return row, plan


def server_rows(demo: DemoMailbox) -> list[int]:
    """The work account's present server rows."""
    with closing(connect_database(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        return [
            row
            for (row,) in cache.execute(
                "SELECT id FROM server_messages WHERE account = 'work' AND present = 1 ORDER BY id"
            )
        ]


def one_of(row: int, plan: RemovalPlan) -> removing.Removal:
    """A removal of one message said yes to, as the question read it."""
    shown = Row(
        kind=SERVER,
        id=row,
        internal_date=None,
        date=None,
        from_name="Ines Moreau",
        from_address="ines@example.com",
        subject="Lunch on Friday",
        unread=False,
        starred=False,
        attachment=False,
        state=MessageState(Place.IN_VAULT),
    )
    return removing.Removal(shown, plan, 30, "Work", bin_key="g b")


def test_a_removal_of_two_files_that_fails_at_the_second_names_both(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A message held in two files whose removal fails at the second, by an injected I/O error:
    the first stays in the vault bin, and the note names it with its entry's id, and the second
    with why (acceptance criterion 4)."""
    row, plan = two_files(demo_mailbox)
    first, second = plan.files
    failing_at(2, monkeypatch)

    ((said, severity),) = run(demo_mailbox, one_of(row, plan))

    (entry,) = entries(demo_mailbox)
    assert (entry.state, entry.message_row) == (vault_bin.HELD, first.row)
    assert severity == "warning"
    assert said == (
        "Removed from your vault only in part: Lunch on Friday. In the vault bin: "
        f"{first.path}, as entry {entry.id}. Stopped at {second.path}: the vault can't be "
        f"changed: {os.strerror(errno.EIO)}. What went waits in the vault bin for 30 days; g b "
        f"shows the vault bin, and mail-archive bin restore {entry.id} puts it back."
    )
    assert not in_vault(demo_mailbox, first.row) and in_vault(demo_mailbox, second.row)


def test_a_file_whose_move_stopped_after_its_rename_is_said_to_have_left_the_vault(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An I/O error after the second file's rename, as its directories are flushed, leaves its
    move half done, with the file in the vault bin: the note says it left the vault, as which
    entry, and that the next vault bin operation, here ``R`` again, finishes its move."""
    row, plan = two_files(demo_mailbox)
    first, second = plan.files
    real = vault_bin.fsync_directory

    def flush(path: Path) -> None:
        # Fails from the first flush after the second file's rename, told by its leaving the
        # vault rather than by counting flushes: a move to the vault bin also flushes, before
        # its rename, the parent of each level of its directory found there already, as .bin/
        # once the first move made it (_make_flushed(), #215), so counts move.
        if not (demo_mailbox.vault_root / second.path).exists():
            input_output_error()
        real(path)

    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "fsync_directory", flush)
        ((said, severity),) = run(demo_mailbox, one_of(row, plan))

    done, cut = entries(demo_mailbox)
    assert (done.state, cut.state) == (vault_bin.HELD, vault_bin.MOVING)
    assert severity == "warning"
    assert f"In the vault bin: {first.path}, as entry {done.id}." in said
    assert said.endswith(
        f"Stopped at {second.path}: the vault can't be changed: {os.strerror(errno.EIO)}; it "
        f"left the vault for the vault bin, as entry {cut.id}, whose move the next vault bin "
        "operation finishes. What went waits in the vault bin for 30 days; g b shows the vault "
        f"bin, and mail-archive bin restore {done.id} puts it back."
    )
    # Asked again, R finishes the half-moved file, and says the message is removed (#147).
    now = plans_of(demo_mailbox, [(SERVER, row)])[SERVER, row]
    ((again, _),) = run(demo_mailbox, one_of(row, now))
    assert again.startswith("Removed from your vault: Lunch on Friday. Its removal had been cut")
    assert [each.state for each in entries(demo_mailbox)] == [vault_bin.HELD] * 2


def test_a_job_that_finishes_a_cut_short_move_and_then_stops_says_both(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A message held in two files whose first move an I/O error cut short after its rename;
    then the server's copies are found gone. A job confirmed before that finishes the first
    move, as every bin operation settles one first, but goes no further, since the second file
    is now the last copy, which no question said: its note says what it finished, and that
    nothing more was removed (#147, #129)."""
    row, plan = two_files(demo_mailbox)
    first, second = plan.files
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "fsync_directory", input_output_error)  # After the rename.
        assert run(demo_mailbox, one_of(row, plan)) == [
            (
                "Can't remove it from your vault: the vault can't be changed: "
                f"{os.strerror(errno.EIO)}",
                "error",
            )
        ]
    (cut,) = entries(demo_mailbox)
    assert (cut.state, cut.message_row) == (vault_bin.MOVING, first.row)
    with closing(open_vault(demo_mailbox.vault_root).open_db()) as vault_db:
        (message_id,) = vault_db.execute(
            "SELECT message_id FROM messages WHERE id = ?", (second.row,)
        ).fetchone()
    with closing(connect_database(demo_mailbox.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with transaction(cache):
            cache.execute(
                "UPDATE server_messages SET present = 0 WHERE account = 'work' AND message_id = ?",
                (message_id,),
            )

    assert run(demo_mailbox, one_of(row, plan)) == [
        (
            f"A removal that had been cut short was finished, as entry {cut.id} of the vault bin; "
            "nothing more was removed: what removing it takes changed since you were asked, as "
            "after a sync; ask again",
            "warning",
        )
    ]
    (finished,) = entries(demo_mailbox)
    assert (finished.id, finished.state) == (cut.id, vault_bin.HELD)
    assert in_vault(demo_mailbox, second.row)


def test_a_selection_whose_removal_fails_partway_names_what_it_removed_and_what_it_didnt(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three messages, the removal failing at the second's file: the first stays in the vault
    bin, named with its entry; the second is named with why, and the third as not tried."""
    rows = work_rows(demo_mailbox, Place.IN_VAULT)[:3]
    plans = plans_of(demo_mailbox, [(VAULT, row) for row in rows])
    one, two, three = (plan.files[0] for plan in plans.values())
    failing_at(2, monkeypatch)

    ((said, severity),) = run(demo_mailbox, removals(plans))

    (entry,) = entries(demo_mailbox)
    assert entry.message_row == one.row and severity == "warning"
    assert said == (
        f"Removed from your vault only in part: 1 of 3 files. In the vault bin: {one.path}, as "
        f"entry {entry.id}. Stopped at {two.path}: the vault can't be changed: "
        f"{os.strerror(errno.EIO)}. Not tried: {three.path}. What went waits in the vault bin "
        f"for 30 days; g b shows the vault bin, and mail-archive bin restore {entry.id} puts it "
        "back."
    )
    assert in_vault(demo_mailbox, two.row) and in_vault(demo_mailbox, three.row)


def test_a_selection_whose_first_file_fails_removes_nothing_and_says_which(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removal of several messages that fails at its first file removed nothing: the note
    says so, naming the file and why."""
    rows = work_rows(demo_mailbox, Place.IN_VAULT)[:2]
    plans = plans_of(demo_mailbox, [(VAULT, row) for row in rows])
    first = next(iter(plans.values())).files[0]
    failing_at(1, monkeypatch)

    assert run(demo_mailbox, removals(plans)) == [
        (
            f"Can't remove them from your vault: {first.path}: the vault can't be changed: "
            f"{os.strerror(errno.EIO)}; nothing was removed.",
            "error",
        )
    ]
    assert entries(demo_mailbox) == []


@pytest.mark.parametrize("after", ["its rename", "its record"])
def test_a_first_file_that_left_the_vault_before_its_move_failed_is_said_to_have(
    after: str, demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removal of two messages whose first file's move fails after its rename, as its
    directories are flushed, or after its entry is recorded, as the entry is read back: the
    file has left the vault, so the note doesn't say nothing was removed. It says where the file
    is, and that the other file wasn't tried (review of #300, Low)."""
    rows = work_rows(demo_mailbox, Place.IN_VAULT)[:2]
    plans = plans_of(demo_mailbox, [(VAULT, row) for row in rows])
    first = next(iter(plans.values())).files[0]
    if after == "its rename":
        monkeypatch.setattr(vault_bin, "fsync_directory", input_output_error)
        why = f"the vault can't be changed: {os.strerror(errno.EIO)}"
    else:
        reads = []
        real_read = vault_bin._read

        def read(vault_db: object, entry_id: int) -> object:
            reads.append(entry_id)
            if len(reads) == 2:  # The entry read back, once its move has ended.
                raise sqlite3.OperationalError("disk I/O error")
            return real_read(vault_db, entry_id)  # type: ignore[arg-type]

        monkeypatch.setattr(vault_bin, "_read", read)
        why = "a database can't be used: disk I/O error"

    ((said, severity),) = run(demo_mailbox, removals(plans))

    (entry,) = entries(demo_mailbox)
    assert not in_vault(demo_mailbox, first.row)
    assert not (demo_mailbox.vault_root / first.path).exists()
    assert (demo_mailbox.vault_root / entry.location).is_file()
    went = (
        f"it left the vault for the vault bin, as entry {entry.id}, whose move the next vault "
        "bin operation finishes"
        if after == "its rename"
        else f"it went to the vault bin all the same, as entry {entry.id}"
    )
    assert (said, severity) == (
        f"Can't remove them from your vault: {first.path}: {why}; {went}. The other file "
        "wasn't tried.",
        "error",
    )


def test_a_removal_asked_to_stop_starts_no_other_message(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job asked to stop, as ``ctrl+x`` and the app's exit ask, once the first message's file
    has gone: it starts no other, and its note names what went and what didn't."""
    rows = work_rows(demo_mailbox, Place.IN_VAULT)[:3]
    plans = plans_of(demo_mailbox, [(VAULT, row) for row in rows])
    one, two, three = (plan.files[0] for plan in plans.values())
    job = Job("remove", "Removing from your vault")
    real = vault_bin.remove

    def remove(vault: object, vault_db: object, row: int, **options: object) -> object:
        made = real(vault, vault_db, row, **options)  # type: ignore[arg-type]
        job.stop()
        return made

    monkeypatch.setattr(vault_bin, "remove", remove)

    ((said, severity),) = run(demo_mailbox, removals(plans, bin_key=""), job=job)

    (entry,) = entries(demo_mailbox)
    assert entry.message_row == one.row and severity == "warning"
    assert said == (
        "Removed from your vault only in part: 1 of 3 files, as the removal was stopped. In the "
        f"vault bin: {one.path}, as entry {entry.id}. Not tried: {two.path} and {three.path}. "
        f"What went waits in the vault bin for 30 days; mail-archive bin restore {entry.id} "
        "puts it back."
    )


def test_a_selection_whose_plan_changed_for_the_worse_removes_nothing(
    demo_mailbox: DemoMailbox,
) -> None:
    """Three messages asked about once, the server's copies of one then found gone, as a sync
    finds them: that one is now the last copy, which no question said, so the job removes
    nothing of the three and says to ask again (acceptance criterion 5)."""
    rows = work_rows(demo_mailbox, Place.IN_VAULT)[:3]
    plans = plans_of(demo_mailbox, [(VAULT, row) for row in rows])
    assert not removals(plans).asks_twice
    with closing(open_vault(demo_mailbox.vault_root).open_db()) as vault_db:
        (message_id,) = vault_db.execute(
            "SELECT message_id FROM messages WHERE id = ?", (rows[1],)
        ).fetchone()
    with closing(connect_database(demo_mailbox.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with transaction(cache):
            cache.execute(
                "UPDATE server_messages SET present = 0 WHERE account = 'work' AND message_id = ?",
                (message_id,),
            )
    assert plans_of(demo_mailbox, [(VAULT, rows[1])])[VAULT, rows[1]].asks_twice

    assert run(demo_mailbox, removals(plans)) == [
        (
            "Nothing was removed: for 1 of the 3 messages, what removing it takes changed since "
            "you were asked, as after a sync; ask again",
            "warning",
        )
    ]
    assert entries(demo_mailbox) == []
    assert all(in_vault(demo_mailbox, row) for row in rows)


def gone_from_server(demo: DemoMailbox, row: int) -> None:
    """Record in the header cache what a sync finds once another client has expunged a vault
    row's message: every server copy of it gone."""
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        (message_id,) = vault_db.execute(
            "SELECT message_id FROM messages WHERE id = ?", (row,)
        ).fetchone()
    with closing(connect_database(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with transaction(cache):
            cache.execute(
                "UPDATE server_messages SET present = 0 WHERE account = 'work' AND message_id = ?",
                (message_id,),
            )


def after_the_first_move(monkeypatch: pytest.MonkeyPatch, change: Callable[[], None]) -> list[int]:
    """Make something happen once the job's first file has moved, as a sync's write to the
    header cache, which takes no vault lock, can land while a removal runs.

    Returns:
        The ``messages`` rows the job moved, a list that grows as it moves them.
    """
    moved: list[int] = []
    real = vault_bin.remove

    def remove(vault: object, vault_db: object, row: int, **options: object) -> object:
        made = real(vault, vault_db, row, **options)  # type: ignore[arg-type]
        moved.append(row)
        if len(moved) == 1:
            change()
        return made

    monkeypatch.setattr(vault_bin, "remove", remove)
    return moved


@pytest.mark.parametrize("elsewhere", ["expunged", "moved to Trash"])
def test_a_message_whose_plan_changes_while_the_job_runs_stops_it_there(
    elsewhere: str, demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three messages asked about once. After the first file moves, a sync finds the third's
    server copy expunged, or moved to the server's Trash, by another client. Its plan, read
    again under the vault's lock just before its file moves, now takes what no question said, so
    the job stops there. The two before it stay in the vault bin, and its note says where it
    stopped and why (review of #300, High A)."""
    rows = trashable_rows(demo_mailbox)[:3]
    plans = plans_of(demo_mailbox, [(VAULT, row) for row in rows])
    one, two, three = (plan.files[0] for plan in plans.values())
    change = gone_from_server if elsewhere == "expunged" else moved_to_trash
    moved = after_the_first_move(monkeypatch, lambda: change(demo_mailbox, rows[2]))

    ((said, severity),) = run(demo_mailbox, removals(plans))

    assert moved == [one.row, two.row]
    first, second = entries(demo_mailbox)
    assert in_vault(demo_mailbox, three.row) and severity == "warning"
    assert said == (
        f"Removed from your vault only in part: 2 of 3 files. In the vault bin: {one.path}, as "
        f"entry {first.id}; {two.path}, as entry {second.id}. Stopped at {three.path}: what "
        "removing its message takes changed since you were asked, as after a sync; ask again for "
        "what wasn't removed. What went waits in the vault bin for 30 days; g b shows the vault "
        "bin, and mail-archive bin restore with an entry's id puts that file back."
    )


def test_twins_still_to_go_keep_nothing_when_the_job_reads_a_plan_again(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A message the server has, then a file and its twin, chosen together while their
    account's last sweep wasn't complete: each may be the last copy, which the second question
    said. Once the first message's file has moved, a complete sweep makes them the last copy.
    Read again before its file moves, with the twin still to go counted as leaving, the file is
    the last copy: a worse loss than was said yes to, so the job stops there. Counted as
    keeping it, the twin would let it go, and the job would stop only at the twin (review of
    #300, High A)."""
    first = work_rows(demo_mailbox, Place.IN_VAULT)[0]
    only = work_rows(demo_mailbox, Place.ONLY_COPY)[0]
    twin = add_twin(demo_mailbox, only)
    account_swept(demo_mailbox, swept=False)
    keys = [(VAULT, first), (VAULT, only), (VAULT, twin)]
    plans = plans_of(demo_mailbox, keys)
    assert [(plan.loss, plan.kept, plan.asks_twice) for plan in plans.values()] == [
        (Loss.NONE, False, False),
        (Loss.UNKNOWN, False, True),
        (Loss.UNKNOWN, False, True),
    ]
    moved = after_the_first_move(monkeypatch, lambda: account_swept(demo_mailbox, swept=True))

    ((said, severity),) = run(demo_mailbox, removals(plans))

    assert moved == [first]
    assert in_vault(demo_mailbox, only) and in_vault(demo_mailbox, twin)
    assert severity == "warning"
    assert said.startswith("Removed from your vault only in part: 1 of 3 files.")
    assert "what removing its message takes changed since you were asked" in said


def account_swept(demo: DemoMailbox, *, swept: bool) -> None:
    """Mark the work account's last sweep complete, or not, as a sync does: until one is,
    mail no sweep found reads as server copy unknown, never as only copy (D9)."""
    with closing(connect_database(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with transaction(cache):
            cache.execute("UPDATE accounts SET dirty = ? WHERE id = 'work'", (int(not swept),))


def test_a_selection_one_of_whose_server_copies_went_to_trash_asks_again_with_it_counted(
    demo_mailbox: DemoMailbox,
) -> None:
    """Of three messages asked about once, one's server copy goes to the server's Trash before
    the job: the job removes nothing (#220). Asked again, the question counts the one in Trash,
    and a yes to it removes all three."""
    rows = trashable_rows(demo_mailbox)[:3]
    keys = [(VAULT, row) for row in rows]
    plans = plans_of(demo_mailbox, keys)
    first = _many(removals(plans))
    assert "Nothing changes on the server." in first
    assert not any("Trash" in line for line in first)

    moved_to_trash(demo_mailbox, rows[0])
    assert [reason for reason, _ in run(demo_mailbox, removals(plans))] == [
        "Nothing was removed: for 1 of the 3 messages, what removing it takes changed since you "
        "were asked, as after a sync; ask again"
    ]
    assert entries(demo_mailbox) == []

    again = plans_of(demo_mailbox, keys)
    lines = _many(removals(again))
    assert (
        "1 of them has its only server copies in the server's Trash, which the server empties "
        "in time."
    ) in lines
    assert "Nothing changes on the server." not in lines
    ((said, severity),) = run(demo_mailbox, removals(again))
    assert severity == "information" and said.startswith("Removed 3 messages from your vault.")
    assert removed_rows(demo_mailbox) == set(rows)


def test_a_file_and_its_twin_removed_together_are_the_last_copy(
    demo_mailbox: DemoMailbox,
) -> None:
    """Two files of the same bytes, as a vault from before #90 may hold, each keep the other's
    message, so either alone takes one question; chosen together, neither keeps the other, and
    both are the last copy, which a second question names. A job confirmed on the questions
    each alone took removes nothing (D9)."""
    only = work_rows(demo_mailbox, Place.ONLY_COPY)[0]
    twin = add_twin(demo_mailbox, only)
    alone = {key: plans_of(demo_mailbox, [key])[key] for key in ((VAULT, only), (VAULT, twin))}
    assert [(plan.kept, plan.asks_twice) for plan in alone.values()] == [(True, False)] * 2
    together = plans_of(demo_mailbox, [(VAULT, only), (VAULT, twin)])
    assert [(plan.kept, plan.asks_twice) for plan in together.values()] == [(False, True)] * 2
    assert last_copies(removals(together))[0] == "2 of these 2 messages are the last copy."

    said = run(demo_mailbox, removals(alone))

    assert [severity for _, severity in said] == ["warning"]
    assert said[0][0].startswith("Nothing was removed: for 2 of the 2 messages, ")
    assert entries(demo_mailbox) == []
    assert in_vault(demo_mailbox, only) and in_vault(demo_mailbox, twin)
    ((removed, _),) = run(demo_mailbox, removals(together))
    assert removed.startswith("Removed 2 messages from your vault.")
    assert removed_rows(demo_mailbox) == {only, twin}


def test_a_file_two_chosen_messages_share_moves_once() -> None:
    """A file that holds two of the messages chosen, as a copy linked by its bytes (D2), is one
    file to the question, and moves once."""
    shared = VaultFile(7, "Maildir/work/INBOX/cur/1-7:2,S.eml", "ab" * 32, ("INBOX", "Receipts"))
    own = VaultFile(8, "Maildir/work/INBOX/cur/1-8:2,S.eml", "cd" * 32, ("INBOX",))
    removal = removals(
        {
            (SERVER, 1): RemovalPlan("work", (shared,)),
            (SERVER, 2): RemovalPlan("work", (shared, own)),
        }
    )

    assert removal.files == (shared, own)
    assert removal.folders == ("INBOX", "Receipts")
    lines = _many(removal)
    assert lines[0].startswith("Their 2 files go to the vault bin, where they wait 30 days")
    assert (
        "Your vault keeps these files for 2 folders, INBOX and Receipts: they leave your vault "
        "for all of them."
    ) in lines


# --- What the questions and notes say ---------------------------------------------------------


async def ask_about_five(pilot: Pilot[None]) -> None:
    """Select five of work's INBOX, two of them the last copy, and press ``R``."""
    app = pilot.app
    assert isinstance(app, MailArchiveApp)
    await settle(pilot)
    await open_in_sidebar(pilot, app, "work", "INBOX")
    await pilot.press("l")
    await choose(pilot, app, {Place.ONLY_COPY: 2, Place.IN_VAULT: 3})
    await pilot.press("R")
    await asked(pilot, app, ConfirmRemoval)


def test_the_question_for_a_selection(
    demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]
) -> None:
    """The one question for a selection of five, over the main screen: how many messages and
    files go, for how long, what the server keeps, and that two are the last copy."""
    assert snap_compare(app_on(demo_mailbox), terminal_size=SIZE, run_before=ask_about_five)


def test_the_last_copy_question_for_a_selection(
    demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]
) -> None:
    """The second question for that selection, which names its two last copies and why."""

    async def ask_twice(pilot: Pilot[None]) -> None:
        app = pilot.app
        assert isinstance(app, MailArchiveApp)
        await ask_about_five(pilot)
        await pilot.press("enter")
        await asked(pilot, app, ConfirmLastCopy)

    assert snap_compare(app_on(demo_mailbox), terminal_size=SIZE, run_before=ask_twice)


def question(app: MailArchiveApp) -> str:
    """What the question on top says, each of its parts as it was given to show, unwrapped."""
    return "\n".join(str(part.content) for part in app.screen.query(Static))


@pytest.mark.parametrize("bound", [True, False], ids=["g b", "none"])
async def test_the_question_names_the_key_that_shows_the_vault_bin(
    demo_mailbox: DemoMailbox, tmp_path: Path, bound: bool
) -> None:
    """The question, for one message and for a selection, names the key that shows the vault
    bin, as the note after the removal does; once ``[keys]`` gives that key to another action,
    which leaves the vault bin's action none, it names only mail-archive bin restore (#181)."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    if not bound:
        add_keys(demo, 'go_to_sent = "g b"')
    shows = "g b shows the vault bin, and " if bound else ""
    app = app_on(demo)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await open_in_sidebar(pilot, app, "work", "INBOX")
        await pilot.press("l")
        await to_row(
            pilot, app, lambda row: row.kind == SERVER and row.state.place is Place.IN_VAULT
        )
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        said = question(app)
        assert "Remove this message from your vault?" in said
        assert f"; until then, {shows}mail-archive bin restore puts it back." in said
        assert ("shows the vault bin" in said) is bound
        await pilot.press("escape")
        await settle(pilot)

        await choose(pilot, app, {Place.IN_VAULT: 2})
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        said = question(app)
        assert "Remove 2 messages from your vault?" in said
        assert f"; until then, {shows}mail-archive bin restore puts " in said
        assert ("shows the vault bin" in said) is bound


def plan(loss: Loss = Loss.NONE, *, in_trash: bool = False, kept: bool = False) -> RemovalPlan:
    """A plan of one file, of a loss."""
    file = VaultFile(1, "Maildir/work/INBOX/cur/1-1:2,S.eml", "ab" * 32, ("INBOX",))
    return RemovalPlan("work", (file,), loss, in_trash, kept)


def test_the_question_counts_what_each_message_loses() -> None:
    """One question for several messages counts those whose only server copies are in Trash,
    those another file keeps, and those that are, or may be, the last copy (#129, #220)."""
    lines = _many(
        removals(
            {
                (VAULT, 1): plan(Loss.LAST),
                (VAULT, 2): plan(Loss.UNKNOWN),
                (VAULT, 3): plan(Loss.LAST, kept=True),
                (VAULT, 4): plan(in_trash=True),
                (VAULT, 5): plan(),
            },
            passed_over=2,
        )
    )

    assert "2 other messages chosen aren't in your vault, so they are passed over." in lines
    assert (
        "1 of them has its only server copies in the server's Trash, which the server empties "
        "in time."
    ) in lines
    assert "Nothing changes on the server." not in lines
    assert (
        "Archives of their folders then skip those a server may still have, until you archive "
        "the messages themselves."
    ) in lines
    assert "For 1 of them, another file of your vault holds the same bytes, and stays." in lines
    assert lines[-1] == "1 of them is the last copy, and 1 may be, so you'll be asked again."


@pytest.mark.parametrize(
    "shape",
    [
        plan(),
        plan(Loss.LAST),
        plan(Loss.UNKNOWN),
        plan(Loss.RETIRED),
        plan(in_trash=True),
        plan(Loss.LAST, kept=True),
    ],
    ids=["a server copy", "last", "unknown", "retired", "in Trash", "kept by a twin"],
)
def test_one_message_chosen_is_said_as_one_message_is(shape: RemovalPlan) -> None:
    """A selection or a conversation of one message in the vault says what the question about
    one message says, line for line."""
    alone = ConfirmRemoval(one_of(1, shape))._what_happens().plain.split("\n")

    assert _many(removals({(VAULT, 1): shape})) == alone


def test_the_second_question_counts_the_last_copies_by_why() -> None:
    """The second question counts the last copies and those that may be, a line for each why;
    for one message, it says what one message's says."""
    headline, reasons = last_copies(
        removals(
            {
                (VAULT, 1): plan(Loss.LAST),
                (VAULT, 2): plan(Loss.LAST),
                (VAULT, 3): plan(Loss.UNKNOWN),
                (VAULT, 4): plan(Loss.RETIRED),
                (VAULT, 5): plan(),
            }
        )
    )
    assert headline == "2 of these 5 messages are the last copy, and 2 may be."
    assert reasons == [
        "2 are the last copy: no server has them, as the last complete sync of Work found them "
        "in no folder.",
        "1 may be: whether the server still has it isn't known, as until a sync has gone "
        "through every folder of Work.",
        "1 may be: Work is retired, so the server isn't checked, and the server copy the last "
        "sync saw may be gone.",
    ]
    assert last_copies(removals({(VAULT, 1): plan(Loss.LAST)})) == (
        "This is the last copy of this message.",
        ["No server has it: the last complete sync of Work found it in no folder."],
    )


def test_what_several_messages_with_nothing_in_the_vault_say() -> None:
    """Messages none of which is in the vault ask nothing, and say why: one as one message
    does, several by their count, and those gone from the list as gone."""
    empty = RemovalPlan("work", ())

    def said(*plans: RemovalPlan | None) -> str | None:
        found = {(SERVER, number): each for number, each in enumerate(plans)}
        return removing.nothing_among(found, of="chosen")

    assert said(empty, plan()) is None
    assert said(empty) == "Nothing to remove: it isn't in your vault."
    assert said(None) == "Nothing to remove: it's gone from the list since it was read."
    assert said(empty, None, empty) == (
        "Nothing to remove: none of the 3 messages chosen is in your vault."
    )
    assert said(None, None) == "Nothing to remove: they're gone from the list since it was read."


@pytest.mark.parametrize(
    ("ids", "said"),
    [
        ([12], "12"),
        ([12, 13], "12 and 13"),
        ([16, 12, 14, 13, 15], "12 to 16"),
        ([3, 5, 7], "3, 5 and 7"),
        ([1, 2, 3, 5, 8, 9], "1 to 3, 5, 8 and 9"),
    ],
)
def test_entry_ids_are_named_in_runs(ids: list[int], said: str) -> None:
    """A note names its entries' ids in order, three or more in a row as a range."""
    assert removing._ids(ids) == said


def test_many_files_removed_are_named_up_to_five_then_counted(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removal of seven messages that fails at the last names five of the files removed, then
    how many more, with their entries."""
    rows = work_rows(demo_mailbox, Place.IN_VAULT)[:7]
    plans = plans_of(demo_mailbox, [(VAULT, row) for row in rows])
    failing_at(7, monkeypatch)

    ((said, _),) = run(demo_mailbox, removals(plans))

    made = entries(demo_mailbox)
    assert len(made) == 6
    assert said.startswith("Removed from your vault only in part: 6 of 7 files. In the vault bin:")
    assert f"; and 1 more, as entries {made[-1].id}. Stopped at " in said
    assert said.count(", as entry ") == 5


# --- Pilot, beyond the questions --------------------------------------------------------------


async def test_r_in_the_thread_view_of_one_message_in_the_vault_counts_the_rest(
    talk: Backends,
) -> None:
    """A conversation of which the vault holds one message: ``R`` asks about that one, and
    counts the others, which it passes over."""
    app = app_of(talk)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot, seconds=30)
        messages = app.query_one(MessageList)
        assert messages.expand_conversation()
        await settle(pilot)
        messages.move_to(messages.cursor + 1)  # Its first message, on a row of its own.
        await settle(pilot)
        member = messages.current
        assert member is not None and member.messages == 1
        await pilot.press("e")
        await until(pilot, lambda: "archive" not in app.jobs, "the archive of one message")
        await settle(pilot, seconds=30)  # The list read again, as after every job.
        assert vault_rows(talk) == 1
        messages.collapse_conversation()  # If the list's reading left it open.
        await settle(pilot)
        assert messages.rows == 1  # INBOX shows the conversation alone.
        messages.move_to(0)
        await settle(pilot, seconds=30)
        reader = app.query_one(ReaderPane)
        reader.focus()
        await settle(pilot)
        assert reader.in_conversation, (reader.row, messages.current)
        before = len(notes(app))
        await pilot.press("R")
        await until(
            pilot,
            lambda: isinstance(app.screen, ConfirmRemoval) or len(notes(app)) > before,
            "R's question",
        )
        assert isinstance(app.screen, ConfirmRemoval), notes(app)[before:]
        await settle(pilot)
        shown = text(app)
        assert "Remove 1 message of this conversation from your vault?" in shown
        assert f"{TALK - 1} other messages of this conversation aren't in your vault" in shown
        assert "Its file goes to the vault bin" in shown
        await pilot.press("enter")
        await until(
            pilot,
            lambda: "remove" not in app.jobs and len(bin_entries(talk)) == 1,
            "the removal of the one",
        )
    assert vault_rows(talk) == 0


# --- What stays selected ----------------------------------------------------------------------


def newest_row(demo: DemoMailbox) -> int:
    """The id of vault.db's newest ``messages`` row, which the next archive's first row takes
    again once that row is gone: vault.db's ids aren't AUTOINCREMENT."""
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        return vault_db.execute("SELECT max(id) FROM messages").fetchone()[0]


def message_id_of(demo: DemoMailbox, row: int) -> str | None:
    """A vault row's Message-ID."""
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        found = vault_db.execute("SELECT message_id FROM messages WHERE id = ?", (row,)).fetchone()
    return found[0] if found is not None else None


async def test_a_message_removed_on_its_own_is_no_longer_selected(
    demo_mailbox: DemoMailbox,
) -> None:
    """The newest archived copy and another, selected in the Vault scope; then the newest
    removed on its own, with R in the reader. Once its removal starts it is no longer selected.
    An archive of the folder then gives its vault row's id to another message, and R on the
    selection takes the other copy alone, never that message (review of #300, High B)."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await open_in_sidebar(pilot, app, "work", "INBOX")
        await pilot.press("l")
        messages = app.query_one(MessageList)
        top = newest_row(demo_mailbox)
        await to_row(pilot, app, lambda row: row.state.place is Place.SERVER_ONLY)
        await pilot.press("e")  # Its copy becomes vault.db's newest row.
        await until(pilot, lambda: "archive" not in app.jobs, "the archive of one message")
        await settle(pilot)
        newest = newest_row(demo_mailbox)
        assert newest == top + 1
        await to_scope(pilot, app, Scope.VAULT)
        other = await to_row(
            pilot, app, lambda row: row.id != newest and row.state.place is Place.IN_VAULT
        )
        await pilot.press("x")
        await to_row(pilot, app, lambda row: (row.kind, row.id) == (VAULT, newest))
        await pilot.press("x")
        assert messages.selected == {(VAULT, newest), (VAULT, other.id)}

        app.query_one(ReaderPane).focus()
        await settle(pilot)
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        assert "Remove this message from your vault?" in text(app)
        await pilot.press("enter")
        await until(
            pilot,
            lambda: "remove" not in app.jobs and len(entries(demo_mailbox)) == 1,
            "the removal of the newest on its own",
        )
        await settle(pilot)
        assert messages.selected == {(VAULT, other.id)}

        app.query_one(Sidebar).focus()
        await settle(pilot)
        await pilot.press("e")  # The folder: the first message it saves takes the newest's id.
        await until(pilot, lambda: "archive" not in app.jobs, "the archive of the folder")
        await settle(pilot)
        assert message_id_of(demo_mailbox, newest) is not None  # Given again.
        assert messages.selected == {(VAULT, other.id)}

        messages.focus()
        await settle(pilot)
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        assert "Remove 1 message from your vault?" in text(app)
        await pilot.press("enter")
        await until(
            pilot,
            lambda: "remove" not in app.jobs and len(entries(demo_mailbox)) == 2,
            "the removal of the selection",
        )
    assert newest in {entry.message_row for entry in entries(demo_mailbox)}
    assert message_id_of(demo_mailbox, newest) is not None  # The message given its id stays.
    assert not in_vault(demo_mailbox, other.id)


async def test_the_list_read_again_drops_selected_rows_that_are_gone(
    demo_mailbox: DemoMailbox,
) -> None:
    """Two copies selected in the Vault scope, one of which another command then removes from
    the vault: once the list reads the folder again, as after a job or another process's write,
    that one is no longer selected, and the other still is (review of #300, High B)."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await open_in_sidebar(pilot, app, "work", "INBOX")
        await pilot.press("l")
        await to_scope(pilot, app, Scope.VAULT)
        gone, kept = await choose(pilot, app, {Place.IN_VAULT: 2})
        messages = app.query_one(MessageList)
        assert messages.selected == {(VAULT, gone.id), (VAULT, kept.id)}
        removed_elsewhere(demo_mailbox, gone.id)

        app.refresh_mail()
        await settle(pilot)

        assert messages.selected == {(VAULT, kept.id)}
        assert app.query_one(StatusBar).selected == 1


async def test_a_search_read_again_drops_selected_rows_it_no_longer_lists(
    demo_mailbox: DemoMailbox,
) -> None:
    """Rows given whole, as a search's, read again with the selection kept: a selected message
    the rows no longer hold is no longer selected (review of #300, High B)."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await open_in_sidebar(pilot, app, "work", "INBOX")
        await pilot.press("l")
        gone, kept = await choose(pilot, app, {Place.IN_VAULT: 2})
        messages = app.query_one(MessageList)

        messages.show_rows([kept], keep=True)
        await settle(pilot)

        assert messages.selected == {(kept.kind, kept.id)}
