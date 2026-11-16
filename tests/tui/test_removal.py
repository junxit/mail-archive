"""Remove from vault in the TUI (#33): ``R`` asks first, and twice for the last copy, then moves
the message's files to the vault bin as a job; and the app purges the bin as it starts."""

from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta

from textual.pilot import Pilot

from mail_archive.config import remove_account
from mail_archive.core import bin as vault_bin
from mail_archive.core.listing import SERVER, VAULT, Row, Scope
from mail_archive.core.removal import Loss, RemovalPlan, VaultFile
from mail_archive.core.state import MessageState, Place
from mail_archive.core.sync import LOCK_DIR
from mail_archive.core.vault import BIN, open_vault, vault_lock
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.removing import Removal, last_copy
from mail_archive.tui.screens.removal import ConfirmLastCopy, ConfirmRemoval
from mail_archive.tui.widgets.message_list import MessageList
from tests.tui.helpers import SIZE, app_on, screen_text, settle
from tests.tui.test_actions import notes, until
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

    assert "folders" not in one and "Nothing changes on the server." in one
    assert "Your vault keeps this file for 3 folders, INBOX, Archive and Receipts: it leaves " in (
        three
    )
    assert "Its 2 files go to the vault bin, where they wait 30 days" in many
    assert "these files for 7 folders, F0, F1, F2, F3, F4 and 2 more:" in many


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
