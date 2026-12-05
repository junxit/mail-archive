"""Explorer in the TUI (#11): `v` browses the open folder as a tree of groups, by date, sender or
conversation, with each group's counts; Enter opens a group, Backspace goes up, `x` selects a
group and `e` archives it, `/` searches inside a group and `S` the whole folder; and where it
was left survives a restart (D19). A level is read a page at a time, each group with all its
counts in the read that finds it (#161); a page or `end` asked for while a reload reads the
level again lands on the level as the reload left it (#204)."""

import dataclasses
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from textual.pilot import Pilot

from mail_archive.core import explorer, listing
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.explorer import Group, Mode, Position
from mail_archive.core.listing import SERVER, Folder, Scope, Source
from mail_archive.core.state import Place, attach_vault
from mail_archive.core.vault import open_vault
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.widgets import explorer as explorer_widget
from mail_archive.tui.widgets.explorer import ExplorerBar, ExplorerTree, counts_text
from mail_archive.tui.widgets.list_header import ListHeader
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.status_bar import StatusBar
from tests.tui.helpers import NARROW_SIZE, SIZE, app_on, screen_text, settle
from tests.tui.test_actions import notes, to_folder, until, vault_rows, with_servers


@pytest.fixture
def served(demo_mailbox: DemoMailbox, tmp_path: Path) -> Iterator[DemoMailbox]:
    """A copy of the shared demo, with its servers, which archiving reads."""
    yield from with_servers(demo_mailbox, tmp_path / "served")


@pytest.fixture
def cache(demo_mailbox: DemoMailbox) -> Iterator[sqlite3.Connection]:
    """A demo's header cache, with its vault attached, as another process would read it.

    Yields:
        The connection.
    """
    with closing(connect(demo_mailbox.backends.data_dir / CACHE_FILE, CACHE)) as connection:
        with attach_vault(connection, open_vault(demo_mailbox.vault_root)):
            yield connection


def opened(app: MailArchiveApp) -> Folder:
    """The folder the app shows."""
    folder = app.folder
    assert isinstance(folder, Folder) and folder.source is not None
    return folder


def counted(
    cache: sqlite3.Connection,
    source: Source,
    scope: Scope,
    mode: Mode,
    parent: tuple[str, ...] = (),
    *,
    days: bool = False,
) -> list[Group]:
    """A level's groups as core counts them, unpaged, every count known."""
    return explorer.groups(cache, source, scope, mode, parent, days=days, tz=UTC)


def shown(tree: ExplorerTree) -> list[Group]:
    """Every group the tree shows, in its order."""
    return [group for _, group in tree._lines]


async def to_group(pilot: object, tree: ExplorerTree, path: tuple[str, ...]) -> None:
    """Put the tree's cursor on a group, opening each level down to it."""
    for depth in range(1, len(path) + 1):
        index = next(i for i, group in enumerate(shown(tree)) if group.path == path[:depth])
        tree.move_to(index)
        if depth < len(path):
            tree.expand()
        await settle(pilot)  # type: ignore[arg-type]
    current = tree.current
    assert current is not None and current.path == path


class HeldRead:
    """The data thread's next read of a level, held until the test lets it go, as a reload's
    read of a big level takes its time: what the tree asks for meanwhile is read after it, in
    the order asked (:class:`~mail_archive.tui.data.MailData`).

    Attributes:
        reached: Set once the read is held.
        released: Set by the test to let it go.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Hold the next read asked for once :meth:`arm` is called.

        Args:
            monkeypatch: Where the tree's read of a level is replaced.
        """
        self._armed = threading.Event()
        self.reached = threading.Event()
        self.released = threading.Event()
        read = explorer_widget._level

        def level(*args: Any) -> explorer.Page:
            if self._armed.is_set():
                self._armed.clear()
                self.reached.set()
                assert self.released.wait(10), "the test never let the read go"
            return read(*args)

        monkeypatch.setattr(explorer_widget, "_level", level)

    def arm(self) -> None:
        """Hold the next read of a level."""
        self._armed.set()

    async def wait(self, pilot: Pilot[None]) -> None:
        """Wait until the read is held."""
        await until(pilot, self.reached.is_set, "the held read")

    async def reload(self, pilot: Pilot[None], tree: ExplorerTree) -> None:
        """Read the tree again, as the poll does once another process has written, and wait
        until the reload's read is held."""
        self.arm()
        tree.reload()
        await self.wait(pilot)


async def read_ahead(pilot: Pilot[None], tree: ExplorerTree) -> None:
    """Press `pagedown` until the cursor comes within a screen of its level's last group, which
    starts the read of the level's next page."""
    for _ in range(10):
        if tree.busy:
            return
        await pilot.press("pagedown")
    assert tree.busy, "no key started the next page"


def server_rows(cache: sqlite3.Connection, source: Source, group: Group) -> list[int]:
    """A conversation's server rows in a folder, as the List lists the group's messages."""
    within = explorer.within(Mode.CONVERSATION, group.path)
    rows = listing.page(cache, dataclasses.replace(source, within=within), Scope.ALL, limit=1000)
    return [row.id for row in rows if row.kind == SERVER]


def move_ahead(cache: sqlite3.Connection, source: Source, level: list[Group], start: int) -> None:
    """Move a conversation to the top of its level, as a reply to it does once synced: the
    first from a place in the level on with mail on the server, one of whose rows gets a date
    newer than any. To the groups before that place, it is a group added ahead of their end."""
    newest = level[0].newest
    assert newest is not None
    for group in level[start:]:
        rows = server_rows(cache, source, group)
        if rows:
            cache.execute(
                "UPDATE server_messages SET internal_date = ? WHERE id = ?", (newest + 60, rows[0])
            )
            return
    raise AssertionError("no conversation from there on has mail on the server")


async def test_v_shows_the_folder_as_a_tree_and_v_brings_back_the_list(
    demo_mailbox: DemoMailbox, cache: sqlite3.Connection
) -> None:
    """`v` shows the open folder in Explorer, by date, its years with their counts, the focus
    on the tree and no reader beside it; `v` again brings back the List."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        folder = opened(app)
        await pilot.press("v")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        assert tree.display and app.focused is tree
        assert not app.query_one(MessageList).display
        assert not app.query_one("#reader").display
        years = counted(cache, folder.source, Scope.ALL, Mode.DATE)
        assert shown(tree) == years
        text = screen_text(app)
        assert any("Browse by [Date]  Sender   Conversation" in line for line in text)
        for group in years:
            assert any(group.label in line and counts_text(group) in line for line in text)
        assert "· Explorer" in str(app.query_one("#list-pane").border_title)
        await pilot.press("v")
        await settle(pilot)
        assert not tree.display and app.query_one(MessageList).display
        assert app.query_one("#reader").display
        assert app.focused is app.query_one(MessageList)


@pytest.mark.parametrize("scope", list(Scope))
async def test_explorers_counts_are_the_lists_in_each_scope(
    demo_mailbox: DemoMailbox, cache: sqlite3.Connection, scope: Scope
) -> None:
    """In each scope, every level the tree opens shows the counts core reads, which are the
    List's (tests/core/test_explorer.py), and the top level adds up to what the List lists."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        folder = opened(app)
        while app.scope is not scope:
            await pilot.press("z")
            await settle(pilot)
        await pilot.press("v")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        years = counted(cache, folder.source, scope, Mode.DATE)
        assert shown(tree) == years
        assert (
            sum(group.counts.emails for group in years)
            == listing.size(cache, folder.source, scope).rows
        )
        if years and not years[0].leaf:
            await pilot.press("enter")
            await settle(pilot)
            months = counted(cache, folder.source, scope, Mode.DATE, years[0].path)
            assert shown(tree) == [years[0], *months, *years[1:]]


async def test_enter_opens_a_group_and_backspace_goes_up(
    demo_mailbox: DemoMailbox, cache: sqlite3.Connection
) -> None:
    """Enter on a year shows its months below it; on a month, its messages in the tree's place,
    the List's rows of that month, with the reader beside them; Backspace goes back to the
    tree, the cursor on the month, and then up to its year."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        folder = opened(app)
        await pilot.press("v")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        year = shown(tree)[0]
        await pilot.press("enter")
        await settle(pilot)
        month = shown(tree)[1]
        assert month.path[:1] == year.path and month.leaf
        await pilot.press("j", "enter")
        await settle(pilot)
        messages = app.query_one(MessageList)
        assert messages.display and not tree.display and app.focused is messages
        assert app.query_one("#reader").display
        within = explorer.within(Mode.DATE, month.path, tz=UTC)
        kept = dataclasses.replace(folder.source, within=within)
        rows = listing.page(cache, kept, Scope.ALL, limit=1000)
        assert messages.rows == len(rows) == month.counts.emails
        assert messages.current == rows[0]
        bar = app.query_one(ExplorerBar)
        assert bar.rows and bar.crumbs[-2:] == [year.label, month.label]
        await pilot.press("backspace")
        await settle(pilot)
        assert tree.display and app.focused is tree
        assert tree.current is not None and tree.current.path == month.path
        await pilot.press("backspace")
        await settle(pilot)
        assert tree.current is not None and tree.current.path == year.path
        assert shown(tree)[1].path != month.path  # Its months are hidden again.


async def test_b_browses_by_sender_then_conversation(
    demo_mailbox: DemoMailbox, cache: sqlite3.Connection
) -> None:
    """`b` steps through Date, Sender and Conversation, each from its top level; senders are
    domains, then addresses, and the bar names the mode."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        folder = opened(app)
        await pilot.press("v", "b")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        domains = counted(cache, folder.source, Scope.ALL, Mode.SENDER)
        assert shown(tree) == domains
        assert any("Browse by  Date  [Sender]" in line for line in screen_text(app))
        await pilot.press("enter")
        await settle(pilot)
        addresses = counted(cache, folder.source, Scope.ALL, Mode.SENDER, domains[0].path)
        assert shown(tree)[1 : 1 + len(addresses)] == addresses
        await pilot.press("b")
        await settle(pilot)
        assert shown(tree) == counted(cache, folder.source, Scope.ALL, Mode.CONVERSATION)
        await pilot.press("b")
        await settle(pilot)
        assert shown(tree) == counted(cache, folder.source, Scope.ALL, Mode.DATE)


@pytest.mark.parametrize(
    ("presses", "mode"),
    [(("v",), Mode.DATE), (("v", "b", "b"), Mode.CONVERSATION)],
    ids=["dates", "conversations"],
)
async def test_no_group_waits_for_its_in_vault_count(
    demo_mailbox: DemoMailbox,
    cache: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    presses: tuple[str, ...],
    mode: Mode,
) -> None:
    """From the first time the tree lays a level out, each group on it has its in-vault count,
    as core counts it: the read that finds a level's groups counts all of each (#161), so no
    group shows "…" while a second read counts its vault copies, and no second read comes."""
    laid: list[list[Group]] = []
    relines = ExplorerTree._relines

    def recording(tree: ExplorerTree) -> None:
        relines(tree)
        laid.append([group for _, group in tree._lines])

    monkeypatch.setattr(ExplorerTree, "_relines", recording)
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        folder = opened(app)
        await pilot.press(*presses)
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        assert tree.mode is mode
        level = {group.path: group for group in counted(cache, folder.source, Scope.ALL, mode)}
        layouts = [lines for lines in laid if lines and lines[0].path in level]
        assert layouts, "the level was laid out"
        for lines in layouts:
            assert lines == [level[group.path] for group in lines]
        text = "\n".join(screen_text(app))
        assert all(counts_text(group) in text for group in layouts[0][: tree.size.height])
        assert "… in vault" not in text


async def test_moving_down_a_paged_level_reads_its_next_pages(
    demo_mailbox: DemoMailbox, cache: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With pages of five, a level of conversations is read a page at a time: at first as many
    as fill the view and a screen below it; then, each time the cursor comes within a screen
    of the last group read, the next page. Down to the end, the tree shows the groups an
    unpaged read gives, in its order, and at each step the first of them."""
    monkeypatch.setattr(explorer, "PAGE", 5)
    app = app_on(demo_mailbox)
    async with app.run_test(size=NARROW_SIZE) as pilot:
        await settle(pilot)
        folder = opened(app)
        await pilot.press("v", "b", "b")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        whole = counted(cache, folder.source, Scope.ALL, Mode.CONVERSATION)
        read = [tree.lines]
        assert 5 < tree.lines < len(whole) and tree.lines % 5 == 0
        assert shown(tree) == whole[: tree.lines]
        while tree.lines < len(whole):
            assert len(read) < 20, "the cursor reached the end of the pages read"
            await pilot.press("pagedown")
            await settle(pilot)
            assert shown(tree) == whole[: tree.lines]
            read.append(tree.lines)
        assert shown(tree) == whole
        assert read == sorted(read) and read[0] < read[-1]


async def test_end_reads_the_rest_of_a_paged_level(
    demo_mailbox: DemoMailbox, cache: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End on a level read a page at a time puts the cursor on its last line at once, then
    reads the rest of the level, and the cursor goes on to its last group; Home goes back."""
    monkeypatch.setattr(explorer, "PAGE", 5)
    app = app_on(demo_mailbox)
    async with app.run_test(size=NARROW_SIZE) as pilot:
        await settle(pilot)
        folder = opened(app)
        await pilot.press("v", "b", "b")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        whole = counted(cache, folder.source, Scope.ALL, Mode.CONVERSATION)
        assert tree.lines < len(whole)
        await pilot.press("end")
        await settle(pilot)
        assert shown(tree) == whole and tree.current == whole[-1]
        await pilot.press("home")
        await settle(pilot)
        assert tree.current == whole[0]


async def test_d_takes_date_groups_down_to_days(
    demo_mailbox: DemoMailbox, cache: sqlite3.Connection
) -> None:
    """`d` makes months open into days, keeping the cursor's month, and `d` again makes them
    groups of messages once more."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        folder = opened(app)
        for keys in (["v"], ["enter"], ["j"]):  # Each once its level is read (#245).
            await pilot.press(*keys)
            await settle(pilot)
        tree = app.query_one(ExplorerTree)
        month = tree.current
        assert month is not None and month.leaf
        await pilot.press("d")
        await settle(pilot)
        current = tree.current
        assert current is not None and current.path == month.path and not current.leaf
        await pilot.press("enter")
        await settle(pilot)
        days = counted(cache, folder.source, Scope.ALL, Mode.DATE, month.path, days=True)
        assert days and shown(tree)[2 : 2 + len(days)] == days
        await pilot.press("d")
        await settle(pilot)
        current = tree.current
        assert current is not None and current.path == month.path and current.leaf


async def test_selecting_a_group_and_pressing_e_archives_exactly_that_group(
    served: DemoMailbox,
) -> None:
    """`x` selects a month in the tree and `e` archives it: every message the month lists on
    the server is in the vault after, and nothing else was archived."""
    app = app_on(served)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, "work", "INBOX")
        folder = opened(app)
        path = served.backends.data_dir / CACHE_FILE
        with (
            closing(connect(path, CACHE)) as cache,
            attach_vault(cache, open_vault(served.vault_root)),
        ):
            month = next(
                group
                for year in counted(cache, folder.source, Scope.ALL, Mode.DATE)
                for group in counted(cache, folder.source, Scope.ALL, Mode.DATE, year.path)
                if (group.counts.in_vault or 0) < group.counts.emails
            )
            within = explorer.within(Mode.DATE, month.path, tz=UTC)
            rows = listing.page(
                cache, dataclasses.replace(folder.source, within=within), Scope.ALL, limit=1000
            )
            waiting = {
                (uidvalidity, uid)
                for row in rows
                if row.kind == SERVER and row.state.place is Place.SERVER_ONLY
                for uidvalidity, uid in cache.execute(
                    "SELECT uidvalidity, uid FROM server_messages WHERE id = ?", (row.id,)
                )
            }
        assert waiting
        before = {(uidvalidity, uid) for _, uidvalidity, uid, _ in vault_rows(served, "work")}
        await pilot.press("l", "v")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        assert app.focused is tree
        await to_group(pilot, tree, month.path)
        await pilot.press("x")
        await settle(pilot)
        assert tree.selected == {month.path}
        assert "1 group selected" in screen_text(app)[-1]
        await pilot.press("e")
        await until(
            pilot,
            lambda: any(note.startswith(("Archived ", "Nothing", "Can't")) for note in notes(app)),
            "the archive of the month",
        )
        await until(pilot, lambda: "archive" not in app.jobs, "the archive to end")
        await settle(pilot)
        assert not any(note.startswith(("Nothing", "Can't")) for note in notes(app)), notes(app)
        after = {(uidvalidity, uid) for _, uidvalidity, uid, _ in vault_rows(served, "work")}
        assert after - before == waiting
        assert tree.selected == set()
        label = " › ".join([month.path[0], month.label])
        assert any(note.startswith(f"Archived {len(waiting)} message") for note in notes(app))
        assert any(label in note for note in notes(app))
        current = tree.current
        assert current is not None and current.counts.in_vault == current.counts.emails


async def test_e_in_the_vault_scope_has_nothing_to_archive(served: DemoMailbox) -> None:
    """In the Vault scope a group's messages are vault copies already: `e` says so."""
    app = app_on(served)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await pilot.press("z", "z", "v")
        await settle(pilot)
        assert app.scope is Scope.VAULT
        await pilot.press("e")
        await settle(pilot)
        assert notes(app)[-1] == "Nothing to archive: your vault holds it already."
        assert "archive" not in app.jobs


async def test_the_mode_and_position_survive_a_restart(
    demo_mailbox: DemoMailbox, cache: sqlite3.Connection
) -> None:
    """Explorer's mode and place in a folder are kept in cache.db's ui_state (D19): the next
    launch opens the folder in Explorer, by the same mode, on the same group, with its messages
    showing if they did."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        folder = opened(app)
        # Each key once the level it acts on is read, on the data thread (D6), as on a screen
        # that shows it (#245).
        for keys in (["v"], ["b"], ["enter"], ["j", "enter"]):
            await pilot.press(*keys)
            await settle(pilot)
        group = app._group
        assert group is not None and len(group.path) == 2
        await pilot.press("q")
    key = f"explorer:{folder.account}:{folder.name}"
    (value,) = cache.execute("SELECT value FROM ui_state WHERE key = ?", (key,)).fetchone()
    assert Position.loads(value) == Position(True, Mode.SENDER, False, group.path, rows=True)

    again = app_on(demo_mailbox)
    async with again.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert opened(again).name == folder.name
        tree = again.query_one(ExplorerTree)
        messages = again.query_one(MessageList)
        assert again._group is not None and again._group.path == group.path
        assert messages.display and not tree.display
        assert messages.rows == group.counts.emails
        await pilot.press("backspace")
        await settle(pilot)
        assert tree.current is not None and tree.current.path == group.path
        assert tree.mode is Mode.SENDER

    left = app_on(demo_mailbox)
    async with left.run_test(size=SIZE) as pilot:
        await settle(pilot)
        tree = left.query_one(ExplorerTree)
        assert tree.display and tree.current is not None and tree.current.path == group.path
        await pilot.press("v")
        await settle(pilot)
    last = app_on(demo_mailbox)
    async with last.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert not last.query_one(ExplorerTree).display  # Left in the List, it opens there.


async def test_a_refresh_while_the_tree_reads_keeps_its_place(demo_mailbox: DemoMailbox) -> None:
    """A refresh that comes while the tree reads down to where Explorer was left, as a sync's
    at the start can, still opens that group; and one that comes while a group opens leaves it
    open."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        for keys in (["v"], ["enter"], ["j", "enter"]):  # Each once its level is read (#245).
            await pilot.press(*keys)
            await settle(pilot)
        group = app._group
        assert group is not None and len(group.path) == 2
        tree = app.query_one(ExplorerTree)
        app._explore()  # As the next launch opens the folder.
        tree.reload()  # Before the tree has read down to the group.
        await settle(pilot)
        assert app._group is not None and app._group.path == group.path
        await pilot.press("backspace", "backspace", "j")
        await settle(pilot)
        year = tree.current
        assert year is not None and not year.leaf
        tree.expand()
        tree.reload()  # Before the year's months are read.
        await settle(pilot)
        assert shown(tree)[shown(tree).index(year) + 1].path[:1] == year.path


async def test_a_lost_position_opens_the_list(demo_mailbox: DemoMailbox) -> None:
    """A position that can't be read, as a later release may write, opens the folder in the
    List, and says nothing (D19)."""
    with closing(connect(demo_mailbox.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        cache.execute(
            "INSERT INTO ui_state (key, value) VALUES ('explorer:personal:INBOX', '{\"shown\": 7')"
        )
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        assert not app.query_one(ExplorerTree).display
        assert app._notifications == [] or all(
            "Explorer" not in note.message for note in app._notifications
        )


async def test_slash_searches_inside_the_group_and_esc_goes_back(
    demo_mailbox: DemoMailbox,
) -> None:
    """`/` in Explorer searches the group under the cursor: every hit is that year's, in that
    folder; the header says where it searched, and Esc brings back the tree on that group."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        folder = opened(app)
        await pilot.press("v")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        year = shown(tree)[0]
        await pilot.press("slash", *"-is:starred", "enter")
        await settle(pilot)
        messages = app.query_one(MessageList)
        found = app._search.found if app._search is not None else None
        assert found is not None and found.rows
        start = int(datetime(int(year.key), 1, 1, tzinfo=UTC).timestamp())
        end = int(datetime(int(year.key) + 1, 1, 1, tzinfo=UTC).timestamp())
        for row in found.rows:
            assert row.internal_date is not None and start <= row.internal_date < end
            assert found.places[row.kind, row.id][0] == folder.account
        assert messages.display and not tree.display
        note = app.query_one(ListHeader).note
        assert note is not None and f"in Personal › INBOX › {year.label}" in note.plain
        await pilot.press("escape", "escape")
        await settle(pilot)
        assert tree.display and tree.current is not None and tree.current.path == year.path


async def test_capital_s_searches_the_whole_folder(demo_mailbox: DemoMailbox) -> None:
    """`S` searches the whole folder shown, in the List as in Explorer: every hit is that
    folder's."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        folder = opened(app)
        with closing(connect(demo_mailbox.backends.data_dir / CACHE_FILE, CACHE)) as cache:
            with attach_vault(cache, open_vault(demo_mailbox.vault_root)):
                rows = {
                    (row.kind, row.id)
                    for row in listing.page(cache, folder.source, Scope.ALL, limit=5000)
                }
        await pilot.press("v", "S", *"-is:starred", "enter")
        await settle(pilot)
        found = app._search.found if app._search is not None else None
        assert found is not None and found.rows
        assert {(row.kind, row.id) for row in found.rows} <= rows
        note = app.query_one(ListHeader).note
        assert note is not None and "in Personal › INBOX\n" in note.plain


async def test_a_change_elsewhere_reads_the_tree_again(
    demo_mailbox: DemoMailbox, cache: sqlite3.Connection
) -> None:
    """When another process writes, the tree's levels are read again, the cursor staying on
    its group: a message marked unread by a sync shows in its year's count."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        folder = opened(app)
        await pilot.press("v")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        year = shown(tree)[0]
        within = explorer.within(Mode.DATE, year.path, tz=UTC)
        rows = listing.page(
            cache, dataclasses.replace(folder.source, within=within), Scope.SERVER, limit=1000
        )
        read = next(row for row in rows if not row.unread)
        cache.execute("UPDATE server_messages SET flags = '[]' WHERE id = ?", (read.id,))
        await pilot.press("j")
        app.refresh_mail()
        await settle(pilot)
        fresh = tree.group_at(year.path)
        assert fresh is not None and fresh.counts.unread == year.counts.unread + 1
        assert tree.current is not None and tree.current.path == shown(tree)[1].path
        status = app.query_one(StatusBar)
        assert status.selected == 0


async def test_a_page_read_while_a_reload_reads_leaves_out_no_group_added_ahead(
    demo_mailbox: DemoMailbox, cache: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key that starts a level's next page while a reload reads the level, with a group added
    ahead of the level's end in between: the reloaded level ends a group before the one the
    page was read after, so the page isn't added to it, and the tree reads on from its own last
    group. It shows the groups an unpaged read gives, the old last one too (#204)."""
    monkeypatch.setattr(explorer, "PAGE", 5)
    held = HeldRead(monkeypatch)
    app = app_on(demo_mailbox)
    app.poll_seconds = 3600.0  # Only the test reads the tree again.
    async with app.run_test(size=NARROW_SIZE) as pilot:
        await settle(pilot)
        folder = opened(app)
        await pilot.press("v", "b", "b")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        whole = counted(cache, folder.source, Scope.ALL, Mode.CONVERSATION)
        await held.reload(pilot, tree)
        await read_ahead(pilot, tree)
        move_ahead(cache, folder.source, whole, tree.lines + explorer.PAGE)
        held.released.set()
        await settle(pilot)
        level = counted(cache, folder.source, Scope.ALL, Mode.CONVERSATION)
        assert shown(tree) == level[: tree.lines]
        await pilot.press("end")
        await settle(pilot)
        assert shown(tree) == level


async def test_a_page_read_while_a_reload_reads_shows_no_group_twice_once_some_are_gone(
    demo_mailbox: DemoMailbox, cache: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same with groups taken away ahead of the level's end in between, as a sync does once
    their mail is deleted elsewhere: the reloaded level ends further down than the group the
    page was read after, so the page, which holds groups the reload read too, isn't added to
    it, and no group shows twice (#204)."""
    monkeypatch.setattr(explorer, "PAGE", 5)
    held = HeldRead(monkeypatch)
    app = app_on(demo_mailbox)
    app.poll_seconds = 3600.0  # Only the test reads the tree again.
    async with app.run_test(size=NARROW_SIZE) as pilot:
        await settle(pilot)
        folder = opened(app)
        await pilot.press("v", "b", "b")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        whole = counted(cache, folder.source, Scope.ALL, Mode.CONVERSATION)
        # Between the cursor's group and the last, with no vault copy that would keep them in
        # the folder: the reload reads as many groups as before, in one read.
        gone = [group for group in whole[1 : tree.lines - 1] if not group.counts.in_vault][:3]
        assert len(gone) == 3
        await held.reload(pilot, tree)
        await read_ahead(pilot, tree)
        rows = [(row,) for group in gone for row in server_rows(cache, folder.source, group)]
        cache.executemany("UPDATE server_messages SET present = 0 WHERE id = ?", rows)
        held.released.set()
        await settle(pilot)
        level = counted(cache, folder.source, Scope.ALL, Mode.CONVERSATION)
        assert len(level) == len(whole) - len(gone)
        assert shown(tree) == level[: tree.lines]
        await pilot.press("end")
        await settle(pilot)
        assert shown(tree) == level


@pytest.mark.parametrize("whole", [False, True], ids=["paged", "read-whole"])
async def test_end_while_a_reload_reads_reaches_the_levels_last_group(
    demo_mailbox: DemoMailbox,
    cache: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    whole: bool,
) -> None:
    """`end` pressed while a reload reads the level, with a group added ahead of its end in
    between, goes on to the level's last group once the reload is in, and the tree shows every
    group of the level: whether the rest of the level was still to read, or the tree had read
    it whole, so that `end` is done at once, before the reload is in (#204)."""
    monkeypatch.setattr(explorer, "PAGE", 5)
    held = HeldRead(monkeypatch)
    app = app_on(demo_mailbox)
    app.poll_seconds = 3600.0  # Only the test reads the tree again.
    async with app.run_test(size=NARROW_SIZE) as pilot:
        await settle(pilot)
        folder = opened(app)
        await pilot.press("v", "b", "b")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        before = counted(cache, folder.source, Scope.ALL, Mode.CONVERSATION)
        start = tree.lines + explorer.PAGE
        if whole:
            for keys in (["end"], ["home"]):
                await pilot.press(*keys)
                await settle(pilot)
            assert shown(tree) == before
        await held.reload(pilot, tree)
        await pilot.press("end")
        move_ahead(cache, folder.source, before, start)
        held.released.set()
        await settle(pilot)
        level = counted(cache, folder.source, Scope.ALL, Mode.CONVERSATION)
        assert shown(tree) == level
        assert tree.current == level[-1]


async def test_a_reload_while_end_reads_still_ends_on_the_last_group(
    demo_mailbox: DemoMailbox, cache: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reload that comes while `end` reads a paged level, as the poll can bring during a
    sync: once the reload's levels are in, `end` goes on to the level's last group (#204)."""
    monkeypatch.setattr(explorer, "PAGE", 5)
    held = HeldRead(monkeypatch)
    app = app_on(demo_mailbox)
    app.poll_seconds = 3600.0  # Only the test reads the tree again.
    async with app.run_test(size=NARROW_SIZE) as pilot:
        await settle(pilot)
        folder = opened(app)
        await pilot.press("v", "b", "b")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        level = counted(cache, folder.source, Scope.ALL, Mode.CONVERSATION)
        assert tree.lines < len(level)
        held.arm()
        await pilot.press("end")
        await held.wait(pilot)
        tree.reload()
        held.released.set()
        await settle(pilot)
        assert shown(tree) == level
        assert tree.current == level[-1]
