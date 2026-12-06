"""Remove from vault in the TUI (#33): ``R`` asks first, and twice for the last copy, then moves
the message's files to the vault bin as a job; and the app purges the bin as it starts."""

import errno
import os
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from textual.pilot import Pilot

from mail_archive.config import remove_account
from mail_archive.core import bin as vault_bin
from mail_archive.core.db import CACHE, CACHE_FILE, transaction
from mail_archive.core.db import connect as connect_database
from mail_archive.core.listing import SERVER, VAULT, Row, Scope
from mail_archive.core.removal import Loss, RemovalPlan, VaultFile, plan_removal
from mail_archive.core.state import (
    VAULT_SCHEMA,
    Detail,
    MessageState,
    Place,
    attach_vault,
    server_row_states,
    vault_row_states,
)
from mail_archive.core.sync import LOCK_DIR
from mail_archive.core.vault import BIN, MAILDIR, open_vault, vault_lock
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import removing
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.removing import Removal, last_copy
from mail_archive.tui.screens.removal import ConfirmLastCopy, ConfirmRemoval
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.work import Job, Reporter
from tests.core.test_bin import Crash, crash, fail
from tests.core.test_removal import rewrite, twin_of
from tests.tui.helpers import SIZE, app_on, config_of, screen_text, settle
from tests.tui.test_actions import Recorder, notes, until
from tests.tui.test_retired import open_in_sidebar


def entries(demo: DemoMailbox) -> list[vault_bin.Entry]:
    """What the demo's vault bin holds."""
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        return vault_bin.entries(vault_db)


def vault_file_count(demo: DemoMailbox) -> int:
    """How many rows the demo's vault.db records."""
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        return vault_db.execute("SELECT count(*) FROM messages").fetchone()[0]


async def to_scope(pilot: Pilot[None], app: MailArchiveApp, scope: Scope) -> None:
    """Switch the list to a scope with ``z``."""
    for _ in range(3):
        if app.scope is scope:
            return
        await pilot.press("z")
        await settle(pilot)
    assert app.scope is scope


async def to_row(pilot: Pilot[None], app: MailArchiveApp, wanted: Callable[[Row], bool]) -> Row:
    """Move the list's cursor to the first row of one message a test wants, and wait for the
    reader to show it."""
    messages = app.query_one(MessageList)
    for index in range(messages.rows):
        messages.move_to(index)
        await settle(pilot)
        row = messages.current
        if row is not None and row.messages == 1 and wanted(row):
            return row
    raise AssertionError("the list has no such row of one message")


def text(app: MailArchiveApp) -> str:
    """What the screen shows, as one string."""
    return "\n".join(screen_text(app))


async def asked(pilot: Pilot[None], app: MailArchiveApp, kind: type) -> None:
    """Wait for a question to show, and to be drawn, after which its Enter says yes."""
    await until(pilot, lambda: isinstance(app.screen, kind), kind.__name__)
    await settle(pilot)


async def test_a_copy_the_server_has_too_is_removed_after_one_question(
    demo_mailbox: DemoMailbox,
) -> None:
    """``R`` on a server row in your vault asks once, saying nothing changes on the server;
    ``Enter`` moves its file to the vault bin as a job, and the row then reads server only."""
    app = app_on(demo_mailbox)
    before = vault_file_count(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        row = await to_row(
            pilot, app, lambda row: row.kind == SERVER and row.state.place is Place.IN_VAULT
        )
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        shown = text(app)
        assert "Remove this message from your vault?" in shown
        assert "Nothing changes on the server." in shown
        assert (  # The archive leaves it alone from then on (#124).
            "Archives of its folders then skip it, until you archive the message itself." in shown
        )
        await pilot.press("enter")
        await until(pilot, lambda: "remove" not in app.jobs, "the removal")
        await settle(pilot)
        assert not isinstance(app.screen, ConfirmRemoval | ConfirmLastCopy)
        assert any(note.startswith("Removed from your vault: ") for note in notes(app))
        current = app.query_one(MessageList).current
        assert current is not None and current.id == row.id
        assert current.state.place is Place.SERVER_ONLY
    (entry,) = entries(demo_mailbox)
    assert entry.reason is vault_bin.Reason.REMOVED
    assert (demo_mailbox.vault_root / entry.location).is_file()
    assert vault_file_count(demo_mailbox) == before - 1


async def test_the_last_copy_takes_a_second_question_that_names_it(
    demo_mailbox: DemoMailbox,
) -> None:
    """``R`` on only-copy mail says it will ask again; the second question names it the last
    copy, and ``Esc`` there keeps it. Asked again, ``Enter`` twice removes it (acceptance
    criterion 3)."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_scope(pilot, app, Scope.VAULT)
        await to_row(pilot, app, lambda row: row.state.place is Place.ONLY_COPY)
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        assert "you'll be asked again" in text(app)
        await pilot.press("enter")
        await asked(pilot, app, ConfirmLastCopy)
        shown = text(app)
        assert "This is the last copy of this message." in shown
        assert "found it in no folder" in shown
        assert "Remove the last copy?" in shown
        await pilot.press("escape")
        await settle(pilot)
        assert not isinstance(app.screen, ConfirmRemoval | ConfirmLastCopy)
        assert entries(demo_mailbox) == []

        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        await pilot.press("enter")
        await asked(pilot, app, ConfirmLastCopy)
        await pilot.press("enter")
        await until(pilot, lambda: "remove" not in app.jobs and bool(entries(demo_mailbox)), "it")
        await settle(pilot)
    (entry,) = entries(demo_mailbox)
    assert entry.message is not None


async def test_escape_at_the_first_question_keeps_the_message(demo_mailbox: DemoMailbox) -> None:
    """``Esc`` says no: nothing moves, and no job starts."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_scope(pilot, app, Scope.VAULT)
        await to_row(pilot, app, lambda row: row.kind == VAULT)
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        await pilot.press("escape")
        await settle(pilot)
        assert "remove" not in app.jobs
    assert entries(demo_mailbox) == []


async def test_server_only_mail_has_nothing_to_remove(demo_mailbox: DemoMailbox) -> None:
    """``R`` on mail that isn't in the vault says so, and asks nothing."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_row(pilot, app, lambda row: row.state.place is Place.SERVER_ONLY)
        await pilot.press("R")
        await settle(pilot)
        assert notes(app)[-1] == "Nothing to remove: it isn't in your vault."
        assert not isinstance(app.screen, ConfirmRemoval)


async def test_a_retired_accounts_copy_may_be_the_last(demo_mailbox: DemoMailbox) -> None:
    """A retired account's server copies are as its last sync saw them (#92): one that shows in
    your vault may be the last copy all the same, and the second question says why."""
    backends = demo_mailbox.backends
    remove_account(
        "work",
        backends.config_path,
        lock_dir=backends.data_dir / LOCK_DIR,
        default_vault=backends.default_vault,
        required=True,
    )
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await open_in_sidebar(pilot, app, "work", "INBOX")
        await pilot.press("l")
        await to_row(pilot, app, lambda row: row.state.place is Place.IN_VAULT)
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        await pilot.press("enter")
        await asked(pilot, app, ConfirmLastCopy)
        shown = text(app)
        assert "This may be the last copy of this message." in shown
        assert "is retired, so its server isn't checked" in shown
        await pilot.press("escape")
        await settle(pilot)
    assert entries(demo_mailbox) == []


def removal(*folders: str, files: int = 1, loss: Loss = Loss.NONE) -> Removal:
    """A removal to ask about, of a message whose files hold it for some folders."""
    row = Row(
        kind=VAULT,
        id=1,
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
    held = tuple(
        VaultFile(number, f"Maildir/work/INBOX/cur/1-{number}:2,.eml", "ab" * 32, folders)
        for number in range(1, files + 1)
    )
    return Removal(row, RemovalPlan("work", held, loss), 30, "Work")


def test_the_question_says_how_many_folders_a_file_holds() -> None:
    """A file that holds the message for several folders leaves the vault for all of them, and
    the question says how many (D2), naming at most five."""
    one = ConfirmRemoval(removal("INBOX"))._what_happens().plain
    three = ConfirmRemoval(removal("INBOX", "Archive", "Receipts"))._what_happens().plain
    many = ConfirmRemoval(removal(*(f"F{n}" for n in range(7)), files=2))._what_happens().plain

    assert "Your vault keeps" not in one and "Nothing changes on the server." in one
    assert "Your vault keeps this file for 3 folders, INBOX, Archive and Receipts: it leaves " in (
        three
    )
    assert "Its 2 files go to the vault bin, where they wait 30 days" in many
    assert "these files for 7 folders, F0, F1, F2, F3, F4 and 2 more:" in many


def test_the_question_says_that_archives_of_its_folders_skip_it() -> None:
    """The question says that archives of its folders skip the message from then on, until it
    is archived by hand (#124); for the last copy, which no server has, it doesn't, since no
    archive could take it anyway."""
    kept = ConfirmRemoval(removal("INBOX"))._what_happens().plain
    unknown = ConfirmRemoval(removal("INBOX", loss=Loss.UNKNOWN))._what_happens().plain
    last = ConfirmRemoval(removal("INBOX", loss=Loss.LAST))._what_happens().plain

    skipped = "Archives of its folders then skip it, until you archive the message itself."
    assert skipped in kept
    assert skipped in unknown
    assert "skip it" not in last


def test_the_second_question_says_why_it_may_be_the_last_copy() -> None:
    """Only copy is the last copy; unknown and retired may be, each with its reason."""
    assert (
        last_copy(removal("INBOX", loss=Loss.LAST))[0] == "This is the last copy of this message."
    )
    unknown = last_copy(removal("INBOX", loss=Loss.UNKNOWN))
    retired = last_copy(removal("INBOX", loss=Loss.RETIRED))
    assert unknown[0] == retired[0] == "This may be the last copy of this message."
    assert "isn't known, as until a sync has gone through every folder of Work" in unknown[1]
    assert retired[1].startswith("Work is retired, so its server isn't checked")


async def test_the_app_purges_what_has_waited_as_it_starts(demo_mailbox: DemoMailbox) -> None:
    """An entry removed longer ago than ``bin_retention_days`` is purged once the app has
    started, which says so; a younger one stays."""
    vault = open_vault(demo_mailbox.vault_root)
    with closing(vault.open_db()) as vault_db:
        old, young = (
            row for (row,) in vault_db.execute("SELECT id FROM messages ORDER BY id LIMIT 2")
        )
        now = datetime.now(UTC)
        vault_bin.remove(vault, vault_db, old, now=now - timedelta(days=31))
        kept = vault_bin.remove(vault, vault_db, young, now=now - timedelta(days=29))
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await until(pilot, lambda: len(entries(demo_mailbox)) == 1, "the purge")
        await until(
            pilot,
            lambda: any(note.startswith("Purged 1 file from the vault bin") for note in notes(app)),
            "its note",
        )
    assert entries(demo_mailbox) == [kept]


async def test_the_purge_waits_for_the_next_start_while_the_vault_is_in_use(
    demo_mailbox: DemoMailbox,
) -> None:
    """Another command holding the vault's lock puts the purge off, without a word."""
    vault = open_vault(demo_mailbox.vault_root)
    with closing(vault.open_db()) as vault_db:
        (row,) = vault_db.execute("SELECT id FROM messages ORDER BY id LIMIT 1").fetchone()
        vault_bin.remove(vault, vault_db, row, now=datetime.now(UTC) - timedelta(days=60))
    app = app_on(demo_mailbox)
    with vault_lock(demo_mailbox.backends.data_dir / LOCK_DIR, vault):
        async with app.run_test(size=SIZE, notifications=True) as pilot:
            await settle(pilot)  # The purge's worker included.
            assert not any("vault bin" in note for note in notes(app))
    assert len(entries(demo_mailbox)) == 1
    assert (demo_mailbox.vault_root / BIN).is_dir()


async def test_an_archive_of_its_folder_skips_a_message_removed_from_the_vault(
    demo_mailbox: DemoMailbox,
) -> None:
    """``R`` on a copy the server still has, then ``e`` on its folder: the archive writes no
    file for it and says it skipped one, until ``e`` on the message itself saves it again
    (#124)."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await open_in_sidebar(pilot, app, "work", "INBOX")
        await pilot.press("e")  # Archive the folder first, so only the removal is left to do.
        await until(pilot, lambda: "archive" not in app.jobs, "the folder's archive")
        await settle(pilot)
        await pilot.press("l")
        await to_row(
            pilot, app, lambda row: row.kind == SERVER and row.state.place is Place.IN_VAULT
        )
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        await pilot.press("enter")
        await until(pilot, lambda: "remove" not in app.jobs, "the removal")
        await settle(pilot)
        files = vault_file_count(demo_mailbox)

        await pilot.press("h")
        await pilot.press("e")
        await until(pilot, lambda: "archive" not in app.jobs, "the archive that skips it")
        await settle(pilot)

        assert any("Skipped 1 message you removed from your vault" in note for note in notes(app))
        assert vault_file_count(demo_mailbox) == files
        await pilot.press("l")
        await to_row(
            pilot, app, lambda row: row.kind == SERVER and row.state.place is Place.SERVER_ONLY
        )
        await pilot.press("e")  # By hand, on the message itself: it comes back.
        await until(pilot, lambda: "archive" not in app.jobs, "the archive by hand")
        await settle(pilot)
        assert any(note.startswith("Archived 1 message from ") for note in notes(app))
    assert vault_file_count(demo_mailbox) == files + 1


def test_the_removals_question(
    demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]
) -> None:
    """The first question, over the main screen, for a copy the server has too: where the file
    goes, that nothing changes on the server, and that archives of its folders skip it from
    then on (#124)."""

    async def ask(pilot: Pilot[None]) -> None:
        app = pilot.app
        assert isinstance(app, MailArchiveApp)
        await settle(pilot)
        await to_row(
            pilot, app, lambda row: row.kind == SERVER and row.state.place is Place.IN_VAULT
        )
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)

    assert snap_compare(app_on(demo_mailbox), terminal_size=SIZE, run_before=ask)


def test_the_last_copys_question(
    demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]
) -> None:
    """The second question, over the main screen, for only-copy mail."""

    async def ask_twice(pilot: Pilot[None]) -> None:
        app = pilot.app
        assert isinstance(app, MailArchiveApp)
        await settle(pilot)
        await to_scope(pilot, app, Scope.VAULT)
        await to_row(pilot, app, lambda row: row.state.place is Place.ONLY_COPY)
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        await pilot.press("enter")
        await asked(pilot, app, ConfirmLastCopy)

    assert snap_compare(app_on(demo_mailbox), terminal_size=SIZE, run_before=ask_twice)


# --- The job's check, under the vault's lock --------------------------------------------------

#: What a removal whose plan changed for the worse since its question says.
CHANGED = (
    "Nothing was removed: what removing it takes changed since you were asked, as after a sync; "
    "ask again"
)


def input_output_error(*args: object, **options: object) -> None:
    """Fail as a disk that can't be written does."""
    raise OSError(errno.EIO, os.strerror(errno.EIO))


def work_rows(demo: DemoMailbox, place: Place) -> list[int]:
    """The work account's vault rows in a state, with no detail."""
    vault = open_vault(demo.vault_root)
    with (
        closing(connect_database(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache,
        attach_vault(cache, vault),
    ):
        ids = [
            row
            for (row,) in cache.execute(
                f"SELECT id FROM {VAULT_SCHEMA}.messages WHERE account = 'work' ORDER BY id"  # noqa: S608
            )
        ]
        states = vault_row_states(cache, ids)
    return [row for row in ids if (states[row].place, states[row].detail) == (place, Detail.NONE)]


def plan_of(demo: DemoMailbox, kind: int, row: int) -> RemovalPlan:
    """What removing a row's message takes, read as the question reads it."""
    vault = open_vault(demo.vault_root)
    with (
        closing(connect_database(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache,
        attach_vault(cache, vault),
    ):
        plan = plan_removal(cache, kind, row, vault.root)
    assert plan is not None
    return plan


def add_twin(demo: DemoMailbox, row: int) -> int:
    """Give a vault row's file a twin of the same bytes, with a row of its own (#90).

    Returns:
        The twin's row.
    """
    made, _ = twin_of(open_vault(demo.vault_root), row)
    return made


def in_vault(demo: DemoMailbox, row: int) -> bool:
    """Whether vault.db records a row, with its file in the vault."""
    vault = open_vault(demo.vault_root)
    with closing(vault.open_db()) as vault_db:
        found = vault_db.execute(
            "SELECT m.account, f.path, m.file_name FROM messages m "
            "JOIN folders f ON f.id = m.folder_id WHERE m.id = ?",
            (row,),
        ).fetchone()
    if found is None:
        return False
    account, path, name = found
    return (vault.root / MAILDIR / account / path / "cur" / name).is_file()


def confirmed(kind: int, row: int, plan: RemovalPlan) -> Removal:
    """A removal said yes to, of a row, as the question read it."""
    shown = Row(
        kind=kind,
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
    return Removal(shown, plan, 30, "Work", bin_key="g b")


def run_removal(demo: DemoMailbox, removal: Removal) -> list[tuple[str, str]]:
    """Run a removal's job on its own, as the app runs it on a thread worker.

    Returns:
        What it said, each with its severity.
    """
    recorder = Recorder()
    reporter = Reporter(recorder, Job("remove", "Removing from your vault"))  # type: ignore[arg-type]
    removing.remove(reporter, demo.backends, config_of(demo.backends), removal)
    return recorder.notes


@pytest.mark.parametrize("stop", ["killed", "EIO"])
def test_a_twin_whose_removal_stopped_short_keeps_nothing(
    stop: str, demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two files of the same bytes, as a vault from before #90 may hold, keep each other's
    message, so removing either asks once. Once the twin's removal stops with its file in the
    bin and its row still in vault.db, killed or by an I/O error, the twin keeps nothing: the
    question about the other names it the last copy, and a job a question read before then
    confirmed removes nothing, though it finishes the twin's removal (D9)."""
    only = work_rows(demo_mailbox, Place.ONLY_COPY)[0]
    twin = add_twin(demo_mailbox, only)
    asked_before = plan_of(demo_mailbox, VAULT, only)
    assert (asked_before.loss, asked_before.kept, asked_before.asks_twice) == (
        Loss.LAST,
        True,
        False,
    )
    of_the_twin = confirmed(VAULT, twin, plan_of(demo_mailbox, VAULT, twin))
    with monkeypatch.context() as patch:
        if stop == "killed":
            patch.setattr(vault_bin, "_end_put", crash)
            with pytest.raises(Crash):
                run_removal(demo_mailbox, of_the_twin)
        else:
            patch.setattr(vault_bin, "fsync_directory", input_output_error)
            assert run_removal(demo_mailbox, of_the_twin) == [
                (
                    "Can't remove it from your vault: the vault can't be changed: "
                    f"{os.strerror(errno.EIO)}",
                    "error",
                )
            ]
    (cut,) = entries(demo_mailbox)
    assert (cut.state, cut.message_row) == (vault_bin.MOVING, twin)

    asked_after = plan_of(demo_mailbox, VAULT, only)
    assert (asked_after.loss, asked_after.kept, asked_after.asks_twice) == (
        Loss.LAST,
        False,
        True,
    )

    assert run_removal(demo_mailbox, confirmed(VAULT, only, asked_before)) == [(CHANGED, "warning")]
    (finished,) = entries(demo_mailbox)
    assert (finished.state, finished.message_row) == (vault_bin.HELD, twin)
    assert in_vault(demo_mailbox, only)

    said = run_removal(demo_mailbox, confirmed(VAULT, only, asked_after))
    assert [severity for _, severity in said] == ["information"]
    assert said[0][0].startswith("Removed from your vault: Lunch on Friday.")
    assert [entry.message_row for entry in entries(demo_mailbox)] == [twin, only]


def test_a_removal_of_two_files_names_a_restore_that_works_as_written(
    demo_mailbox: DemoMailbox,
) -> None:
    """A server row whose message a vault from before #90 holds in two files takes both; the
    note names both entries, and a command that puts the message back as written."""
    vault = open_vault(demo_mailbox.vault_root)
    with (
        closing(connect_database(demo_mailbox.backends.data_dir / CACHE_FILE, CACHE)) as cache,
        attach_vault(cache, vault),
    ):
        ids = [
            row
            for (row,) in cache.execute(
                "SELECT id FROM server_messages WHERE account = 'work' AND present = 1 ORDER BY id"
            )
        ]
        states = server_row_states(cache, ids)
    row = next(row for row in ids if states[row].place is Place.IN_VAULT)
    (file,) = plan_of(demo_mailbox, SERVER, row).files
    add_twin(demo_mailbox, file.row)
    plan = plan_of(demo_mailbox, SERVER, row)
    assert len(plan.files) == 2

    ((said, severity),) = run_removal(demo_mailbox, confirmed(SERVER, row, plan))

    first, second = entries(demo_mailbox)
    assert severity == "information"
    assert said == (
        "Removed from your vault: Lunch on Friday. Its 2 files wait in the vault bin for 30 days, "
        f"as entries {first.id} and {second.id}; g b shows the vault bin, and mail-archive bin "
        f"restore {first.id} puts it back."
    )
    with closing(vault.open_db()) as vault_db:
        vault_bin.restore(vault, vault_db, first.id)
    assert plan_of(demo_mailbox, SERVER, row).files


def test_a_job_whose_message_left_the_server_since_the_question_removes_nothing(
    demo_mailbox: DemoMailbox,
) -> None:
    """A sync that finds the server's copies gone between the question and the job makes the
    vault's copy the last: the job, confirmed by one question, removes nothing, and says to ask
    again."""
    row = work_rows(demo_mailbox, Place.IN_VAULT)[0]
    asked = plan_of(demo_mailbox, VAULT, row)
    assert (asked.loss, asked.asks_twice) == (Loss.NONE, False)
    with closing(open_vault(demo_mailbox.vault_root).open_db()) as vault_db:
        (message_id,) = vault_db.execute(
            "SELECT message_id FROM messages WHERE id = ?", (row,)
        ).fetchone()
    with closing(connect_database(demo_mailbox.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with transaction(cache):
            gone = cache.execute(
                "UPDATE server_messages SET present = 0 WHERE account = 'work' AND message_id = ?",
                (message_id,),
            ).rowcount
    assert gone and plan_of(demo_mailbox, VAULT, row).asks_twice

    assert run_removal(demo_mailbox, confirmed(VAULT, row, asked)) == [(CHANGED, "warning")]
    assert entries(demo_mailbox) == [] and in_vault(demo_mailbox, row)


#: What the question says of a message whose only server copies are in the server's Trash.
IN_TRASH = "Its only server copies are in the server's Trash, which the server empties in time."


def trashable_rows(demo: DemoMailbox) -> list[int]:
    """The work account's vault rows in your vault, with no detail, whose message has a
    Message-ID, by which its copy in Trash is matched to them once it is moved there."""
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        known = {
            row
            for (row,) in vault_db.execute("SELECT id FROM messages WHERE message_id IS NOT NULL")
        }
    return [row for row in work_rows(demo, Place.IN_VAULT) if row in known]


def moved_to_trash(demo: DemoMailbox, row: int) -> None:
    """Record in the header cache what a sync finds once another client, such as webmail, has
    moved a vault row's message to the server's Trash: every copy of it gone from its folder,
    and one in its account's Trash, under a UID of its own there."""
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        account, message_id = vault_db.execute(
            "SELECT account, message_id FROM messages WHERE id = ?", (row,)
        ).fetchone()
    assert message_id is not None
    with closing(connect_database(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with transaction(cache):
            columns = ", ".join(
                name
                for _, name, *_ in cache.execute("PRAGMA table_info(server_messages)")
                if name not in {"id", "folder_id", "uidvalidity", "uid", "present"}
            )
            gone = [
                copy
                for (copy,) in cache.execute(
                    "UPDATE server_messages SET present = 0 "
                    "WHERE account = ? AND message_id = ? AND present = 1 RETURNING id",
                    (account, message_id),
                )
            ]
            assert gone, "the cache has no present copy of it to move"
            trash, uidvalidity, uid = cache.execute(
                "SELECT f.id, f.uidvalidity, coalesce(max(s.uid), 0) + 1 FROM folders f "
                "LEFT JOIN server_messages s ON s.folder_id = f.id "
                "WHERE f.account = ? AND f.special_use = ? GROUP BY f.id",
                (account, "\\Trash"),
            ).fetchone()
            cache.execute(
                f"INSERT INTO server_messages (folder_id, uidvalidity, uid, present, {columns}) "  # noqa: S608 - the table's own columns
                f"SELECT ?, ?, ?, 1, {columns} FROM server_messages WHERE id = ?",
                (trash, uidvalidity, uid, min(gone)),
            )


def test_a_job_whose_server_copy_went_to_trash_since_the_question_removes_nothing(
    demo_mailbox: DemoMailbox,
) -> None:
    """A removal said yes to on a question that said nothing changes on the server, whose
    server copy another client then moves to Trash, as a sync finds before the job: that is
    still one question (D9, invariant 3), but not the one said yes to, so the job removes
    nothing and says to ask again (#220, the owner's option 2). Asked again, the question says
    the server empties its Trash in time, and a yes to it removes the message."""
    row = trashable_rows(demo_mailbox)[0]
    asked = plan_of(demo_mailbox, VAULT, row)
    first = ConfirmRemoval(confirmed(VAULT, row, asked))._what_happens().plain
    assert (asked.loss, asked.in_trash, asked.asks_twice) == (Loss.NONE, False, False)
    assert "Nothing changes on the server." in first and IN_TRASH not in first

    moved_to_trash(demo_mailbox, row)
    again = plan_of(demo_mailbox, VAULT, row)
    # Only the Trash changed: the same files, and one question still, which alone stopped
    # nothing before #220.
    assert (again.files, again.loss, again.asks_twice, again.in_trash) == (
        asked.files,
        Loss.NONE,
        False,
        True,
    )

    assert run_removal(demo_mailbox, confirmed(VAULT, row, asked)) == [(CHANGED, "warning")]
    assert entries(demo_mailbox) == [] and in_vault(demo_mailbox, row)

    second = ConfirmRemoval(confirmed(VAULT, row, again))._what_happens().plain
    assert IN_TRASH in second and "Nothing changes on the server." not in second
    ((said, severity),) = run_removal(demo_mailbox, confirmed(VAULT, row, again))
    assert (severity, said.startswith("Removed from your vault: Lunch on Friday.")) == (
        "information",
        True,
    )
    assert [entry.message_row for entry in entries(demo_mailbox)] == [row]
    assert not in_vault(demo_mailbox, row)


@pytest.mark.parametrize("trash", [False, True], ids=["outside Trash", "in Trash"])
def test_a_removal_whose_plan_is_as_its_question_read_it_goes_ahead(
    trash: bool, demo_mailbox: DemoMailbox
) -> None:
    """A removal whose plan the job finds as the question read it goes ahead on that one
    question: with a server copy outside Trash, and with its only server copies in Trash, which
    the question said (#220)."""
    row = trashable_rows(demo_mailbox)[0]
    if trash:
        moved_to_trash(demo_mailbox, row)
    asked = plan_of(demo_mailbox, VAULT, row)
    assert (asked.loss, asked.asks_twice, asked.in_trash) == (Loss.NONE, False, trash)
    assert plan_of(demo_mailbox, VAULT, row) == asked

    ((said, severity),) = run_removal(demo_mailbox, confirmed(VAULT, row, asked))

    assert severity == "information" and said.startswith("Removed from your vault: ")
    assert [entry.message_row for entry in entries(demo_mailbox)] == [row]
    assert not in_vault(demo_mailbox, row)


def plan_with(loss: Loss = Loss.NONE, *, in_trash: bool = False, kept: bool = False) -> RemovalPlan:
    """A plan of one file, as the job compares the one confirmed with the one it reads."""
    return RemovalPlan("work", removal("INBOX").plan.files, loss, in_trash, kept)


@pytest.mark.parametrize(
    ("asked", "now", "stops"),
    [
        (plan_with(), plan_with(), False),
        (plan_with(in_trash=True), plan_with(in_trash=True), False),
        (plan_with(), plan_with(in_trash=True), True),
        (plan_with(kept=True), plan_with(in_trash=True, kept=True), True),
        (plan_with(Loss.UNKNOWN), plan_with(in_trash=True), True),
        (plan_with(Loss.LAST), plan_with(in_trash=True), True),
        (plan_with(in_trash=True), plan_with(), False),
        (plan_with(in_trash=True), plan_with(Loss.UNKNOWN), True),
        (plan_with(in_trash=True), plan_with(Loss.LAST), True),
        (plan_with(), plan_with(Loss.LAST), True),
        (plan_with(Loss.UNKNOWN), plan_with(Loss.LAST), True),
        (plan_with(Loss.LAST), plan_with(Loss.UNKNOWN), False),
    ],
    ids=[
        "as asked",
        "as asked, in Trash",
        "gone to Trash since",
        "gone to Trash since, kept by a twin",
        "gone to Trash since two questions for an unknown copy",
        "gone to Trash since two questions for the last copy",
        "back out of Trash",
        "Trash emptied, not yet swept",
        "Trash emptied and swept",
        "gone from the server",
        "a worse loss",
        "a lesser loss",
    ],
)
def test_which_plans_read_again_stop_the_job(
    asked: RemovalPlan, now: RemovalPlan, stops: bool
) -> None:
    """The job stops on a plan read again that takes a second question where the one said yes
    to took one, or a second for a worse loss (#33); or whose only server copies have gone to
    the server's Trash since its questions, which didn't say so, even two of them (#220). One
    that stakes less goes ahead, as one back out of Trash does."""
    assert removing._worse(now, asked) is stops


async def test_r_asks_again_once_the_server_copy_went_to_trash_while_it_asked(
    demo_mailbox: DemoMailbox,
) -> None:
    """``R`` asks once, saying nothing changes on the server; a sync then finds the server's copy
    in Trash. ``Enter`` removes nothing and says to ask again. ``R`` again asks with the Trash
    line, and ``Enter`` removes it (#220)."""
    candidates = set(trashable_rows(demo_mailbox))
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await open_in_sidebar(pilot, app, "work", "INBOX")
        await pilot.press("l")
        await to_scope(pilot, app, Scope.VAULT)
        row = await to_row(pilot, app, lambda each: each.kind == VAULT and each.id in candidates)
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        assert "Nothing changes on the server." in text(app)
        moved_to_trash(demo_mailbox, row.id)  # While the question is up.
        await pilot.press("enter")
        await until(pilot, lambda: "remove" not in app.jobs, "the removal that stops")
        await settle(pilot)
        assert notes(app)[-1] == CHANGED
        assert entries(demo_mailbox) == [] and in_vault(demo_mailbox, row.id)

        await to_row(pilot, app, lambda each: each.kind == VAULT and each.id == row.id)
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        shown = text(app)
        assert "Its only server copies are in the server's Trash" in shown
        assert "Nothing changes on the server." not in shown
        await pilot.press("enter")
        await until(pilot, lambda: "remove" not in app.jobs, "the removal asked again")
        await settle(pilot)
        assert notes(app)[-1].startswith("Removed from your vault: ")
    assert [entry.message_row for entry in entries(demo_mailbox)] == [row.id]


def test_two_files_each_kept_by_the_other_are_never_both_removed_on_one_question(
    demo_mailbox: DemoMailbox,
) -> None:
    """Two files of the same bytes, each asked about once, as from two sessions, each kept by
    the other: the first job removes its file, and the second, which would take the last copy,
    removes nothing."""
    only = work_rows(demo_mailbox, Place.ONLY_COPY)[0]
    twin = add_twin(demo_mailbox, only)
    of_only, of_twin = plan_of(demo_mailbox, VAULT, only), plan_of(demo_mailbox, VAULT, twin)
    assert not of_only.asks_twice and not of_twin.asks_twice

    ((said, _),) = run_removal(demo_mailbox, confirmed(VAULT, twin, of_twin))
    assert said.startswith("Removed from your vault: ")
    assert run_removal(demo_mailbox, confirmed(VAULT, only, of_only)) == [(CHANGED, "warning")]
    assert in_vault(demo_mailbox, only)
    assert [entry.message_row for entry in entries(demo_mailbox)] == [twin]


def test_a_twin_rewritten_since_the_question_keeps_nothing_and_takes_two_questions(
    demo_mailbox: DemoMailbox,
) -> None:
    """Another file that held the message's bytes when the one question was asked, rewritten to
    other bytes of the same length before the job, as another program may (#150): the job,
    which reads the plan again, removes nothing and says to ask again. Asked again, the question
    no longer says another file stays but that it will ask again, the second names the last
    copy, and once both are said yes to, the message is removed."""
    only = work_rows(demo_mailbox, Place.ONLY_COPY)[0]
    _, twin = twin_of(open_vault(demo_mailbox.vault_root), only)
    asked = plan_of(demo_mailbox, VAULT, only)
    once = ConfirmRemoval(confirmed(VAULT, only, asked))._what_happens().plain
    rewrite(twin, -1)
    again = plan_of(demo_mailbox, VAULT, only)
    twice = ConfirmRemoval(confirmed(VAULT, only, again))._what_happens().plain

    assert (asked.loss, asked.kept, asked.asks_twice) == (Loss.LAST, True, False)
    assert "Another file of your vault holds the same bytes, and stays." in once
    assert "asked again" not in once
    assert (again.loss, again.kept, again.asks_twice) == (Loss.LAST, False, True)
    assert "holds the same bytes" not in twice
    assert "It is, or may be, the last copy, so you'll be asked again." in twice
    assert last_copy(confirmed(VAULT, only, again))[0] == "This is the last copy of this message."

    assert run_removal(demo_mailbox, confirmed(VAULT, only, asked)) == [(CHANGED, "warning")]
    assert entries(demo_mailbox) == [] and in_vault(demo_mailbox, only)
    ((said, _),) = run_removal(demo_mailbox, confirmed(VAULT, only, again))
    assert said.startswith("Removed from your vault: ")
    assert [entry.message_row for entry in entries(demo_mailbox)] == [only]
    assert twin.is_file()


# --- A removal a crash or an error cut short, through the app (#147) --------------------------


@pytest.fixture
def no_purge_at_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the purge as the app starts out of the way, so that what a cut-short removal left is
    settled by the removal under test and nothing else."""
    monkeypatch.setattr(removing, "purge_at_start", lambda *args, **options: None)


async def to_vault_row(pilot: Pilot[None], app: MailArchiveApp) -> Row:
    """Move the cursor to a server row whose message is in the vault, and read it.

    Returns:
        The row.
    """
    return await to_row(
        pilot, app, lambda row: row.kind == SERVER and row.state.place is Place.IN_VAULT
    )


async def removal_said(pilot: Pilot[None], app: MailArchiveApp, what: str) -> str:
    """Press ``R``, say yes to the one question, and wait for the job.

    Args:
        pilot: The pilot.
        app: The app.
        what: What the wait is for, in the error a wait too long raises.

    Returns:
        The last note the app made.
    """
    await pilot.press("R")
    await asked(pilot, app, ConfirmRemoval)
    await pilot.press("enter")
    await until(pilot, lambda: "remove" not in app.jobs, what)
    await settle(pilot)
    return notes(app)[-1]


async def test_r_finishes_its_own_cut_short_removal_and_says_it_is_removed(
    no_purge_at_start: None, demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removal an I/O error stopped with the file in the vault bin and its row still in
    vault.db: ``R`` on the message again settles that, finds nothing left to move, and says the
    message is removed, naming the entry that puts it back, rather than asking the user to ask
    again (acceptance criterion 2)."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_vault_row(pilot, app)
        with monkeypatch.context() as patch:
            patch.setattr(vault_bin, "fsync_directory", input_output_error)  # After the rename.
            stopped = await removal_said(pilot, app, "the removal that stops")
        assert stopped.startswith("Can't remove it from your vault: ")
        (cut,) = entries(demo_mailbox)
        assert (cut.state, cut.reason) == (vault_bin.MOVING, vault_bin.Reason.REMOVED)

        said = await removal_said(pilot, app, "the removal that finishes it")

    assert said.startswith("Removed from your vault: ")
    assert "Its removal had been cut short, and this finished it." in said
    assert said.endswith(
        "It waits in the vault bin for 30 days; g b shows the vault bin, and "
        f"mail-archive bin restore {cut.id} puts it back."
    )
    assert "ask again" not in said
    (finished,) = entries(demo_mailbox)
    assert (finished.id, finished.state) == (cut.id, vault_bin.HELD)
    assert (demo_mailbox.vault_root / finished.location).is_file()
    assert not (demo_mailbox.vault_root / finished.path).exists()


async def test_r_still_says_to_ask_again_when_the_plan_changed_another_way(
    no_purge_at_start: None, demo_mailbox: DemoMailbox
) -> None:
    """A plan that changed for any other reason, here another command removing the file while
    the question was up, still says that nothing was removed and to ask again (acceptance
    criterion 3)."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        row = await to_vault_row(pilot, app)
        (file,) = plan_of(demo_mailbox, SERVER, row.id).files
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        removed_elsewhere(demo_mailbox, file.row)  # As another mail-archive command does.
        await pilot.press("enter")
        await until(pilot, lambda: "remove" not in app.jobs, "the removal")
        await settle(pilot)
        assert notes(app)[-1] == CHANGED
    assert [each.state for each in entries(demo_mailbox)] == [vault_bin.HELD]


def test_the_purge_at_start_says_what_it_held_back(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The purge as the app starts settles a purge the last session was cut short in: it holds
    that entry's file back, whole, rather than deleting it, and says so, though the entry was
    too young to be due (#147)."""
    entry = removed_elsewhere(demo_mailbox, work_rows(demo_mailbox, Place.IN_VAULT)[0])
    vault = open_vault(demo_mailbox.vault_root)
    with closing(vault.open_db()) as vault_db, monkeypatch.context() as patch:
        patch.setattr(vault_bin, "_delete", crash)
        with pytest.raises(Crash):  # Of the whole bin, so that the young entry is due.
            vault_bin.purge(vault, vault_db, older_than=timedelta(0))
    recorder = Recorder()
    reporter = Reporter(recorder, Job("bin-purge", "Purging the vault bin"))  # type: ignore[arg-type]

    removing.purge_at_start(reporter, demo_mailbox.backends, config_of(demo_mailbox.backends))

    assert recorder.notes == [
        (
            "A purge that was cut short had left 1 file in the bin, held back whole rather "
            "than deleted.",
            "information",
        )
    ]
    assert [each.state for each in entries(demo_mailbox)] == [vault_bin.HELD]
    assert (demo_mailbox.vault_root / entry.location).is_file()


async def test_the_next_purge_names_a_cut_short_purge_that_r_held_back(
    no_purge_at_start: None, demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``R`` on another message holds back a purge the last session was cut short in, as its
    removal starts, and the entry's row says so: the next purge names that file as one a purge
    that was cut short had left, rather than taking it for an unstarted one (#180, acceptance
    criterion 1)."""
    entry = removed_elsewhere(demo_mailbox, work_rows(demo_mailbox, Place.IN_VAULT)[0])
    vault = open_vault(demo_mailbox.vault_root)
    with closing(vault.open_db()) as vault_db, monkeypatch.context() as patch:
        patch.setattr(vault_bin, "_delete", crash)
        with pytest.raises(Crash):
            vault_bin.purge(vault, vault_db, older_than=timedelta(0))
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_vault_row(pilot, app)
        said = await removal_said(pilot, app, "the removal")
    assert said.startswith("Removed from your vault: ")
    waiting = {each.id: each for each in entries(demo_mailbox)}
    assert (waiting[entry.id].state, waiting[entry.id].purge_cut_short) == (vault_bin.HELD, True)
    assert sum(each.purge_cut_short for each in waiting.values()) == 1  # R's own aren't.
    recorder = Recorder()
    reporter = Reporter(recorder, Job("bin", "Purging the vault bin"))  # type: ignore[arg-type]
    config = config_of(demo_mailbox.backends)

    removing.purge(reporter, demo_mailbox.backends, config, everything=True)

    ((purged, severity),) = recorder.notes
    assert severity == "information"
    assert purged.startswith(f"Purged {len(waiting)} files from the vault bin")
    assert purged.endswith(
        "1 of the files purged had been left in the bin by a purge that was cut short."
    )
    assert entries(demo_mailbox) == []


def unflushed_purge(demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch) -> list[vault_bin.Entry]:
    """Purge the whole bin with the flush after each delete failing, as on a failing disk: each
    entry's file is deleted, and the entry left mid-purge (#201).

    Returns:
        The entries so left.
    """
    vault = open_vault(demo.vault_root)
    with closing(vault.open_db()) as vault_db, monkeypatch.context() as patch:
        patch.setattr(vault_bin, "full_fsync", fail)  # _delete()'s, after its delete.
        report = vault_bin.purge(vault, vault_db, older_than=timedelta(0))
    return [entry for entry, _ in report.unflushed]


async def test_r_says_which_purge_its_recovery_finished(
    no_purge_at_start: None, demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A purge whose delete couldn't be flushed left an entry mid-purge, its file gone: ``R`` on
    another message finishes that purge as its job starts, and its note says so after what it
    removed (#284)."""
    removed_elsewhere(demo_mailbox, work_rows(demo_mailbox, Place.IN_VAULT)[0])
    (left,) = unflushed_purge(demo_mailbox, monkeypatch)
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_vault_row(pilot, app)
        said = await removal_said(pilot, app, "the removal")
    assert said.startswith("Removed from your vault: ")
    assert said.endswith(
        "puts it back. The purge of vault bin entry "
        f"{left.id}, cut short after its file was deleted, has been finished."
    )
    assert left.id not in {each.id for each in entries(demo_mailbox)}


def test_the_purge_at_start_says_a_delete_it_couldnt_flush_and_the_next_start_finishes_it(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The purge as the app starts, whose delete can't be flushed, says the file was deleted,
    that the delete may not last until its directory is flushed, and that the next vault bin
    operation finishes the purge; the purge at the next start says it finished it (#284)."""
    vault = open_vault(demo_mailbox.vault_root)
    with closing(vault.open_db()) as vault_db:
        (row,) = vault_db.execute("SELECT id FROM messages ORDER BY id LIMIT 1").fetchone()
        entry = vault_bin.remove(vault, vault_db, row, now=datetime.now(UTC) - timedelta(days=40))
    config = config_of(demo_mailbox.backends)
    starts = [Recorder(), Recorder()]

    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "full_fsync", fail)  # _delete()'s, after its delete.
        removing.purge_at_start(
            Reporter(starts[0], Job("bin-purge", "Purging the vault bin")),  # type: ignore[arg-type]
            demo_mailbox.backends,
            config,
        )
    removing.purge_at_start(
        Reporter(starts[1], Job("bin-purge", "Purging the vault bin")),  # type: ignore[arg-type]
        demo_mailbox.backends,
        config,
    )

    assert starts[0].notes == [
        (
            f"Deleted 1 file from the vault bin, {entry.location}, but flushing its directory "
            "failed (the flush failed), so the delete may not last until it is flushed; the next "
            "vault bin operation finishes the purge.",
            "warning",
        )
    ]
    assert starts[1].notes == [
        (
            f"The purge of vault bin entry {entry.id}, cut short after its file was deleted, has "
            "been finished.",
            "information",
        )
    ]
    assert entries(demo_mailbox) == []


def removed_elsewhere(demo: DemoMailbox, message_row: int) -> vault_bin.Entry:
    """Remove a row's vault file to the bin under the vault's lock, as another command would.

    Returns:
        Its entry.
    """
    vault = open_vault(demo.vault_root)
    with (
        vault_lock(demo.backends.data_dir / LOCK_DIR, vault),
        closing(vault.open_db()) as vault_db,
    ):
        return vault_bin.remove(vault, vault_db, message_row)
