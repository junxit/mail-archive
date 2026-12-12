"""Bulk operations and archive & delete in the TUI (#15): ``B``'s two steps, ``D``, the typed
confirmation, and the recovery banner, against the demo's in-memory servers.

The counts each step shows are checked against the engine's own, made here from the same
selection: the years' and the picks' (:func:`~mail_archive.core.jobs.selection_counts`), and the
review's dry run (:func:`~mail_archive.core.jobs.plan_archive_delete`,
:func:`~mail_archive.core.jobs.plan_plain_delete`). The tests that only read share the session's
demo servers; those that start a job have a demo of their own, whose servers it changes.
"""

import sqlite3
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, timedelta

import pytest
import tomlkit
from textual import events
from textual.pilot import Pilot
from textual.widgets import Input, Static

from mail_archive.core import jobs as jobs_module
from mail_archive.core.bulk import Preset, preset_range, today, year_range, years
from mail_archive.core.clearing import Remover, run_plain_delete, trash_folder
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.jobs import (
    TRASH,
    ArchiveProgress,
    DeletePlan,
    JobState,
    job_summaries,
    job_summary,
    plan_archive_delete,
    plan_plain_delete,
    run_archive_delete,
    selected_rows,
    selection_counts,
    start_archive_delete,
    start_plain_delete,
)
from mail_archive.core.logins import LoginInFlight
from mail_archive.core.models import RawMessage
from mail_archive.core.state import attach_vault
from mail_archive.core.sync import sync_account
from mail_archive.core.vault import open_vault
from mail_archive.demo.fake_server import FakeImapSession
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import clearing, live, writing
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.archiving import ArchiveRequest
from mail_archive.tui.clearing import ACTIONS, Action, Review
from mail_archive.tui.screens.bulk import CONFIRM_WORD, BulkScreen, Choices, ReviewScreen
from mail_archive.tui.screens.recovery import RecoveryBanner
from mail_archive.tui.widgets.explorer import ExplorerTree
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.sidebar import Sidebar
from mail_archive.tui.work import Job, JobProgress, Reporter
from tests.messages import note
from tests.tui.helpers import NOW, SIZE, app_on, config_of, screen_text, settle
from tests.tui.test_writes import (
    WORK,
    deleted_mail,
    demo,
    notes,
    server_uids,
    to_folder,
    until,
)

__all__ = ["demo"]  # The fixture of a demo of the test's own, from test_writes.


@contextmanager
def opened(demo: DemoMailbox) -> Iterator[tuple[sqlite3.Connection, sqlite3.Connection]]:
    """The demo's header cache, with the vault attached, and its vault.db, to read."""
    vault = open_vault(demo.vault_root)
    cache_path = demo.backends.data_dir / CACHE_FILE
    with closing(connect(cache_path, CACHE)) as cache, closing(vault.open_db()) as vault_db:
        with attach_vault(cache, vault):
            yield cache, vault_db


def bulk_screen(app: MailArchiveApp) -> BulkScreen:
    """The first step, open."""
    screen = app.screen
    assert isinstance(screen, BulkScreen)
    return screen


def count_line(app: MailArchiveApp) -> str:
    """What the first step says it picked."""
    return str(bulk_screen(app).query_one("#bulk-count", Static).render())


async def open_bulk(pilot: Pilot[None], app: MailArchiveApp) -> BulkScreen:
    """Open the work account's INBOX, then bulk operations on it, and wait for its count."""
    await to_folder(pilot, app, WORK, "INBOX")
    await pilot.press("B")
    await until(pilot, lambda: isinstance(app.screen, BulkScreen), "the bulk dialog")
    await until(pilot, lambda: "selected" in count_line(app), "the count")
    return bulk_screen(app)


async def pick(pilot: Pilot[None], app: MailArchiveApp, row: str, index: int) -> None:
    """Pick a choice of one of the first step's rows, by its keys: the focus to the row, then
    home and right as far as the choice."""
    screen = bulk_screen(app)
    choices = screen.query_one(f"#bulk-{row}", Choices)
    for _ in range(8):  # Five stops in the dialog: a bound, so a focus gone astray fails.
        if app.focused is choices:
            break
        await pilot.press("tab")
    assert app.focused is choices
    await pilot.press("home", *["right"] * index)
    await pilot.pause()


async def review(pilot: Pilot[None], app: MailArchiveApp) -> ReviewScreen:
    """Ask for the review of what the first step picked, and wait for it."""
    await pilot.press("enter")
    await until(pilot, lambda: isinstance(app.screen, ReviewScreen), "the review")
    await settle(pilot, jobs=False)
    screen = app.screen
    assert isinstance(screen, ReviewScreen)
    return screen


async def type_and_enter(pilot: Pilot[None], text: str) -> None:
    """Type a word into the review's box, then press Enter."""
    await pilot.press(*text, "enter")
    await pilot.pause()


def record_jobs(app: MailArchiveApp) -> list[Job]:
    """Keep each job the app starts."""
    started: list[Job] = []
    start = app.start_job

    def keep(job: Job, body: Callable[[Reporter], None]) -> None:
        started.append(job)
        start(job, body)

    app.start_job = keep  # type: ignore[method-assign]
    return started


@pytest.fixture
def progress(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """Keep each progress a job tells the app, which the status bar shows, in order."""
    told: list[str | None] = []
    made = JobProgress.__init__

    def keep(message: JobProgress, job: Job, text: str | None) -> None:
        told.append(text)
        made(message, job, text)

    monkeypatch.setattr(JobProgress, "__init__", keep)
    return told


def archive_delete_jobs(demo: DemoMailbox) -> list[tuple[int, str]]:
    """Each archive & delete job's id and state."""
    with closing(open_vault(demo.vault_root).open_db()) as vault_db:
        return [
            (summary.job.id, summary.job.state)
            for summary in job_summaries(vault_db, finished=100)
            if summary.job.kind == jobs_module.ARCHIVE_DELETE
        ]


async def test_b_offers_the_folders_years_counted_as_archive_and_delete_selects(
    demo_mailbox: DemoMailbox,
) -> None:
    """``B`` on a folder lists its years, newest first, each with the engine's count, picks the
    newest, and counts each pick again: a year, a preset by the app's clock in its time zone,
    then a custom range; ``Esc`` closes it, with nothing journaled."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        screen = await open_bulk(pilot, app)
        with opened(demo_mailbox) as (cache, _):
            found = years(cache, WORK, folder="INBOX", tz=UTC)
            wanted = [f"{year} ({number:,})" for year, number in found]
            assert screen.query_one("#bulk-years", Choices).items == wanted
            newest, number = found[0]
            assert count_line(app) == f"{number:,} emails selected: {newest}"
            for _ in range(4):  # Through the presets and the custom days to the actions.
                await pilot.press("tab")
            assert app.focused is screen.query_one("#bulk-actions", Choices)
            assert count_line(app) == f"{number:,} emails selected: {newest}"

            await pick(pilot, app, "presets", list(Preset).index(Preset.LAST_90_DAYS))
            await until(pilot, lambda: "Last 90 days" in count_line(app), "the preset's count")
            await until(pilot, lambda: "Counting" not in count_line(app), "the preset's count")
            span = preset_range(Preset.LAST_90_DAYS, today(NOW, UTC), UTC)
            (expected,) = selection_counts(cache, WORK, [(span.after, span.before)], folder="INBOX")
            assert count_line(app).startswith(f"{expected:,} email")

            first = year_range(newest, UTC)
            screen.query_one("#bulk-from", Input).focus()
            await pilot.press(*f"{newest}-01-01")
            app.screen.query_one("#bulk-to", Input).focus()
            await pilot.press(*f"{newest}-12-31")
            await until(
                pilot,
                lambda: "to" in count_line(app) and "Counting" not in count_line(app),
                "the custom count",
            )
            (custom,) = selection_counts(cache, WORK, [(first.after, first.before)], folder="INBOX")
            assert (
                count_line(app) == f"{custom:,} emails selected: {newest}-01-01 to {newest}-12-31"
            )
            await pilot.press("backspace", "x")
            await until(pilot, lambda: "YYYY-MM-DD" in count_line(app), "the custom range's error")
            await pilot.press("enter")  # Nothing picked: it rings the bell, and stays.
            await pilot.pause()
            assert isinstance(app.screen, BulkScreen)
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, BulkScreen)
    assert archive_delete_jobs(demo_mailbox) == []


async def test_the_reviews_counts_are_the_engines_dry_run(demo_mailbox: DemoMailbox) -> None:
    """Archive & delete's review shows what the engine's dry run finds for the same selection:
    how many messages, their size on the server, how many the vault holds and how many it will
    archive first, and how many become only copy; and where server copies go."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await open_bulk(pilot, app)
        await pick(pilot, app, "presets", list(Preset).index(Preset.ALL))
        await pick(pilot, app, "actions", 2)
        screen = await review(pilot, app)
        text = "\n".join(screen_text(app))
        with opened(demo_mailbox) as (cache, vault_db):
            plan = plan_archive_delete(
                vault_db,
                cache,
                WORK,
                folder="INBOX",
                server_delete=TRASH,
                trash=trash_folder(cache, WORK),
            )
    assert screen.review.plan is not None
    shown = screen.review.plan
    assert (shown.pending, shown.pending_bytes, shown.in_vault, shown.server_only) == (
        plan.pending,
        plan.pending_bytes,
        plan.in_vault,
        plan.server_only,
    )
    assert f"{plan.pending:,} emails" in text
    assert f"{plan.in_vault:,} already in your vault" in text
    assert f"{plan.server_only:,} will be archived and verified first" in text
    assert f"only copy once Trash is emptied: {plan.pending:,}" in text
    assert "Server copies go to Trash" in text
    assert "Type DELETE to start" in text


async def test_deletes_review_says_how_many_arent_in_the_vault(demo_mailbox: DemoMailbox) -> None:
    """Delete's review says how many of the messages the vault doesn't hold, and that Delete
    keeps no copy of them, by the engine's dry run of the delete (D9, invariant 1)."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await open_bulk(pilot, app)
        await pick(pilot, app, "presets", list(Preset).index(Preset.ALL))
        await pick(pilot, app, "actions", 1)
        screen = await review(pilot, app)
        text = "\n".join(screen_text(app))
        with opened(demo_mailbox) as (cache, _):
            plan = plan_plain_delete(cache, WORK, folder="INBOX")
    assert screen.review.plain == plan
    assert plan.not_in_vault > 0 and plan.in_vault > 0
    assert f"{plan.not_in_vault:,} not in your vault: Delete keeps no copy of them" in text
    assert f"{plan.in_vault:,} in your vault" in text
    assert "deleted-mail bin" in text


async def test_nothing_starts_until_delete_is_typed_and_esc_sends_nothing(
    demo: DemoMailbox,
) -> None:
    """A delete action's review starts nothing on Enter alone, on a word other than DELETE, or
    on delete in lowercase; Esc goes back a step, then closes, with nothing journaled and no
    command sent to the server but the review's read-only login."""
    before = server_uids(demo, "INBOX")
    app = app_on(demo)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await open_bulk(pilot, app)
        await pick(pilot, app, "actions", 2)
        server = demo.servers[WORK]
        server.calls.clear()
        screen = await review(pilot, app)
        assert screen.review.startable, (screen.review.problem, screen.review.refused)
        for typed in ("", "DELET", "delete"):
            box = screen.query_one("#review-confirm", Input)
            box.value = ""
            await type_and_enter(pilot, typed)
            assert app.screen is screen
            assert writing.KIND not in app.jobs
        assert "Type DELETE, in capitals." in "\n".join(screen_text(app))
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, BulkScreen)
        await pilot.press("escape")
        await settle(pilot)
    assert archive_delete_jobs(demo) == []
    assert server_uids(demo, "INBOX") == before
    assert not [call for call in server.calls if call.method == "select"]  # No writable one.


async def test_delete_typed_archives_verifies_then_deletes_the_year(
    demo: DemoMailbox, progress: list[str | None]
) -> None:
    """Archive & delete of a year, once DELETE is typed: its progress shows in the status bar,
    its messages leave INBOX for Trash, each with a verified copy in the vault, and the job is
    done."""
    with opened(demo) as (cache, _):
        ((newest, number), *_) = years(cache, WORK, folder="INBOX", tz=UTC)
        span = year_range(newest, UTC)
        in_year = {
            uid
            for (uid,) in cache.execute(
                "SELECT s.uid FROM server_messages s JOIN folders f ON f.id = s.folder_id "
                "WHERE f.account = ? AND f.name = 'INBOX' AND s.present = 1 "
                "AND s.internal_date >= ? AND s.internal_date < ?",
                (WORK, span.after, span.before),
            )
        }
    assert len(in_year) == number
    app = app_on(demo)
    started = record_jobs(app)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await open_bulk(pilot, app)
        await pick(pilot, app, "actions", 2)
        await review(pilot, app)
        await type_and_enter(pilot, "DELETE")
        await until(pilot, lambda: not isinstance(app.screen, BulkScreen | ReviewScreen), "start")
        await until(pilot, lambda: writing.KIND not in app.jobs, "the archive & delete", 120)
        await settle(pilot)
    (job,) = started
    assert (job.kind, job.words) == (writing.KIND, "Archiving & deleting")
    assert f"Archiving & deleting INBOX 0% (0/{number:,})" in progress
    assert f"Archiving & deleting INBOX 100% ({number:,}/{number:,})" in progress
    assert not in_year & set(server_uids(demo, "INBOX"))
    ((_, state),) = archive_delete_jobs(demo)
    assert state is JobState.DONE
    with opened(demo) as (_, vault_db):
        (done,) = vault_db.execute(
            "SELECT count(*) FROM job_items WHERE state = 'done'"
            " AND job_id = (SELECT max(id) FROM jobs)"
        ).fetchone()
    assert done == number


async def test_bulk_delete_moves_the_year_to_trash_and_writes_each_down(demo: DemoMailbox) -> None:
    """Delete of a year, once DELETE is typed: a plain delete, journaled as a job of its own
    kind, its messages to Trash, each with a deleted-mail row; the job ends done."""
    with opened(demo) as (cache, _):
        ((newest, number), *_) = years(cache, WORK, folder="INBOX", tz=UTC)
    before = set(server_uids(demo, "INBOX"))
    app = app_on(demo)
    started = record_jobs(app)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await open_bulk(pilot, app)
        await pick(pilot, app, "actions", 1)
        await review(pilot, app)
        await type_and_enter(pilot, "DELETE")
        await until(pilot, lambda: not isinstance(app.screen, BulkScreen | ReviewScreen), "start")
        await until(pilot, lambda: writing.KIND not in app.jobs, "the job", 120)
        await settle(pilot)
    (job,) = started
    assert job.progress == f"Deleting INBOX 100% ({number:,}/{number:,})"
    after = set(server_uids(demo, "INBOX"))
    assert len(before - after) == number
    rows = deleted_mail(demo)
    assert len(rows) == number
    assert {row[3] for row in rows} == {"Trash"}
    assert archive_delete_jobs(demo) == []
    with opened(demo) as (_, vault_db):
        (summary,) = [
            each
            for each in job_summaries(vault_db, finished=100)
            if each.job.kind == jobs_module.PLAIN_DELETE
        ]
    assert summary.job.state is JobState.DONE and summary.items == {"done": number}


async def test_d_reviews_the_cursors_message_then_archives_and_deletes_it(
    demo: DemoMailbox,
) -> None:
    """``D`` opens the review for the row under the cursor, a conversation's standing for each
    of its messages, as for ``e``, titled for them; once DELETE is typed it takes them off the
    server, each with a verified copy in the vault."""
    app = app_on(demo)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, WORK, "INBOX")
        await pilot.press("l")
        await settle(pilot)
        row = app.query_one(MessageList).current
        assert row is not None
        ids = tuple(sorted(row_id for _, row_id in row.keys))
        await pilot.press("D")
        await until(pilot, lambda: isinstance(app.screen, ReviewScreen), "the review")
        await settle(pilot, jobs=False)
        screen = app.screen
        assert isinstance(screen, ReviewScreen)
        assert screen.review.request.ids == ids
        if len(ids) == 1:  # Named by its subject, which the demo's mail all has.
            assert row.subject
            words = row.subject
        else:
            words = f"{len(ids)} messages"
        assert f"Archive & delete · {words} · Work" in " ".join(" ".join(screen_text(app)).split())
        before = server_uids(demo, "INBOX")
        await type_and_enter(pilot, "DELETE")
        await until(pilot, lambda: app.screen is not screen, "the start")
        await until(pilot, lambda: writing.KIND not in app.jobs, "the job", 120)
        await settle(pilot)
    ((job_id, state),) = archive_delete_jobs(demo)
    assert state is JobState.DONE
    with opened(demo) as (_, vault_db):
        assert job_summary(vault_db, job_id).items == {"done": len(ids)}
    assert len(server_uids(demo, "INBOX")) < len(before)  # A reply of it may be in Sent.


class Killed(BaseException):
    """The app killed in the middle of a job, as SIGKILL would: nothing after it runs."""


def killed_after_a_batch(demo: DemoMailbox) -> int:
    """Start an archive & delete of the work account's INBOX, as the app would, and kill it
    after its first batch of five, leaving the job active in the journal.

    Returns:
        The job's id.
    """
    account = next(each for each in config_of(demo.backends).accounts if each.id == WORK)
    vault = open_vault(demo.vault_root)
    server = demo.servers[WORK]
    with opened(demo) as (cache, vault_db):
        trash = trash_folder(cache, WORK)
        plan = start_archive_delete(
            vault,
            vault_db,
            cache,
            WORK,
            host=account.host,
            port=account.port,
            username=account.username,
            folder="INBOX",
            server_delete=TRASH,
            trash=trash,
        )
        assert plan.job is not None

        def kill(event: ArchiveProgress) -> None:
            raise Killed

        with server.connect() as session, server.connect_writable() as writer:
            remover = Remover(writer, cache, WORK, server_delete=TRASH, trash=trash)
            with pytest.raises(Killed):
                run_archive_delete(
                    session, vault, vault_db, plan, remover, progress=kill, batch_size=5
                )
        assert job_summary(vault_db, plan.job.id).job.state is JobState.ACTIVE
        return plan.job.id


async def test_a_job_killed_midway_brings_up_the_banner_and_resume_finishes_it(
    demo: DemoMailbox,
) -> None:
    """A job the app was killed in the middle of shows in the recovery banner at the next
    start; ``r`` carries it on, and the job finishes: every item is done, and none of its
    messages is left in INBOX."""
    job_id = killed_after_a_batch(demo)
    with opened(demo) as (_, vault_db):
        journaled = {
            uid
            for (uid,) in vault_db.execute("SELECT uid FROM job_items WHERE job_id = ?", (job_id,))
        }
    assert journaled & set(server_uids(demo, "INBOX"))
    app = app_on(demo)
    async with app.run_test(size=SIZE) as pilot:
        await until(pilot, lambda: isinstance(app.screen, RecoveryBanner), "the banner")
        await settle(pilot, jobs=False)
        text = "\n".join(screen_text(app))
        assert "A job didn't finish when mail-archive last stopped." in text
        assert f"Archive & delete · {WORK} · INBOX · to Trash" in text
        await pilot.press("r")
        await until(pilot, lambda: not isinstance(app.screen, RecoveryBanner), "the banner gone")
        await until(pilot, lambda: writing.KIND not in app.jobs, "the resume", 120)
        await settle(pilot)
    assert not journaled & set(server_uids(demo, "INBOX"))
    with opened(demo) as (_, vault_db):
        summary = job_summary(vault_db, job_id)
    assert summary.job.state is JobState.DONE
    assert set(summary.items) == {"done"}


async def test_cancel_in_the_banner_stops_the_job_for_good(demo: DemoMailbox) -> None:
    """``c`` in the banner cancels the job: it never runs again, and the mail it hadn't deleted
    stays on the server; the next start shows no banner."""
    job_id = killed_after_a_batch(demo)
    left = server_uids(demo, "INBOX")
    app = app_on(demo)
    async with app.run_test(size=SIZE) as pilot:
        await until(pilot, lambda: isinstance(app.screen, RecoveryBanner), "the banner")
        await settle(pilot, jobs=False)
        await pilot.press("c")
        await until(
            pilot,
            lambda: writing.KIND not in app.jobs and not isinstance(app.screen, RecoveryBanner),
            "the cancel",
            60,
        )
        await settle(pilot)
    assert server_uids(demo, "INBOX") == left
    with opened(demo) as (_, vault_db):
        assert job_summary(vault_db, job_id).job.state is JobState.CANCELLED
    again = app_on(demo)
    async with again.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert not isinstance(again.screen, RecoveryBanner)


def expunging(demo: DemoMailbox) -> None:
    """Have the work account expunge rather than move to Trash, in its config file."""
    path = demo.backends.config_path
    document = tomlkit.parse(path.read_text())
    for table in document["accounts"]:  # type: ignore[union-attr]
        if table["id"] == WORK:
            table["server_delete"] = "expunge"
    path.write_text(tomlkit.dumps(document))


async def test_on_an_account_that_expunges_bulk_delete_says_so_and_expunges(
    demo: DemoMailbox,
) -> None:
    """With ``server_delete = "expunge"``, Delete's review says the server copies are expunged,
    and Bulk Delete expunges them, nothing in Trash, each written down with no Trash folder."""
    expunging(demo)
    trash = server_uids(demo, "Trash")
    with opened(demo) as (cache, _):
        ((_, number), *_) = years(cache, WORK, folder="INBOX", tz=UTC)
    app = app_on(demo)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await open_bulk(pilot, app)
        await pick(pilot, app, "actions", 1)
        screen = await review(pilot, app)
        assert screen.review.server_delete == jobs_module.EXPUNGE
        text = "\n".join(screen_text(app))
        assert "Server copies are expunged: gone from the server for good." in text
        await type_and_enter(pilot, "DELETE")
        await until(pilot, lambda: not isinstance(app.screen, BulkScreen | ReviewScreen), "start")
        await until(pilot, lambda: writing.KIND not in app.jobs, "the job", 120)
        await settle(pilot)
    assert server_uids(demo, "Trash") == trash
    rows = deleted_mail(demo)
    assert len(rows) == number
    assert {row[3] for row in rows} == {None}


async def test_a_server_without_move_or_uidplus_has_the_delete_actions_disabled(
    demo: DemoMailbox,
) -> None:
    """On a server that offers neither MOVE nor UIDPLUS, a delete action's review says why it
    can't delete and that Archive still works, asks for no DELETE, and starts nothing."""
    server = demo.servers[WORK]
    server._capabilities -= {"MOVE", "UIDPLUS"}  # The demo's server, as one without them.
    app = app_on(demo)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await open_bulk(pilot, app)
        await pick(pilot, app, "actions", 2)
        screen = await review(pilot, app)
        text = "\n".join(screen_text(app))
        assert "Deleting is disabled here:" in text
        assert "Archive still saves the mail to your vault." in text
        assert "Type DELETE" not in text and not screen.query("#review-confirm")
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen is screen and writing.KIND not in app.jobs
    assert archive_delete_jobs(demo) == []


async def test_the_review_draws_names_and_server_words_as_text(demo_mailbox: DemoMailbox) -> None:
    """A folder's name and a server's refusal that look like markup, or hold a bidirectional
    control, show as they read, the control taken out, in the title and the lines (D20)."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        account = config_of(demo_mailbox.backends).accounts[0]
        name = f"[b]Old{chr(0x202E)}[/b]"
        request = ArchiveRequest(account, f"{name} · Work", name, folder=name)
        plan = DeletePlan(job=None, pending=1, pending_bytes=10, server_only=1)
        refused = f"no [red]MOVE[/red]{chr(0x2066)}"
        review = Review(request, Action.ARCHIVE_DELETE, "2024", plan=plan, refused=refused)
        app.push_screen(ReviewScreen(review, app.glyphs))
        await settle(pilot, jobs=False)
        text = "\n".join(screen_text(app))
    assert "Archive & delete · 2024 · [b]Old[/b] · Work" in text
    assert "Deleting is disabled here: no [red]MOVE[/red]. Archive still saves" in text
    assert chr(0x202E) not in text and chr(0x2066) not in text


async def test_mail_whose_server_copy_changed_fails_and_the_progress_and_note_say_why(
    demo: DemoMailbox, progress: list[str | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A message archived earlier whose server copy has other bytes now, as from a server that
    rebuilds MIME, never passes the check: it stays on the server, the status bar's progress
    counts it as failed, and the note at the end says how many failed, and why."""
    index, changed = an_archived_message(demo)
    real = FakeImapSession.fetch_messages

    def rebuilt(session: FakeImapSession, uids: Iterable[int]) -> list[RawMessage]:
        sent = []
        for raw in real(session, uids):
            if raw.uid == changed:  # The job fetches INBOX alone, and nothing else runs.
                data = raw.data.replace(b"\r\n\r\n", b"\r\nX-Rebuilt: yes\r\n\r\n", 1)
                raw = RawMessage(raw.uid, raw.flags, len(data), data)
            sent.append(raw)
        return sent

    monkeypatch.setattr(FakeImapSession, "fetch_messages", rebuilt)
    app = app_on(demo)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await open_bulk(pilot, app)
        await pick(pilot, app, "years", index)
        await pick(pilot, app, "actions", 2)
        await review(pilot, app)
        await type_and_enter(pilot, "DELETE")
        await until(pilot, lambda: not isinstance(app.screen, BulkScreen | ReviewScreen), "start")
        await until(pilot, lambda: writing.KIND not in app.jobs, "the archive & delete", 120)
        await settle(pilot)
        said = notes(app)
    assert changed in server_uids(demo, "INBOX")
    assert any(text is not None and text.endswith(" · 1 failed") for text in progress)
    (note,) = [each for each in said if each.startswith("Archive & delete: ")]
    assert "; 1 failed (1 because the server's copy has other bytes than your vault's" in note


def an_archived_message(demo: DemoMailbox) -> tuple[int, int]:
    """Find a message of the work account's INBOX that the vault holds, by the newest year that
    has one.

    Returns:
        The year's place in the dialog's row of years, and the message's UID.
    """
    with opened(demo) as (cache, vault_db):
        archived = {
            uid
            for (uid,) in vault_db.execute(
                "SELECT m.uid FROM messages m JOIN folders f ON f.id = m.folder_id "
                "WHERE f.account = ? AND f.name = 'INBOX'",
                (WORK,),
            )
        }
        for index, (year, _) in enumerate(years(cache, WORK, folder="INBOX", tz=UTC)):
            span = year_range(year, UTC)
            in_year = {
                uid
                for (uid,) in cache.execute(
                    "SELECT s.uid FROM server_messages s JOIN folders f ON f.id = s.folder_id "
                    "WHERE f.account = ? AND f.name = 'INBOX' AND s.present = 1 "
                    "AND s.internal_date >= ? AND s.internal_date < ?",
                    (WORK, span.after, span.before),
                )
            }
            if in_year & archived:
                return index, min(in_year & archived)
    raise AssertionError("no year of the demo's INBOX has archived mail")


async def test_a_login_the_server_refused_stops_the_review_before_any_login(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delete action's review of an account whose password the server refused says so, in the
    reader's words, logs nothing in, and starts nothing (#151)."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await open_bulk(pilot, app)
        monkeypatch.setattr(app.logins, "refuses", lambda account: True)
        logins: list[str] = []
        monkeypatch.setattr(app.logins, "log_in", lambda account, **_: logins.append(account.id))
        await pick(pilot, app, "actions", 1)
        screen = await review(pilot, app)
        problem = screen.review.problem
    assert problem is not None and problem.startswith("Can't check the server: ")
    assert not screen.review.startable and logins == []


async def test_d_in_explorer_reviews_the_groups_server_mail(demo_mailbox: DemoMailbox) -> None:
    """``D`` in Explorer's tree reviews archive & delete of the group under the cursor: the
    server's rows the List lists in it, as ``e`` takes them, titled by the group."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, WORK, "INBOX")
        await pilot.press("l", "v")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        assert app.focused is tree and tree.current is not None
        year = int(tree.current.path[0])
        await pilot.press("D")
        await until(pilot, lambda: isinstance(app.screen, ReviewScreen), "the review")
        await settle(pilot, jobs=False)
        screen = app.screen
        assert isinstance(screen, ReviewScreen)
    span = year_range(year, UTC)
    with opened(demo_mailbox) as (cache, _):
        wanted = {
            row
            for (row,) in cache.execute(
                "SELECT s.id FROM server_messages s JOIN folders f ON f.id = s.folder_id "
                "WHERE f.account = ? AND f.name = 'INBOX' AND s.present = 1 "
                "AND s.internal_date >= ? AND s.internal_date < ?",
                (WORK, span.after, span.before),
            )
        }
    request = screen.review.request
    assert request.ids is not None and set(request.ids) == wanted
    assert request.label == f"{year} · Work"
    assert screen.review.plan is not None and screen.review.plan.matched == len(wanted)


# --- What the review counted is what the run takes -------------------------------------------


def synced(demo: DemoMailbox) -> None:
    """Sync the work account into the header cache, as a sync behind the review would: the
    live watcher's, the periodic one, or ``mail-archive sync`` in another terminal."""
    server = demo.servers[WORK]
    cache_path = demo.backends.data_dir / CACHE_FILE
    with closing(connect(cache_path, CACHE)) as cache, server.connect() as reader:
        sync_account(reader, cache, WORK)


def arrives(demo: DemoMailbox) -> None:
    """New mail comes into the work account's INBOX, dated inside every range picked here."""
    demo.servers[WORK].add_message("INBOX", ARRIVAL, internal_date=NOW - timedelta(hours=1))


#: The message that comes in while a review is open.
ARRIVAL = note(4242)


def arrived(demo: DemoMailbox) -> bool:
    """Whether the message that came in is still in INBOX."""
    with demo.servers[WORK].connect() as session:
        session.examine("INBOX")
        fetched = session.fetch_messages(session.search_all_uids())
    return any(raw.data == ARRIVAL for raw in fetched)


async def review_then_type(
    demo: DemoMailbox, action: Action, meanwhile: Callable[[DemoMailbox], None]
) -> tuple[Review, int, list[str]]:
    """Review a delete action of all of INBOX's mail, let something happen while the review is
    open, then type DELETE and wait for the job.

    Returns:
        The review, how many messages INBOX held before, and what the app's notes said.
    """
    app = app_on(demo)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await open_bulk(pilot, app)
        await pick(pilot, app, "presets", list(Preset).index(Preset.ALL))
        await pick(pilot, app, "actions", ACTIONS.index(action))
        screen = await review(pilot, app)
        before = len(server_uids(demo, "INBOX"))
        meanwhile(demo)
        await type_and_enter(pilot, "DELETE")
        await until(pilot, lambda: not isinstance(app.screen, BulkScreen | ReviewScreen), "start")
        await until(pilot, lambda: writing.KIND not in app.jobs, "the job", 120)
        await settle(pilot)
        said = notes(app)
    return screen.review, before, said


@pytest.mark.parametrize(
    ("action", "expunge"),
    [(Action.DELETE, False), (Action.DELETE, True), (Action.ARCHIVE_DELETE, False)],
    ids=["delete-to-trash", "delete-expunged", "archive-and-delete"],
)
async def test_mail_a_sync_brings_in_after_the_review_is_never_taken(
    demo: DemoMailbox, action: Action, expunge: bool
) -> None:
    """A message that comes in, and is synced, while the review is open, in a range with no
    end, is left on the server once DELETE is typed: the run takes the messages the review
    counted, every one, and nothing it never showed (#15's review, 2026-12-12)."""
    if expunge:
        expunging(demo)

    def meanwhile(demo: DemoMailbox) -> None:
        arrives(demo)
        synced(demo)

    shown, before, _ = await review_then_type(demo, action, meanwhile)
    assert shown.messages > 0
    assert arrived(demo)
    assert len(server_uids(demo, "INBOX")) == before + 1 - shown.messages
    if action is Action.DELETE:
        assert len(deleted_mail(demo)) == shown.messages


@pytest.mark.parametrize("action", [Action.DELETE, Action.ARCHIVE_DELETE])
async def test_a_folder_renumbered_and_synced_after_the_review_has_nothing_deleted(
    demo: DemoMailbox, action: Action
) -> None:
    """INBOX's UIDVALIDITY changes, and a sync sees it, while the review is open: once DELETE
    is typed nothing is deleted, since the UIDs the review counted may now name other mail
    (D9, invariant 4), and the note says so."""

    def meanwhile(demo: DemoMailbox) -> None:
        demo.servers[WORK].reset_uidvalidity("INBOX")
        synced(demo)

    shown, before, said = await review_then_type(demo, action, meanwhile)
    assert shown.messages > 0
    assert len(server_uids(demo, "INBOX")) == before
    assert deleted_mail(demo) == []
    assert "renumbered" in said[-1] and "review it again" in said[-1]


def bulk_delete_killed_after_a_batch(demo: DemoMailbox) -> tuple[int, int]:
    """Start a Bulk Delete of the work account's INBOX, as the app would, and kill it after its
    first batch of five, leaving its job active in the journal.

    Returns:
        The job's id, and how many messages it journaled.
    """
    account = next(each for each in config_of(demo.backends).accounts if each.id == WORK)
    vault = open_vault(demo.vault_root)
    server = demo.servers[WORK]
    with opened(demo) as (cache, vault_db):
        trash = trash_folder(cache, WORK)
        plan = start_plain_delete(
            vault,
            vault_db,
            cache,
            WORK,
            selected_rows(cache, WORK, folder="INBOX"),
            host=account.host,
            port=account.port,
            username=account.username,
            server_delete=TRASH,
            trash=trash,
            folder="INBOX",
        )
        assert plan.job is not None

        def kill(done: int, total: int) -> None:
            raise Killed

        with server.connect_writable() as writer:
            remover = Remover(writer, cache, WORK, server_delete=TRASH, trash=trash)
            with pytest.raises(Killed):
                run_plain_delete(
                    remover, cache, vault, vault_db, plan, bodies=None, progress=kill, batch_size=5
                )
        assert job_summary(vault_db, plan.job.id).job.state is JobState.ACTIVE
        return plan.job.id, plan.messages


async def test_a_bulk_delete_killed_midway_is_in_the_banner_and_resume_finishes_it(
    demo: DemoMailbox,
) -> None:
    """Bulk Delete is a journaled job (D9, invariant 6): killed after its first batch, it shows in
    the recovery banner at the next start, as a Delete; ``r`` carries it on, and the job
    finishes, every message written down once in the deleted-mail bin."""
    job_id, journaled = bulk_delete_killed_after_a_batch(demo)
    assert len(deleted_mail(demo)) == 5
    app = app_on(demo)
    async with app.run_test(size=SIZE) as pilot:
        await until(pilot, lambda: isinstance(app.screen, RecoveryBanner), "the banner")
        await settle(pilot, jobs=False)
        assert f"Delete · {WORK} · INBOX · to Trash" in "\n".join(screen_text(app))
        await pilot.press("r")
        await until(pilot, lambda: not isinstance(app.screen, RecoveryBanner), "the banner gone")
        await until(pilot, lambda: writing.KIND not in app.jobs, "the resume", 120)
        await settle(pilot)
        said = notes(app)[-1]
    assert said.startswith("Deleted: ") and "deleted-mail bin" in said
    with opened(demo) as (_, vault_db):
        summary = job_summary(vault_db, job_id)
        uids = {
            uid
            for (uid,) in vault_db.execute("SELECT uid FROM job_items WHERE job_id = ?", (job_id,))
        }
    assert summary.job.state is JobState.DONE and summary.items == {"done": journaled}
    rows = deleted_mail(demo)
    assert len(rows) == journaled and {row[2] for row in rows} == uids
    assert not uids & set(server_uids(demo, "INBOX"))


# --- The review's steps, as #15's review of 2026-12-12 probed them ----------------------------


def at_once(app: MailArchiveApp, *keys: tuple[str, str | None]) -> None:
    """Post keys as a terminal sends them when they come in one read: no wait between them."""
    driver = app._driver
    assert driver is not None
    for key, char in keys:
        event = events.Key(key, char)
        event.set_sender(app)
        driver.send_message(event)


def screens(app: MailArchiveApp) -> list[str]:
    """The screens on the app's stack, by class."""
    return [type(each).__name__ for each in app.screen_stack]


async def test_d_from_the_sidebar_reviews_nothing_the_screen_hides(
    demo_mailbox: DemoMailbox,
) -> None:
    """``D`` with the sidebar focused, while Explorer's tree hides the list, reviews nothing:
    never the hidden list's cursor; the note says where ``D`` works."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, WORK, "INBOX")
        await pilot.press("l")
        await settle(pilot)
        await pilot.press("v")
        await settle(pilot)
        assert app._tree_shown()
        await pilot.press("h")
        await settle(pilot)
        assert app.focused is app.query_one(Sidebar)
        await pilot.press("D")
        await pilot.pause(0.3)
        await settle(pilot, jobs=False)
        assert screens(app) == ["MainScreen"] and not app._reviewing
        assert notes(app)[-1].startswith("D works on the list's selection or message")


@pytest.mark.parametrize("expunge", [False, True], ids=["to-trash", "expunged"])
async def test_deletes_review_says_vault_mail_reads_server_copy_in_trash_until_it_is_emptied(
    demo: DemoMailbox, expunge: bool
) -> None:
    """Delete's review in trash mode never says the vault's copies become only copy at once:
    they read "server copy in Trash" until Trash is emptied (D9, invariant 3; D10); when the
    account expunges, they are only copy at once."""
    if expunge:
        expunging(demo)
    app = app_on(demo)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await open_bulk(pilot, app)
        await pick(pilot, app, "presets", list(Preset).index(Preset.ALL))
        await pick(pilot, app, "actions", ACTIONS.index(Action.DELETE))
        screen = await review(pilot, app)
        text = " ".join(str(each.render()) for each in screen.query(Static))
    assert screen.review.plain is not None and screen.review.plain.in_vault > 0
    stays = f"{screen.review.plain.in_vault:,} in your vault: each stays there,"
    if expunge:
        assert f"{stays} as ⊘ only copy at once" in text
    else:
        assert f"{stays} with server copy in Trash; ⊘ only copy once Trash is emptied" in text
        assert "as ⊘ only copy" not in text


def gate_the_review_login(
    monkeypatch: pytest.MonkeyPatch, gate: threading.Event, sent: list[bool]
) -> None:
    """Have the review's login find another login of the account on its way, and wait for
    that one's answer until the gate opens; keep each login the review sends."""
    asked: list[bool] = []
    real = live.Logins.log_in
    real_refuses = live.Logins.refuses

    def log_in(self: live.Logins, account: object, *, waits: bool = True) -> object:
        if not asked:
            asked.append(waits)
            raise LoginInFlight("another login of the account is on its way")
        sent.append(waits)
        return real(self, account, waits=waits)  # type: ignore[arg-type]

    def refuses(self: live.Logins, account: object) -> bool:
        if asked:  # Waiting for the login on its way.
            gate.wait(20)
        return real_refuses(self, account)  # type: ignore[arg-type]

    monkeypatch.setattr(live.Logins, "log_in", log_in)
    monkeypatch.setattr(live.Logins, "refuses", refuses)


async def test_esc_while_deletes_review_waits_to_log_in_sends_no_login_and_shows_nothing(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``Esc`` on the first step while Delete's review waits for another login of the account
    closes the step and cancels the review: its own login is never sent, and no review shows
    over the main screen (criterion 4)."""
    gate, sent = threading.Event(), []
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await open_bulk(pilot, app)
        await pick(pilot, app, "actions", ACTIONS.index(Action.DELETE))
        gate_the_review_login(monkeypatch, gate, sent)
        await pilot.press("enter")
        await until(pilot, lambda: "Reviewing…" in count_line(app), "the review asked for")
        await pilot.press("escape")
        await until(pilot, lambda: screens(app) == ["MainScreen"], "the step closed")
        gate.set()
        await until(pilot, lambda: not app._reviewing, "the review dropped")
        await settle(pilot, jobs=False)
        assert screens(app) == ["MainScreen"]
    assert sent == []


async def test_the_first_step_takes_no_pick_while_its_review_is_made(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While its review is made, the first step says "Reviewing…" and takes no pick: keys
    change nothing, so the review that shows is of what the step showed; back from it, the step
    takes picks again."""
    gate, sent = threading.Event(), []
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        screen = await open_bulk(pilot, app)
        await pick(pilot, app, "actions", ACTIONS.index(Action.DELETE))
        picked = screen.choice
        assert picked is not None
        gate_the_review_login(monkeypatch, gate, sent)
        await pilot.press("enter")
        await until(pilot, lambda: "Reviewing…" in count_line(app), "the review asked for")
        await pilot.press("tab", "right", "right", "enter")
        await pilot.pause(0.2)
        assert screen.choice == picked and app.screen is screen
        gate.set()
        shown = await review_shown(pilot, app)
        assert shown.review.words == picked.picked.words
        assert shown.review.action is Action.DELETE and len(sent) == 1
        await pilot.press("escape")
        await until(pilot, lambda: app.screen is screen, "back to the first step")
        await until(pilot, lambda: "selected" in count_line(app), "the count again")
        assert not any(each.disabled for each in screen.query(Choices))


async def review_shown(pilot: Pilot[None], app: MailArchiveApp) -> ReviewScreen:
    """Wait for a review to show."""
    await until(pilot, lambda: isinstance(app.screen, ReviewScreen), "the review")
    await settle(pilot, jobs=False)
    screen = app.screen
    assert isinstance(screen, ReviewScreen)
    return screen


async def test_two_enters_in_one_read_after_delete_start_one_job_and_crash_nothing(
    demo: DemoMailbox,
) -> None:
    """``DELETE`` typed in ``D``'s review, then ``Enter`` twice in one read: one job starts, the
    main screen stays, and nothing is dismissed twice."""
    app = app_on(demo)
    started = record_jobs(app)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, WORK, "INBOX")
        await pilot.press("l")
        await settle(pilot)
        await pilot.press("D")
        await review_shown(pilot, app)
        await pilot.press(*CONFIRM_WORD)
        await pilot.pause()
        at_once(app, ("enter", "\r"), ("enter", "\r"))
        await pilot.pause(0.5)
        await until(pilot, lambda: writing.KIND not in app.jobs, "the job", 120)
        await settle(pilot)
        assert screens(app) == ["MainScreen"]
    assert [job.words for job in started] == [clearing.WORDS]


async def test_two_rs_in_one_read_in_the_banner_resume_the_job_once(demo: DemoMailbox) -> None:
    """``r`` twice in one read in the recovery banner resumes the job once, and the main screen
    stays."""
    killed_after_a_batch(demo)
    app = app_on(demo)
    started = record_jobs(app)
    async with app.run_test(size=SIZE) as pilot:
        await until(pilot, lambda: isinstance(app.screen, RecoveryBanner), "the banner")
        await settle(pilot, jobs=False)
        await pilot.pause(0.1)
        at_once(app, ("r", "r"), ("r", "r"))
        await pilot.pause(0.5)
        await until(pilot, lambda: writing.KIND not in app.jobs, "the resume", 120)
        await settle(pilot)
        assert screens(app) == ["MainScreen"]
    assert len(started) == 1
