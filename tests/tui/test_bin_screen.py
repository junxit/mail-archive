"""The vault bin's screen in the TUI (#128): ``g b`` lists what left the vault, ``Enter`` puts
the entry under the cursor back, and ``p`` and ``P`` purge what is due or the whole bin, each
after a confirmation and as a job under the vault's lock. While a bin job runs, each says so and
asks nothing (#226)."""

from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from rich.cells import cell_len
from textual.pilot import Pilot
from textual.widgets import OptionList

from mail_archive.core import bin as vault_bin
from mail_archive.core.db import transaction
from mail_archive.core.listing import SERVER, Scope
from mail_archive.core.state import Place
from mail_archive.core.sync import LOCK_DIR
from mail_archive.core.vault import BIN, MAILDIR, Vault, open_vault, vault_lock
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import removing
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.screens import bin as screen_bin
from mail_archive.tui.screens.bin import BinScreen, ConfirmPurge, ConfirmRestore
from mail_archive.tui.screens.removal import ConfirmRemoval
from mail_archive.tui.text import size
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.work import Job, Reporter
from tests.core.test_bin import Crash, crash, fail, out_of_sight
from tests.tui.helpers import (
    NARROW_SIZE,
    SIZE,
    app_on,
    config_of,
    screen_text,
    settle,
    unwrapped,
)
from tests.tui.test_actions import Recorder, notes, until
from tests.tui.test_removal import entries, to_row, to_scope

ESC = chr(0x1B)
BEL = chr(0x07)
RLO = chr(0x202E)
LRI = chr(0x2066)

#: Fixed removal times, so the screen's dates draw the same on every run (the snapshot).
REMOVED = (datetime(2026, 9, 20, 14, 3, tzinfo=UTC), datetime(2026, 8, 2, 9, 15, tzinfo=UTC))


@pytest.fixture(autouse=True)
def no_purge_at_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """The app's purge as it starts is #33's, and has its tests there. It is off here, so each
    test's bin keeps what it put there, however long ago that was removed."""
    monkeypatch.setattr(removing, "purge_at_start", lambda *args, **options: None)


def vault_of(demo: DemoMailbox) -> Vault:
    """The demo's vault."""
    return open_vault(demo.vault_root)


def remove_rows(demo: DemoMailbox, *whens: datetime) -> list[vault_bin.Entry]:
    """Move the vault's first files to the bin, one for each time, as if removed then.

    Returns:
        Their entries, in the order the times were given.
    """
    vault = vault_of(demo)
    with closing(vault.open_db()) as vault_db:
        rows = [row for (row,) in vault_db.execute("SELECT id FROM messages ORDER BY id")]
        return [
            vault_bin.remove(vault, vault_db, row, now=when)
            for row, when in zip(rows, whens, strict=False)
        ]


def ages_ago(*days: int) -> tuple[datetime, ...]:
    """Times that many days before now, for the purge, which counts from the real clock."""
    now = datetime.now(UTC)
    return tuple(now - timedelta(days=each) for each in days)


def tripwires(demo: DemoMailbox, entry: vault_bin.Entry) -> tuple[Path, Path]:
    """Two vault files that no purge may touch: one at the path the entry had in the vault,
    which the purge must not take for the entry's file, and one of another message.

    Returns:
        Both paths.
    """
    at_home = demo.vault_root / entry.path
    at_home.parent.mkdir(parents=True, exist_ok=True)
    at_home.write_bytes(b"From: nobody@example.com\r\nSubject: not in the bin\r\n\r\nStay.\r\n")
    with closing(vault_of(demo).open_db()) as vault_db:
        account, folder, name = vault_db.execute(
            "SELECT m.account, f.path, m.file_name FROM messages m "
            "JOIN folders f ON f.id = m.folder_id ORDER BY m.id LIMIT 1"
        ).fetchone()
    other = demo.vault_root / MAILDIR / account / folder / "cur" / name
    assert other.is_file()
    return at_home, other


def text(app: MailArchiveApp) -> str:
    """What the screen shows, as one string."""
    return "\n".join(screen_text(app))


def total(app: MailArchiveApp) -> str:
    """What the bin screen shows as its total, as one line: for an empty bin it names the bin's
    directory, whose length moves where the line wraps (#313)."""
    return unwrapped(app, app.screen.query_one("#bin-total"))


async def open_bin(pilot: Pilot[None], app: MailArchiveApp) -> BinScreen:
    """Press ``g b``, wait for the bin screen, and let it be drawn.

    Returns:
        The screen.
    """
    await pilot.press("g", "b")
    await until(pilot, lambda: isinstance(app.screen, BinScreen), "the bin screen")
    await settle(pilot)
    screen = app.screen
    assert isinstance(screen, BinScreen)
    return screen


async def asked(pilot: Pilot[None], app: MailArchiveApp, kind: type) -> None:
    """Wait for a confirmation to show, and to be drawn, after which its Enter says yes."""
    await until(pilot, lambda: isinstance(app.screen, kind), kind.__name__)
    await settle(pilot)


async def worked(pilot: Pilot[None], app: MailArchiveApp) -> None:
    """Wait for the bin's job, and the read of the bin that follows it, to finish."""
    await until(pilot, lambda: "bin" not in app.jobs, "the vault bin's job")
    await settle(pilot)


def item_of(
    *, path: str | None = None, sender: str | None = None, subject: str | None = None
) -> removing.BinItem:
    """One entry of the bin, for the tests that draw a row without a vault."""
    entry = vault_bin.Entry(
        id=7,
        reason=vault_bin.Reason.REMOVED,
        state=vault_bin.HELD,
        account="work",
        path=path or f"{MAILDIR}/work/INBOX/cur/1-7:2,S.eml",
        size=1234,
        sha256="ab" * 32,
        removed_at=int(REMOVED[0].timestamp()),
    )
    return removing.BinItem(
        entry, sender=sender, subject=subject, purge_after=entry.removed_at + 30 * 86_400
    )


def contents(*items: removing.BinItem, more: int = 0) -> removing.BinContents:
    """What the bin holds, for the tests that draw the screen without a vault.

    Args:
        *items: The entries it lists.
        more: How many entries it holds beyond them.
    """
    return removing.BinContents(
        items=items,
        entries=len(items) + more,
        bytes=sum(item.entry.size for item in items),
        due=len(items),
        everything=len(items) + more,
        days=30,
        where=Path("/v/.bin"),
    )


def run_job(
    demo: DemoMailbox, body: Callable[..., None], **options: object
) -> list[tuple[str, str]]:
    """Run a bin job's body on its own, as the app runs it on a thread worker.

    Returns:
        What it said, each with its severity.
    """
    recorder = Recorder()
    reporter = Reporter(recorder, Job("bin", "The vault bin"))  # type: ignore[arg-type]
    body(reporter, demo.backends, config_of(demo.backends), **options)
    return recorder.notes


# --- Listing ----------------------------------------------------------------------------------


async def test_the_bin_screen_lists_every_entry_newest_first(demo_mailbox: DemoMailbox) -> None:
    """``g b`` lists each entry with its id, when it was removed and why, its size and purge
    date, its path, and its sender and subject, the newest first, then what the bin holds in
    all (acceptance criterion 1)."""
    older, newer = remove_rows(demo_mailbox, REMOVED[1], REMOVED[0])
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        screen = await open_bin(pilot, app)
        shown = text(app)
        assert [item.entry.id for item in screen.contents.items] == [newer.id, older.id]
        assert f"{newer.id}  Sun, Sep 20, 2026, 2:03 PM  removed from the vault" in shown
        assert f"{size(newer.size)}, purged after Oct 20, 2026" in shown
        assert f"{older.id}  Sun, Aug 2, 2026, 9:15 AM  removed from the vault" in shown
        assert f"{size(older.size)}, purged after Sep 1, 2026" in shown
        for entry in (older, newer):
            assert entry.path in shown
            sender, subject = vault_bin.describe(vault_of(demo_mailbox), entry)
            assert sender is not None and subject is not None
            assert f"{sender}: {subject}" in shown
        assert f"2 entries, {size(older.size + newer.size)}, kept for 30 days each." in shown
        assert "enter put it back" in shown and "p purge what is due" in shown


async def test_the_bin_screen_says_when_the_bin_is_empty(demo_mailbox: DemoMailbox) -> None:
    """With nothing removed, the screen opens all the same and names the empty bin."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        screen = await open_bin(pilot, app)
        assert screen.contents.items == ()
        assert "is empty" in total(app)
        await pilot.press("escape")
        await settle(pilot)
        assert not isinstance(app.screen, BinScreen)


async def test_the_screen_opens_once(demo_mailbox: DemoMailbox) -> None:
    """``g b`` with the screen open leaves the one screen there, rather than stacking another."""
    remove_rows(demo_mailbox, REMOVED[0])
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        screen = await open_bin(pilot, app)
        await pilot.press("g", "b")  # The chord's keys belong to the screen now, not the app.
        await settle(pilot)
        assert app.screen is screen
        assert sum(isinstance(each, BinScreen) for each in app.screen_stack) == 1


async def test_an_entry_a_crash_left_mid_move_says_so(demo_mailbox: DemoMailbox) -> None:
    """An entry left between a restore's two transactions is listed as it is, as ``bin list``
    lists it, as being restored rather than moved into the bin (#149), and the reading settles
    nothing."""
    (entry,) = remove_rows(demo_mailbox, REMOVED[0])
    with closing(vault_of(demo_mailbox).open_db()) as vault_db, transaction(vault_db):
        vault_db.execute("UPDATE bin SET state = 'restoring' WHERE id = ?", (entry.id,))
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await open_bin(pilot, app)
        assert "being restored when mail-archive stopped" in text(app)
    (still,) = entries(demo_mailbox)
    assert still.state == vault_bin.RESTORING


@pytest.mark.parametrize("state", ["moving", "restoring"])
async def test_enter_on_an_entry_a_crash_left_mid_move_asks_nothing(
    state: str, demo_mailbox: DemoMailbox
) -> None:
    """``Enter`` on such an entry asks nothing and changes nothing: ``core.bin.restore`` would
    settle the move first, which can take the entry out of the bin, so the question's "its file
    goes back, byte for byte" wouldn't be what happened (#147). It says which move it was, as
    the row does (#149)."""
    (entry,) = remove_rows(demo_mailbox, REMOVED[0])
    with closing(vault_of(demo_mailbox).open_db()) as vault_db, transaction(vault_db):
        vault_db.execute("UPDATE bin SET state = ? WHERE id = ?", (state, entry.id))
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await open_bin(pilot, app)
        await pilot.press("enter")
        await settle(pilot)
        assert isinstance(app.screen, BinScreen)
        assert not isinstance(app.screen, ConfirmRestore)
        assert "bin" not in app.jobs
        moved = "moved" if state == "moving" else "restored"
        assert notes(app)[-1] == (
            f"Entry {entry.id} was being {moved} when mail-archive stopped, so it can't be put "
            "back from here: mail-archive doctor reports it, and the next mail-archive bin "
            "command settles the move, which can take it out of the bin."
        )
    (still,) = entries(demo_mailbox)
    assert still.state == state
    assert (demo_mailbox.vault_root / entry.location).is_file()


async def test_enter_on_an_entry_whose_purge_was_cut_short_puts_it_back(
    demo_mailbox: DemoMailbox,
) -> None:
    """An entry a crash left mid-purge does go back from here: the restore settles that purge
    by holding its file back, whole, rather than deleting it, so what the question says happens,
    and the note says the file was held back (#147)."""
    (entry,) = remove_rows(demo_mailbox, REMOVED[0])
    data = (demo_mailbox.vault_root / entry.location).read_bytes()
    with closing(vault_of(demo_mailbox).open_db()) as vault_db, transaction(vault_db):
        vault_db.execute("UPDATE bin SET state = 'purging' WHERE id = ?", (entry.id,))
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await open_bin(pilot, app)
        assert "left mid-purge" in text(app)
        await pilot.press("enter")
        await asked(pilot, app, ConfirmRestore)
        await pilot.press("enter")
        await worked(pilot, app)
        assert isinstance(app.screen, BinScreen)
        assert app.screen.contents.items == ()
        assert any("its file was held back, not deleted" in note for note in notes(app))
    assert entries(demo_mailbox) == []
    assert (demo_mailbox.vault_root / entry.path).read_bytes() == data


async def test_enter_on_a_cut_short_purge_that_cant_be_looked_at_says_so(
    demo_mailbox: DemoMailbox,
) -> None:
    """While a half-purged entry's place in the bin can't be looked at, the restore ``Enter``
    asks for is refused and changes nothing, and the note says the entry was left mid-purge and
    its place can't be looked at or flushed, as a failed flush leaves one too (#284), not that it
    was being moved, nor that its file is in neither place or both (#149, and #174's review)."""
    (entry,) = remove_rows(demo_mailbox, REMOVED[0])
    data = (demo_mailbox.vault_root / entry.location).read_bytes()
    with closing(vault_of(demo_mailbox).open_db()) as vault_db, transaction(vault_db):
        vault_db.execute("UPDATE bin SET state = 'purging' WHERE id = ?", (entry.id,))
    app = app_on(demo_mailbox)
    with out_of_sight(demo_mailbox.vault_root / BIN / str(entry.id)):
        async with app.run_test(size=SIZE, notifications=True) as pilot:
            await settle(pilot)
            await open_bin(pilot, app)
            await pilot.press("enter")
            await asked(pilot, app, ConfirmRestore)
            await pilot.press("enter")
            await worked(pilot, app)
            said = notes(app)[-1]
    assert said == (
        f"Can't put it back: entry {entry.id} was left mid-purge, and its place in the bin can't "
        "be looked at or flushed: see mail-archive doctor"
    )
    assert [each.state for each in entries(demo_mailbox)] == [vault_bin.PURGING]
    assert (demo_mailbox.vault_root / entry.location).read_bytes() == data
    assert not (demo_mailbox.vault_root / entry.path).exists()


def unflushed_purge(demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch) -> list[vault_bin.Entry]:
    """Purge the whole bin with the flush after each delete failing, as on a failing disk: each
    entry's file is deleted, and the entry left mid-purge (#201).

    Returns:
        The entries so left, as the purge left them.
    """
    vault = vault_of(demo)
    with closing(vault.open_db()) as vault_db, monkeypatch.context() as patch:
        patch.setattr(vault_bin, "full_fsync", fail)  # _delete()'s, after its delete.
        report = vault_bin.purge(vault, vault_db, older_than=timedelta(0))
    left = [each for each in entries(demo) if each.state == vault_bin.PURGING]
    assert [each.id for each, _ in report.unflushed] == [each.id for each in left]
    return left


async def test_an_entry_a_failed_flush_left_mid_purge_says_so_not_that_mail_archive_stopped(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A purge whose delete couldn't be flushed leaves its entry mid-purge, its file gone, though
    mail-archive didn't stop: the row says the entry was left mid-purge, as ``bin list`` does,
    and the screen nowhere says mail-archive stopped; reading settles nothing (#284, acceptance
    criterion 1)."""
    remove_rows(demo_mailbox, REMOVED[0])
    (left,) = unflushed_purge(demo_mailbox, monkeypatch)
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        screen = await open_bin(pilot, app)
        (item,) = screen.contents.items
        row = screen._entry(item).plain
        shown = text(app)
    assert row.splitlines()[1].endswith(", left mid-purge")
    assert "left mid-purge" in shown and "mail-archive stopped" not in shown
    assert [(each.id, each.state) for each in entries(demo_mailbox)] == [
        (left.id, vault_bin.PURGING)
    ]


def held_back_by_a_removal(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> tuple[vault_bin.Entry, vault_bin.Entry]:
    """Cut a purge of the older entry short, then remove another file, whose removal holds the
    first back as it starts, and marks it so (#180).

    Returns:
        The entry held back, as the crash left it, then the other.
    """
    (cut,) = remove_rows(demo, REMOVED[1])
    cut_short_purge(demo, monkeypatch, cut)
    (other,) = remove_rows(demo, REMOVED[0])
    assert [(each.state, each.purge_cut_short) for each in entries(demo)] == [
        (vault_bin.HELD, True),
        (vault_bin.HELD, False),
    ]
    return cut, other


async def test_an_entry_held_back_when_its_purge_was_cut_short_says_so(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entry whose purge a crash cut short, which a removal held back as it started, is
    listed as held back when its purge was cut short, as ``bin list`` lists it, and the other
    entry isn't (#180, acceptance criterion 3)."""
    cut, other = held_back_by_a_removal(demo_mailbox, monkeypatch)
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        screen = await open_bin(pilot, app)
        rows = {item.entry.id: screen._entry(item).plain for item in screen.contents.items}
        shown = text(app)
    assert rows[cut.id].splitlines()[1].endswith(", held back when its purge was cut short")
    assert "cut short" not in rows[other.id]
    assert "held back when its purge was cut short" in shown


def test_the_vault_bin_screen_with_an_entry_held_back(
    demo_mailbox: DemoMailbox,
    monkeypatch: pytest.MonkeyPatch,
    snap_compare: Callable[..., bool],
) -> None:
    """At 80×24, the row of an entry held back when its purge was cut short says so, wrapped
    within the box, below the newer entry's (#180)."""
    held_back_by_a_removal(demo_mailbox, monkeypatch)

    async def show_the_bin(pilot: Pilot[None]) -> None:
        app = pilot.app
        assert isinstance(app, MailArchiveApp)
        await settle(pilot)
        await open_bin(pilot, app)

    assert snap_compare(app_on(demo_mailbox), terminal_size=NARROW_SIZE, run_before=show_the_bin)


def test_the_screen_lists_the_newest_entries_and_counts_the_rest(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past :data:`~mail_archive.tui.removing.MAX_LISTED`, the newest entries are listed and
    the rest only counted, so no bin makes the screen read every file."""
    older, newer = remove_rows(demo_mailbox, REMOVED[1], REMOVED[0])
    monkeypatch.setattr(removing, "MAX_LISTED", 1)

    contents = removing.read_bin(demo_mailbox.backends, config_of(demo_mailbox.backends))

    assert [item.entry.id for item in contents.items] == [newer.id]
    assert (contents.entries, contents.more) == (2, 1)
    assert contents.bytes == older.size + newer.size
    total = BinScreen(contents, tz=UTC)._total().plain
    assert "The 1 newest show; mail-archive bin list shows them all." in total


def test_the_purge_dates_are_the_entries_own(demo_mailbox: DemoMailbox) -> None:
    """What the screen shows as a purge date is what the entry says, so the screen and
    ``bin list`` agree."""
    made = remove_rows(demo_mailbox, *ages_ago(40, 2))

    contents = removing.read_bin(demo_mailbox.backends, config_of(demo_mailbox.backends))

    shown = {item.entry.id: item.purge_after for item in contents.items}
    for entry in made:
        assert shown[entry.id] == int(entry.purge_after(timedelta(days=30)).timestamp())


# --- Untrusted text (D20) ---------------------------------------------------------------------


def test_the_screen_draws_a_hostile_path_sender_and_subject_as_safe_text() -> None:
    """A path, sender and subject holding control and bidirectional characters and line breaks
    reach the screen inert, each field on one line (acceptance criterion 6, D20)."""
    item = item_of(
        path=f"{MAILDIR}/work/INBOX/cur/evil{RLO}{ESC}[2J\nforged:2,S.eml",
        sender=f"Mallory{RLO}{ESC}]0;owned{BEL} <m@example.com>",
        subject=f"red{ESC}[31m{LRI}\r\nforged",
    )

    lines = BinScreen(contents(item), tz=UTC)._entry(item).plain.split("\n")

    assert len(lines) == 4
    for line in lines:
        assert ESC not in line and RLO not in line and LRI not in line and BEL not in line
    # What is left reads as plain text: the escape and the bell that would have made it a
    # command sequence are gone, and each line break has become a space.
    assert lines[2].endswith(f"{MAILDIR}/work/INBOX/cur/evil[2J forged:2,S.eml")
    assert lines[3].endswith("Mallory]0;owned <m@example.com>: red[31m forged")


def test_a_header_of_any_length_cant_grow_the_screens_layout() -> None:
    """``describe()`` reads up to 64 KB of a file's headers: the rows and the questions cut each
    sender, subject and path to a bounded width, so neither the lines a row takes nor their
    cells grow with the header's length."""
    huge = item_of(
        path=f"{MAILDIR}/work/" + "folder/" * 2_000 + "cur/1-7:2,S.eml",
        sender="Theo " * 20_000,
        subject="Catching up " * 10_000,
    )
    plain = item_of(sender="Theo <theo@example.test>", subject="Catching up")

    rows = [BinScreen(contents(each), tz=UTC)._entry(each) for each in (huge, plain)]

    # The widest a row can be: its indent, and either a path or a sender and a subject.
    widest = 4 + max(screen_bin.PATH_CELLS, 2 * screen_bin.TEXT_CELLS + len(": "))
    for row in rows:
        lines = row.plain.split("\n")
        assert len(lines) == 4
        assert max(cell_len(line) for line in lines) <= widest
    # The long one is cut, not wrapped: each field ends in the ellipsis at its own width.
    huge_lines = rows[0].plain.split("\n")
    assert cell_len(huge_lines[2].strip()) == screen_bin.PATH_CELLS
    assert huge_lines[2].endswith("…")
    assert cell_len(huge_lines[3].strip()) == 2 * screen_bin.TEXT_CELLS + 2  # "sender: subject"
    assert huge_lines[3].count("…") == 2
    # Both questions about it are bounded the same way.
    asked = screen_bin._message(huge).plain.split("\n")
    assert len(asked) == 2
    assert max(cell_len(line) for line in asked) <= len("from ") + screen_bin.TEXT_CELLS
    where = ConfirmRestore(huge)._what_happens().plain.split("\n")
    assert len(where) == 3
    assert cell_len(where[1].strip()) == screen_bin.PATH_CELLS and where[1].endswith("…")


async def test_a_hostile_path_and_subject_never_reach_the_terminal(
    demo_mailbox: DemoMailbox,
) -> None:
    """The same entry, drawn by the running app: nothing of it reaches the screen that a
    terminal would act on (acceptance criterion 6, D20)."""
    (entry,) = remove_rows(demo_mailbox, REMOVED[0])
    hostile = f"{MAILDIR}/work/INBOX/cur/evil{RLO}{ESC}[2J\nforged:2,S.eml"
    waiting = demo_mailbox.vault_root / BIN / str(entry.id) / hostile
    waiting.parent.mkdir(parents=True, exist_ok=True)
    waiting.write_bytes(
        f"From: Mallory{RLO} <m@example.com>\r\nSubject: red{ESC}[31m\r\n\r\nHello.\r\n".encode()
    )
    with closing(vault_of(demo_mailbox).open_db()) as vault_db, transaction(vault_db):
        vault_db.execute("UPDATE bin SET path = ? WHERE id = ?", (hostile, entry.id))
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await open_bin(pilot, app)
        shown = text(app)
    assert ESC not in shown and RLO not in shown
    assert "evil[2J forged:2,S.eml" in shown
    assert "Mallory <m@example.com>: red[31m" in shown


@pytest.mark.parametrize("size", [NARROW_SIZE, SIZE], ids=["80x24", "120x40"])
def test_the_vault_bin_screen(
    size: tuple[int, int], demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]
) -> None:
    """The bin screen over the main screen, with two entries (acceptance criterion 1); at 80
    columns, a row's sender and subject wrap, and the keys still fit on their line (#226)."""
    remove_rows(demo_mailbox, REMOVED[1], REMOVED[0])

    async def show_the_bin(pilot: Pilot[None]) -> None:
        app = pilot.app
        assert isinstance(app, MailArchiveApp)
        await settle(pilot)
        await open_bin(pilot, app)

    assert snap_compare(app_on(demo_mailbox), terminal_size=size, run_before=show_the_bin)


@pytest.mark.parametrize(
    ("key", "question"), [("enter", ConfirmRestore), ("P", ConfirmPurge)], ids=["restore", "purge"]
)
def test_the_bin_screens_questions(
    key: str, question: type, demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]
) -> None:
    """``Enter`` on the newest entry, and ``P``, at 80×24: each question shows whole, down to
    its keys (#226)."""
    remove_rows(demo_mailbox, REMOVED[1], REMOVED[0])

    async def ask(pilot: Pilot[None]) -> None:
        app = pilot.app
        assert isinstance(app, MailArchiveApp)
        await settle(pilot)
        await open_bin(pilot, app)
        await pilot.press(key)
        await asked(pilot, app, question)

    assert snap_compare(app_on(demo_mailbox), terminal_size=NARROW_SIZE, run_before=ask)


async def test_at_24_rows_a_long_bin_keeps_its_total_keys_and_cursor_in_view(
    demo_mailbox: DemoMailbox,
) -> None:
    """At 80×24, a bin longer than the box has room for scrolls within its list: the total and
    the keys stay in view below it, each on one line, and so does the entry under the cursor,
    the oldest included (#226)."""
    made = remove_rows(demo_mailbox, *ages_ago(*range(1, 9)))  # Newest first, as listed.
    app = app_on(demo_mailbox)
    async with app.run_test(size=NARROW_SIZE, notifications=True) as pilot:
        await settle(pilot)
        await open_bin(pilot, app)
        for _ in made[1:]:
            await pilot.press("down")
        await settle(pilot)
        shown = screen_text(app)
    assert any(f"{len(made)} entries, " in line for line in shown)
    assert any(screen_bin._KEYS in line for line in shown)
    assert any(made[-1].path in line for line in shown)
    assert not any(made[0].path in line for line in shown)  # More than fits: the list scrolled.


# --- Putting one back -------------------------------------------------------------------------


async def test_restoring_an_entry_brings_back_the_same_bytes_and_row(
    demo_mailbox: DemoMailbox,
) -> None:
    """``R`` on a row in the vault, then ``Enter`` on its entry in the bin screen: the file's
    bytes and its ``vault.db`` row come back as ``bin restore`` brings them, and the list shows
    the message in the vault again (acceptance criterion 2)."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        row = await to_row(
            pilot, app, lambda row: row.kind == SERVER and row.state.place is Place.IN_VAULT
        )
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        await pilot.press("enter")
        await until(pilot, lambda: "remove" not in app.jobs, "the removal")
        await settle(pilot)
        (entry,) = entries(demo_mailbox)
        assert entry.message is not None
        data = (demo_mailbox.vault_root / entry.location).read_bytes()
        gone = app.query_one(MessageList).current
        assert gone is not None and gone.state.place is Place.SERVER_ONLY

        screen = await open_bin(pilot, app)
        assert [item.entry.id for item in screen.contents.items] == [entry.id]
        await pilot.press("enter")
        await asked(pilot, app, ConfirmRestore)
        assert "Put this message back in your vault?" in text(app)
        await pilot.press("enter")
        await worked(pilot, app)
        assert isinstance(app.screen, BinScreen)
        assert app.screen.contents.items == ()
        assert any(note.startswith("Back in your vault: ") for note in notes(app))
        await pilot.press("escape")
        await settle(pilot)
        back = app.query_one(MessageList).current
        assert back is not None and back.id == row.id and back.state.place is Place.IN_VAULT

    assert entries(demo_mailbox) == []
    assert (demo_mailbox.vault_root / entry.path).read_bytes() == data
    with closing(vault_of(demo_mailbox).open_db()) as vault_db:
        found = vault_db.execute(
            "SELECT file_name FROM messages WHERE id = ?", (entry.message_row,)
        ).fetchone()
    assert found is not None and found[0] == entry.path.rsplit("/", 1)[1]


async def test_a_refused_restore_says_why_and_changes_nothing(demo_mailbox: DemoMailbox) -> None:
    """A message at its path again can't come back, and the note says so; the entry and its
    file stay in the bin."""
    (entry,) = remove_rows(demo_mailbox, REMOVED[0])
    at_home = demo_mailbox.vault_root / entry.path
    at_home.parent.mkdir(parents=True, exist_ok=True)
    at_home.write_bytes(b"From: someone@example.com\r\n\r\nArchived again.\r\n")
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await open_bin(pilot, app)
        await pilot.press("enter")
        await asked(pilot, app, ConfirmRestore)
        await pilot.press("enter")
        await worked(pilot, app)
        assert any("a file is at its path again" in note for note in notes(app))
        assert isinstance(app.screen, BinScreen)
        assert [item.entry.id for item in app.screen.contents.items] == [entry.id]
    assert entries(demo_mailbox) == [entry]
    assert (demo_mailbox.vault_root / entry.location).is_file()


def test_a_restore_of_an_entry_that_went_says_so(demo_mailbox: DemoMailbox) -> None:
    """An entry another command restored or purged since the screen read it: the job changes
    nothing and says the bin has no such entry."""
    (entry,) = remove_rows(demo_mailbox, *ages_ago(1))
    item = removing.BinItem(entry, None, None, purge_after=entry.removed_at)
    with closing(vault_of(demo_mailbox).open_db()) as vault_db, transaction(vault_db):
        vault_db.execute("DELETE FROM bin WHERE id = ?", (entry.id,))

    said = run_job(demo_mailbox, removing.restore, item=item)

    assert said == [(f"Can't put it back: the vault bin has no entry {entry.id}", "error")]


def test_a_restore_says_which_purge_its_recovery_finished(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a purge whose delete couldn't be flushed, putting another entry back finishes that
    purge as its job starts, and the note says so after what it put back (#284, acceptance
    criterion 3)."""
    old, other = remove_rows(demo_mailbox, *ages_ago(40, 1))
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "full_fsync", fail)  # _delete()'s, after its delete.
        run_job(demo_mailbox, removing.purge, everything=False)
    item = removing.BinItem(other, None, "Catching up", purge_after=other.removed_at)

    said = run_job(demo_mailbox, removing.restore, item=item)

    assert said == [
        (
            f"Back in your vault: Catching up. Entry {other.id} left the vault bin, and its file "
            f"is at {other.path} again. The purge of vault bin entry {old.id}, cut short after "
            "its file was deleted, has been finished.",
            "information",
        )
    ]
    assert entries(demo_mailbox) == []


async def test_enter_on_a_row_the_list_has_dropped_asks_nothing(
    demo_mailbox: DemoMailbox,
) -> None:
    """The handler looks the entry up by its row's id, not by its place: a read of the bin that
    made the list shorter between the key and the handling asks nothing, rather than raising."""
    (entry,) = remove_rows(demo_mailbox, REMOVED[0])
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        screen = await open_bin(pilot, app)
        listed = screen.query_one(OptionList)
        chosen = listed.get_option_at_index(0)
        screen.show(contents())  # As a purge that emptied the bin would leave it.
        screen.on_option_list_option_selected(
            OptionList.OptionSelected(listed, chosen, 0)  # The key's message, held up until now.
        )
        await settle(pilot)
        assert app.screen is screen
        assert "bin" not in app.jobs
    assert [each.id for each in entries(demo_mailbox)] == [entry.id]


# --- Purging ----------------------------------------------------------------------------------


async def test_purging_what_is_due_deletes_only_the_due_entries_files(
    demo_mailbox: DemoMailbox,
) -> None:
    """``p`` purges the entries that have waited ``bin_retention_days``: their files go, a
    younger entry's stays, and the vault's own files, outside ``.bin/``, are untouched
    (acceptance criterion 3)."""
    due, young = remove_rows(demo_mailbox, *ages_ago(40, 2))
    at_home, other = tripwires(demo_mailbox, due)
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        screen = await open_bin(pilot, app)
        assert (screen.contents.due, screen.contents.everything) == (1, 2)
        await pilot.press("p")
        await asked(pilot, app, ConfirmPurge)
        shown = text(app)
        assert "Purging what is due deletes 1 entry for good." in shown
        assert "nothing puts them back" in shown
        await pilot.press("enter")
        await worked(pilot, app)
        assert isinstance(app.screen, BinScreen)
        assert [item.entry.id for item in app.screen.contents.items] == [young.id]
        assert any(note.startswith("Purged 1 file from the vault bin") for note in notes(app))
    assert [entry.id for entry in entries(demo_mailbox)] == [young.id]
    assert not (demo_mailbox.vault_root / BIN / str(due.id)).exists()
    assert (demo_mailbox.vault_root / young.location).is_file()
    assert at_home.is_file() and other.is_file()


async def test_purging_the_whole_bin_deletes_every_entry(demo_mailbox: DemoMailbox) -> None:
    """``P`` purges every entry, however recently it came in; the confirmation counts them, and
    the vault's own files stay."""
    due, young = remove_rows(demo_mailbox, *ages_ago(40, 2))
    at_home, other = tripwires(demo_mailbox, due)
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await open_bin(pilot, app)
        await pilot.press("P")
        await asked(pilot, app, ConfirmPurge)
        shown = text(app)
        assert "Purging the whole vault bin deletes 2 entries for good." in shown
        assert "Every entry goes, however recently it was removed." in shown
        await pilot.press("enter")
        await worked(pilot, app)
        assert isinstance(app.screen, BinScreen)
        assert app.screen.contents.items == ()
        assert "is empty" in total(app)
        assert any(note.startswith("Purged 2 files from the vault bin") for note in notes(app))
    assert entries(demo_mailbox) == []
    for entry in (due, young):
        assert not (demo_mailbox.vault_root / BIN / str(entry.id)).exists()
    assert at_home.is_file() and other.is_file()


async def test_pressing_p_with_nothing_due_asks_nothing(demo_mailbox: DemoMailbox) -> None:
    """With only a young entry, ``p`` says nothing is due, asks nothing, and no file goes."""
    (young,) = remove_rows(demo_mailbox, *ages_ago(2))
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await open_bin(pilot, app)
        await pilot.press("p")
        await settle(pilot)
        assert not isinstance(app.screen, ConfirmPurge)
        assert notes(app)[-1] == (
            "Nothing to purge: the vault bin holds nothing that has waited 30 days."
        )
    assert entries(demo_mailbox) == [young]
    assert (demo_mailbox.vault_root / young.location).is_file()


def test_a_purge_that_cant_delete_a_file_says_so_and_keeps_the_entry(
    demo_mailbox: DemoMailbox,
) -> None:
    """A bin file replaced by something that isn't a regular file is left where it is, and the
    purge names it; its entry stays, to be tried again."""
    (entry,) = remove_rows(demo_mailbox, *ages_ago(40))
    waiting = demo_mailbox.vault_root / entry.location
    waiting.unlink()
    waiting.mkdir()

    said = run_job(demo_mailbox, removing.purge, everything=False)

    assert [severity for _, severity in said] == ["warning"]
    assert said[0][0].startswith(f"Couldn't purge 1 file from the vault bin, such as {BIN}/")
    assert "not a regular file" in said[0][0]
    assert [each.id for each in entries(demo_mailbox)] == [entry.id]
    assert waiting.is_dir()


@pytest.mark.parametrize("files", [1, 2])
def test_a_purge_whose_delete_cant_be_flushed_says_so_and_the_next_one_finishes_it(
    files: int, demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A purge whose deletes can't be flushed, as on a failing disk, says the files were
    deleted, that the deletes may not last until their directories are flushed, and that the
    next vault bin operation finishes the purge, not that they stay to be tried again; the next
    purge says which entries' purges it finished, and that nothing else was purged (#284,
    acceptance criteria 2 and 3)."""
    made = remove_rows(demo_mailbox, *ages_ago(*range(41, 41 - files, -1)))  # Oldest first.
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "full_fsync", fail)  # _delete()'s, after its delete.
        said = run_job(demo_mailbox, removing.purge, everything=False)

    if files == 1:
        deleted = (
            f"Deleted 1 file from the vault bin, {made[0].location}, but flushing its directory "
            "failed (the flush failed), so the delete may not last until it is flushed; the next "
            "vault bin operation finishes the purge."
        )
        finished = (
            f"The purge of vault bin entry {made[0].id}, cut short after its file was deleted, "
            "has been finished."
        )
    else:
        deleted = (
            f"Deleted 2 files from the vault bin, such as {made[0].location}, but flushing their "
            "directories failed (the flush failed), so the deletes may not last until they are "
            "flushed; the next vault bin operation finishes the purge."
        )
        finished = (
            f"The purges of vault bin entries {made[0].id} and {made[1].id}, cut short after "
            "their files were deleted, have been finished."
        )
    assert said == [(deleted, "warning")]
    assert [each.state for each in entries(demo_mailbox)] == [vault_bin.PURGING] * files
    assert not any((demo_mailbox.vault_root / each.location).exists() for each in made)

    said = run_job(demo_mailbox, removing.purge, everything=False)

    assert said == [
        (
            f"{finished} Nothing else was purged: the vault bin holds nothing that has waited "
            "30 days.",
            "information",
        )
    ]
    assert entries(demo_mailbox) == []


def test_a_purge_never_says_a_file_it_deleted_was_held_back_whole(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entry held back from a purge a crash cut short, due now, whose delete this purge can't
    flush: the purge says its file was deleted, and not that it was held back whole rather than
    deleted (#284)."""
    (entry,) = remove_rows(demo_mailbox, *ages_ago(40))
    cut_short_purge(demo_mailbox, monkeypatch, entry)
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "full_fsync", fail)  # _delete()'s, after its delete.
        said = run_job(demo_mailbox, removing.purge, everything=False)

    ((note, severity),) = said
    assert severity == "warning"
    assert note.startswith(f"Deleted 1 file from the vault bin, {entry.location}, but flushing ")
    assert "held back" not in note
    assert [each.state for each in entries(demo_mailbox)] == [vault_bin.PURGING]


@pytest.mark.parametrize("deleting", [False, True])
def test_a_stopped_purge_says_it_was_stopped_and_how_many_stay(
    deleting: bool, demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ctrl+x`` stops every running job, the purge included: it says so and counts what
    stays, rather than claiming the bin held nothing that was due."""
    made = remove_rows(demo_mailbox, *ages_ago(42, 41, 40))
    recorder = Recorder()
    job = Job("bin", "Purging the vault bin")
    reporter = Reporter(recorder, job)  # type: ignore[arg-type]
    if deleting:  # Stopped once it had deleted one file, as a press mid-purge does.
        deleted = vault_bin._delete

        def stop_after_one(*args: object, **options: object) -> None:
            deleted(*args, **options)  # type: ignore[arg-type]
            job.stop()

        monkeypatch.setattr(vault_bin, "_delete", stop_after_one)
    else:  # Stopped before its first file.
        job.stop()

    removing.purge(
        reporter, demo_mailbox.backends, config_of(demo_mailbox.backends), everything=False
    )

    ((said, severity),) = recorder.notes
    left = entries(demo_mailbox)
    if deleting:
        assert severity == "information"
        assert said.startswith("Purged 1 file from the vault bin, ")
        assert said.endswith("They are gone for good. 2 files stay, to be purged another time.")
        assert len(left) == 2
    else:
        assert severity == "warning"
        assert said == (
            "Nothing was purged: the purge was stopped before its first file. 3 files stay, to "
            "be purged another time."
        )
        assert [each.id for each in left] == [each.id for each in made]
    for entry in left:
        assert (demo_mailbox.vault_root / entry.location).is_file()


def cut_short_purge(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch, entry: vault_bin.Entry
) -> None:
    """Leave a purge of an entry between its two transactions, its file whole in the bin."""
    vault = vault_of(demo)
    with closing(vault.open_db()) as vault_db, monkeypatch.context() as patch:
        patch.setattr(vault_bin, "_delete", crash)
        with pytest.raises(Crash):
            vault_bin.purge(vault, vault_db, older_than=timedelta(0))
    assert {each.id: each.state for each in entries(demo)}[entry.id] == vault_bin.PURGING
    assert (demo.vault_root / entry.location).is_file()


@pytest.mark.parametrize("due", [True, False], ids=["due", "not-due"])
def test_a_purge_says_what_it_held_back_from_a_purge_that_was_cut_short(
    due: bool, demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A purge settles a purge an earlier run was cut short in by holding its entry's file back,
    whole, and its note says so: a session that was cut short mid-purge isn't passed over in
    silence, whether or not the entry is due now (#147, acceptance criterion 1). One that is due
    goes in this purge, and is said to be one of the files purged, never also one held back
    whole: no file is named twice (#149)."""
    (entry,) = remove_rows(demo_mailbox, *ages_ago(40 if due else 2))
    cut_short_purge(demo_mailbox, monkeypatch, entry)
    at_home, other = tripwires(demo_mailbox, entry)
    back = (
        "They are gone for good. 1 of the files purged had been left in the bin by a purge that "
        "was cut short."
        if due
        else "A purge that was cut short had left 1 file in the bin, held back whole rather "
        "than deleted."
    )

    ((said, severity),) = run_job(demo_mailbox, removing.purge, everything=False)

    assert severity == "information" and said.endswith(back)
    if due:
        assert said.startswith("Purged 1 file from the vault bin, ")
        assert "held back" not in said
        assert entries(demo_mailbox) == []
    else:
        assert said.startswith("Nothing was purged: the vault bin holds nothing that has waited ")
        assert [each.state for each in entries(demo_mailbox)] == [vault_bin.HELD]
        assert (demo_mailbox.vault_root / entry.location).is_file()
    assert at_home.is_file() and other.is_file()


def test_the_purges_question_says_it_reaches_past_what_the_list_shows() -> None:
    """The list keeps the newest entries and a purge takes the oldest first, so past the cap
    most of what goes was never listed: the question says so, and says nothing when the list
    shows the whole bin."""
    whole = ConfirmPurge(1, days=30, everything=False)._what_happens().plain
    capped = ConfirmPurge(40, days=30, everything=False, beyond=180)._what_happens().plain
    all_capped = ConfirmPurge(200, days=30, everything=True, beyond=180)._what_happens().plain

    assert "doesn't list" not in whole
    for said in (capped, all_capped):
        assert (
            "It reaches the whole bin, the 180 older entries this screen doesn't list included; "
            "mail-archive bin list shows them all."
        ) in said


# --- Esc, and a vault another command holds ---------------------------------------------------


@pytest.mark.parametrize("key", ["enter", "p"])
async def test_escape_at_either_confirmation_changes_nothing(
    key: str, demo_mailbox: DemoMailbox
) -> None:
    """``Esc`` at the restore's question, and at the purge's, leaves the bin as it was and
    starts no job (acceptance criterion 4)."""
    held = remove_rows(demo_mailbox, *ages_ago(40))
    at_home, other = tripwires(demo_mailbox, held[0])
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await open_bin(pilot, app)
        await pilot.press(key)
        await asked(pilot, app, ConfirmRestore if key == "enter" else ConfirmPurge)
        await pilot.press("escape")
        await settle(pilot)
        assert isinstance(app.screen, BinScreen)
        assert "bin" not in app.jobs
    assert entries(demo_mailbox) == held
    assert (demo_mailbox.vault_root / held[0].location).is_file()
    assert at_home.is_file() and other.is_file()


@pytest.mark.parametrize(
    ("key", "said"),
    [("enter", "Can't put it back yet: another"), ("p", "Nothing was purged: another")],
)
async def test_while_another_command_holds_the_vault_nothing_changes(
    key: str, said: str, demo_mailbox: DemoMailbox
) -> None:
    """A restore and a purge both change nothing while another ``mail-archive`` command holds
    the vault's lock, and each says so (acceptance criterion 5)."""
    held = remove_rows(demo_mailbox, *ages_ago(40))
    app = app_on(demo_mailbox)
    lock_dir = demo_mailbox.backends.data_dir / LOCK_DIR
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await open_bin(pilot, app)
        with vault_lock(lock_dir, vault_of(demo_mailbox)):
            await pilot.press(key)
            await asked(pilot, app, ConfirmRestore if key == "enter" else ConfirmPurge)
            await pilot.press("enter")
            await worked(pilot, app)
            assert any(note.startswith(said) for note in notes(app))
    assert entries(demo_mailbox) == held
    assert (demo_mailbox.vault_root / held[0].location).is_file()


# --- A bin job running already (#226) ---------------------------------------------------------

#: What the screen says while a vault bin job runs, as the app said at a yes before #226.
RUNNING = "A vault bin job is running already; ctrl+x stops it."


def until_stopped(reporter: Reporter) -> None:
    """A bin job's body that does nothing until the job is stopped, as ``ctrl+x`` stops it."""
    reporter.job.event.wait(60)


def start_a_bin_job(app: MailArchiveApp) -> Job:
    """Start a vault bin job, as a restore or a purge starts one, that runs until it's stopped.

    Returns:
        The job.
    """
    job = Job("bin", "Purging the vault bin")
    app.start_job(job, until_stopped)
    return job


@pytest.mark.parametrize("key", ["enter", "p", "P"])
async def test_while_a_bin_job_runs_no_question_opens(key: str, demo_mailbox: DemoMailbox) -> None:
    """With a vault bin job running, ``Enter`` on an entry, ``p`` and ``P`` each say so, once,
    with the key that stops it, and open no question, rather than asking and then refusing the
    yes; the bin stays as it was (#226, acceptance criterion 1)."""
    held = remove_rows(demo_mailbox, *ages_ago(40))  # Due, so that p would ask.
    at_home, other = tripwires(demo_mailbox, held[0])
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        screen = await open_bin(pilot, app)
        job = start_a_bin_job(app)
        await pilot.press(key)
        await until(pilot, lambda: notes(app)[-1:] == [RUNNING], "the note")
        await pilot.pause()
        assert app.screen is screen
        assert not any(isinstance(each, ConfirmRestore | ConfirmPurge) for each in app.screen_stack)
        assert notes(app).count(RUNNING) == 1
        assert app.jobs["bin"] is job
        job.stop()
        await worked(pilot, app)
    assert entries(demo_mailbox) == held
    assert (demo_mailbox.vault_root / held[0].location).is_file()
    assert at_home.is_file() and other.is_file()


@pytest.mark.parametrize("key", ["enter", "p", "P"])
async def test_a_bin_job_that_starts_while_a_question_is_open_refuses_its_yes(
    key: str, demo_mailbox: DemoMailbox
) -> None:
    """A vault bin job that starts while the restore's or a purge's question is open, as one can
    when keys typed ahead stack two questions, is still caught at the yes: the app says so and
    starts nothing, and the bin stays as it was (#226, acceptance criterion 2)."""
    held = remove_rows(demo_mailbox, *ages_ago(40))
    at_home, other = tripwires(demo_mailbox, held[0])
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        screen = await open_bin(pilot, app)
        await pilot.press(key)
        await asked(pilot, app, ConfirmRestore if key == "enter" else ConfirmPurge)
        assert RUNNING not in notes(app)
        job = start_a_bin_job(app)
        await pilot.press("enter")
        await until(pilot, lambda: notes(app)[-1:] == [RUNNING], "the refusal")
        assert app.screen is screen
        assert app.jobs["bin"] is job
        job.stop()
        await worked(pilot, app)
    assert entries(demo_mailbox) == held
    assert (demo_mailbox.vault_root / held[0].location).is_file()
    assert at_home.is_file() and other.is_file()


def test_read_bin_takes_no_lock_and_settles_nothing(demo_mailbox: DemoMailbox) -> None:
    """Reading the bin works while another command holds the vault, and leaves an entry a
    crash left mid-move as it is."""
    (entry,) = remove_rows(demo_mailbox, REMOVED[0])
    with closing(vault_of(demo_mailbox).open_db()) as vault_db, transaction(vault_db):
        vault_db.execute("UPDATE bin SET state = 'moving' WHERE id = ?", (entry.id,))
    backends = demo_mailbox.backends

    with vault_lock(backends.data_dir / LOCK_DIR, vault_of(demo_mailbox)):
        contents = removing.read_bin(backends, config_of(backends))

    assert [item.entry.state for item in contents.items] == [vault_bin.MOVING]
    assert entries(demo_mailbox)[0].state == vault_bin.MOVING
    assert contents.where == demo_mailbox.vault_root / BIN


async def test_the_vault_scope_lists_a_restored_message_again(demo_mailbox: DemoMailbox) -> None:
    """After a restore from the screen, the Vault scope lists the message again: the job's end
    reads the list as well as the bin."""
    remove_rows(demo_mailbox, *ages_ago(1))
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_scope(pilot, app, Scope.VAULT)
        before = app.query_one(MessageList).rows
        await open_bin(pilot, app)
        await pilot.press("enter")
        await asked(pilot, app, ConfirmRestore)
        await pilot.press("enter")
        await worked(pilot, app)
        await pilot.press("escape")
        await until(pilot, lambda: app.query_one(MessageList).rows > before, "the row back")
    assert entries(demo_mailbox) == []
