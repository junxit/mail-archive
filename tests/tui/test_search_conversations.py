"""A search's conversations in the TUI (#289): the hits of a search, and of a saved view, gathered
into conversations as ``mail-archive search`` gathers them (#158), each row standing for its
hits alone, as the owner answered on #289: ``x`` selects, ``e`` archives and ``R`` removes only
the messages that match, while ``→`` and the thread view show the whole conversation, the
matches told apart; driven with Pilot.

They run on the made mailbox of #10's tests (:mod:`tests.tui.test_conversations`): a
conversation of 50 messages, Dana's in INBOX and the account's own replies, Tobias's, in Sent,
and two messages on their own, from Sam; here with Priya's reply to the conversation, its newest
message, and a Trash folder, so that ``#`` can ask.
"""

from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from rich.style import Style
from textual.pilot import Pilot
from textual.widgets import Static

from mail_archive.backends import Backends
from mail_archive.core.db import CACHE, CACHE_FILE, connect, read_transaction
from mail_archive.core.listing import SERVER, VAULT, Edge, Gathered, Row, gathered
from mail_archive.core.search import search
from mail_archive.core.state import MessageState, Place, attach_vault
from mail_archive.core.sync import sync_account
from mail_archive.core.vault import MARKER, open_vault
from mail_archive.core.views import View, add_view
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.tui.app import SEARCH_LIMIT, MailArchiveApp
from mail_archive.tui.archiving import ArchiveRequest
from mail_archive.tui.screens.removal import ConfirmLastCopy, ConfirmRemoval
from mail_archive.tui.screens.writing import ConfirmDelete
from mail_archive.tui.widgets.message_list import ROW_HEIGHT, MessageList
from mail_archive.tui.widgets.reader import ReaderPane, _newest
from mail_archive.tui.widgets.sidebar import Sidebar
from mail_archive.tui.widgets.thread import MATCHES, ThreadView
from tests.archiving import archive
from tests.messages import crlf
from tests.tui.helpers import SIZE, config_of, screen_text, settle
from tests.tui.test_actions import notes, until
from tests.tui.test_conversations import (
    LENGTH,
    ME,
    START,
    app_of,
    garden_server,
    made_backends,
    message,
)
from tests.tui.test_removal import asked, text
from tests.tui.test_removal_many import bin_entries, vault_rows

#: The made conversation's messages, Priya's reply included.
TOTAL = LENGTH + 1

#: Which of them Tobias wrote, the account's own replies, filed in Sent: what ``from:tobias``
#: finds, oldest first.
TOBIAS = [number for number in range(LENGTH) if number % 3 == 2]

#: All the mail of the made mailbox: the conversation, and Sam's two messages on their own.
MAILBOX = TOTAL + 2


def priya() -> bytes:
    """Priya's reply to the conversation's last message: its newest, in INBOX."""
    when = START + timedelta(hours=LENGTH)
    return crlf(
        f"Date: {when.strftime('%a, %d %b %Y %H:%M:%S +0000')}\n"
        f"From: Priya Nair <priya@example.com>\nTo: {ME}\n"
        "Subject: Re: Garden plans for the spring\nMessage-ID: <garden-priya@example.com>\n"
        "References: "
        + " ".join(f"<garden-{number}@example.com>" for number in range(LENGTH))
        + f"\nIn-Reply-To: <garden-{LENGTH - 1}@example.com>\n"
        "MIME-Version: 1.0\nContent-Type: text/plain; charset=utf-8\n\n"
        "Count me in for the beans.\n"
    )


def search_server() -> FakeImapServer:
    """The made mailbox, with Priya's reply and a Trash folder."""
    server = garden_server()
    server.add_folder("Trash", special_use="\\Trash")
    server.add_message("INBOX", priya(), internal_date=START + timedelta(hours=LENGTH))
    return server


@pytest.fixture
def garden(tmp_path: Path) -> Iterator[Backends]:
    """The made mailbox's backends, synced.

    Yields:
        The backends.
    """
    yield made_backends(tmp_path / "garden", search_server())


def saved_view(backends: Backends, name: str, query: str) -> View:
    """Save a view in the run's vault, making the vault, as the view form does."""
    vault = open_vault(config_of(backends).vault, create=True)
    with closing(vault.open_db()) as vault_db:
        return add_view(vault_db, name, query)


def gathered_now(backends: Backends, query: str) -> list[Gathered]:
    """What ``mail-archive search`` prints for a query: its hits, gathered (#158)."""
    root = config_of(backends).vault
    vault = open_vault(root) if (root / MARKER).is_file() else None
    with closing(connect(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with attach_vault(cache, vault), read_transaction(cache):
            return gathered(cache, search(cache, query, limit=SEARCH_LIMIT).hits)


def hit_edges(conversation: Gathered) -> tuple[Edge, ...]:
    """A conversation's hits, as the list names its rows' places."""
    return tuple(
        Edge(hit.internal_date, SERVER if hit.kind == "server" else VAULT, hit.id)
        for hit in conversation.hits
    )


def stands_for(row: Row, conversation: Gathered) -> None:
    """Check that a list's row is a conversation ``mail-archive search`` gathers: at its newest
    hit, holding its messages and senders, and standing for its hits alone."""
    edges = hit_edges(conversation)
    assert (row.kind, row.id) == (edges[0].kind, edges[0].id)
    assert row.hits == edges
    assert row.keys == tuple((edge.kind, edge.id) for edge in edges)
    assert (row.thread, row.messages, row.senders, row.members) == (
        conversation.thread,
        conversation.messages,
        conversation.senders,
        conversation.members,
    )


async def search_for(pilot: Pilot[None], app: MailArchiveApp, query: str) -> None:
    """Type a query in the search box, as a person would, and wait for what it finds."""
    await pilot.press("slash", *query, "enter")
    await settle(pilot, seconds=30)
    assert app._search is not None and app._search.found is not None


def screen(app: MailArchiveApp) -> str:
    """What the screen shows, as one string."""
    return "\n".join(screen_text(app))


def question_of(asking: ConfirmRemoval) -> str:
    """The question a removal's first confirmation asks, however its box wraps it."""
    return str(asking.query_one(".removal-question", Static).content)


def drawn(messages: MessageList, index: int, words: str) -> Style:
    """The style a row of the list draws some of its words in, on its first line."""
    strip = messages.render_line(index * ROW_HEIGHT - int(messages.scroll_offset.y))
    (segment,) = [segment for segment in strip if words in segment.text]
    assert segment.style is not None
    return segment.style


async def test_a_conversations_hits_are_one_row_in_a_search_and_in_a_view(
    garden: Backends,
) -> None:
    """A query whose hits are in one conversation shows them as one row, at its newest hit, in
    the TUI's search and in a saved view of the same query: the conversation ``mail-archive
    search`` prints for the query, of the same hits, messages and senders (acceptance criterion
    2). The row says how many of its messages match, and the header how many messages match
    and how many conversations hold them. A conversation's only hit, and a message on its own,
    each show as a row of one message, as before."""
    view = saved_view(garden, "Replies", "from:tobias")
    (conversation,) = gathered_now(garden, "from:tobias")
    assert (len(conversation.hits), conversation.messages) == (len(TOBIAS), TOTAL)
    app = app_of(garden)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await search_for(pilot, app, "from:tobias")
        messages = app.query_one(MessageList)
        assert messages.rows == 1
        row = messages.current
        assert row is not None
        stands_for(row, conversation)
        assert row.matching == len(TOBIAS) and row.from_address == ME
        shown = screen(app)
        assert f"({len(TOBIAS)} of {TOTAL}) ▸" in shown
        assert f"{len(TOBIAS)} messages found in 1 conversation" in shown

        await pilot.press("escape")
        await settle(pilot, seconds=30)
        await pilot.press("h")
        sidebar = app.query_one(Sidebar)
        sidebar.move_cursor(sidebar._view_nodes[view.id])
        await settle(pilot, seconds=30)
        assert app._view_shown() == view
        assert messages.rows == 1 and messages.current == row
        assert f"({len(TOBIAS)} of {TOTAL}) ▸" in screen(app)
        await pilot.press("l")

        # The conversation's hits, Priya's reply among them, and Sam's messages on their own.
        await search_for(pilot, app, "-from:dana")
        together = gathered_now(garden, "-from:dana")
        assert [len(each.hits) for each in together] == [len(TOBIAS) + 1, 1, 1]
        rows = [messages.row_at(index) for index in range(messages.rows)]
        assert len(rows) == 3 and rows[0] is not None
        stands_for(rows[0], together[0])
        for alone, each in zip(rows[1:], together[1:], strict=True):
            assert alone is not None and not alone.hits and alone.messages == 1
            assert alone.keys == ((SERVER, each.hits[0].id),)
        assert f"{len(TOBIAS) + 3} messages found in 3 conversations" in screen(app)

        # The conversation's only hit is a row of one message.
        await search_for(pilot, app, "from:priya")
        (only,) = [messages.row_at(index) for index in range(messages.rows)]
        assert only is not None and only.from_address == "priya@example.com"
        assert (only.messages, only.hits, only.matches) == (1, (), None)
        assert "1 message found in 1 conversation" in screen(app)
        reader = app.query_one(ReaderPane)
        assert reader.row == only and not reader.in_conversation


async def test_x_selects_and_e_archives_the_conversations_hits_alone(
    garden: Backends, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a search's conversation's row, ``e`` archives its hits alone, and so does ``x`` then
    ``e``: Tobias's replies, never Dana's messages or Priya's, which don't match (acceptance
    criterion 3). The archive's request names those rows, and the vault then holds them
    alone."""
    app = app_of(garden)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot, seconds=30)
        await search_for(pilot, app, "from:tobias")
        messages = app.query_one(MessageList)
        row = messages.current
        assert row is not None and len(row.hits) == len(TOBIAS)
        hits = tuple(sorted(edge.id for edge in row.hits))
        asked_for = app._archive_requests()  # The cursor's row, with nothing selected.
        assert isinstance(asked_for, list)
        assert [(each.account.id, each.ids) for each in asked_for] == [("work", hits)]
        await pilot.press("x")
        await settle(pilot)
        assert messages.selected == set(row.keys) and len(messages.selected) == len(TOBIAS)
        requests: list[list[ArchiveRequest]] = []
        real = app._archive_requests

        def watched() -> list[ArchiveRequest] | str:
            asked_now = real()
            assert isinstance(asked_now, list)
            requests.append(asked_now)
            return asked_now

        monkeypatch.setattr(app, "_archive_requests", watched)
        await pilot.press("e")
        await until(pilot, lambda: "archive" not in app.jobs, "the archive of the matches")
        await settle(pilot, seconds=30)
        assert [[(each.account.id, each.ids) for each in made] for made in requests] == [
            [("work", hits)]
        ]
        assert any(
            note.startswith(f"Archived {len(TOBIAS)} messages from Work") for note in notes(app)
        )
        assert messages.selected == set()
    with closing(open_vault(config_of(garden).vault).open_db()) as vault_db:
        archived = {each for (each,) in vault_db.execute("SELECT message_id FROM messages")}
    assert archived == {f"<garden-{number}@example.com>" for number in TOBIAS}


async def test_enter_shows_the_thread_view_at_its_newest_hit_and_delete_asks_about_it(
    garden: Backends,
) -> None:
    """``Enter`` on a search's conversation's row shows the whole conversation in the thread
    view, its newest hit current, not the conversation's newest message, Priya's; each hit's
    card says it matches, and the reader's header says how many do. ``#`` then asks about that
    message (acceptance criterion 4); and on a message that doesn't match, which ``j`` makes
    current, about that one, whose account is known as in a folder's thread view."""
    app = app_of(garden)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot, seconds=30)
        await search_for(pilot, app, "from:tobias")
        row = app.query_one(MessageList).current
        assert row is not None
        await pilot.press("enter")
        await settle(pilot, seconds=30)
        reader = app.query_one(ReaderPane)
        assert app.focused is reader and reader.in_conversation
        assert len(reader.members) == TOTAL
        assert [each.matches for each in reader.members] == [
            number in TOBIAS for number in range(TOTAL)
        ]
        current = reader.current
        assert current is not None and (current.kind, current.id) == (row.kind, row.id)
        assert current.from_address == ME and current.matches
        assert reader.members[-1].from_address == "priya@example.com"  # The newest.
        view = reader.query_one(ThreadView)
        card = view.current_card
        assert card is not None and card.row == current
        assert str(card.query_one(".card-line").render()).endswith(f" · {MATCHES}")
        for each in view.cards:
            assert str(each.query_one(".card-line").render()).endswith(MATCHES) == bool(
                each.row.matches
            )
        assert str(reader.query_one("#reader-headers", Static).content) == (
            f"{TOTAL} messages in this conversation, oldest first; {len(TOBIAS)} match the search"
        )

        await pilot.press("number_sign")
        await asked(pilot, app, ConfirmDelete)
        question = app.screen
        assert isinstance(question, ConfirmDelete) and question.row == current
        await pilot.press("escape")
        await settle(pilot)

        await pilot.press("j")  # On to Dana's message after it, which doesn't match.
        await settle(pilot, seconds=30)
        after = reader.current
        assert after is not None and after.matches is False and after.account == "work"
        await pilot.press("number_sign")
        await asked(pilot, app, ConfirmDelete)
        question = app.screen
        assert isinstance(question, ConfirmDelete) and question.row == after
        await pilot.press("escape")
        await settle(pilot)


async def test_right_shows_every_message_and_x_and_e_never_take_one_that_doesnt_match(
    garden: Backends,
) -> None:
    """``→`` shows the whole conversation below a search's row, the messages that don't match
    muted. On one of them, ``x`` selects nothing and ``e`` archives nothing, and each says why;
    ``x`` on a match selects it alone. The search run again, as after a sync, keeps them shown,
    the cursor and the selection as they were."""
    app = app_of(garden)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot, seconds=30)
        await search_for(pilot, app, "from:tobias")
        messages = app.query_one(MessageList)
        await pilot.press("right")
        await settle(pilot)
        assert messages.rows == 1 + TOTAL
        assert f"({len(TOBIAS)} of {TOTAL}) ▾" in screen(app)
        members = [messages.row_at(index) for index in range(1, 1 + TOTAL)]
        assert [each.matches if each else None for each in members] == [
            number in TOBIAS for number in range(TOTAL)
        ]
        muted = messages.get_visual_style("message-list--muted").rich_style  # As drawn (#398).
        assert drawn(messages, 1, "Dana Ortiz").color == muted.color  # Message 0: no match.
        assert drawn(messages, 3, "Tobias Klein").color != muted.color  # Message 2: a match.

        messages.move_to(1)
        await settle(pilot)
        cursor = "message-list--cursor"  # On the cursor's row, against its shade (#423).
        on_cursor = messages.get_visual_style(cursor, "message-list--muted").rich_style
        assert drawn(messages, 1, "Dana Ortiz").color == on_cursor.color
        assert on_cursor.color != messages.get_visual_style(cursor).rich_style.color
        await pilot.press("x")
        await settle(pilot)
        assert messages.selected == set()
        assert notes(app)[-1] == "This message doesn't match the search, so it can't be selected."
        await pilot.press("e")
        await settle(pilot)
        assert notes(app)[-1] == "Nothing to archive: this message doesn't match the search."
        assert "archive" not in app.jobs

        messages.move_to(3)
        await settle(pilot)
        text = messages.get_visual_style(cursor).rich_style.color  # A match: in the text's color.
        assert drawn(messages, 3, "Tobias Klein").color == text
        match = messages.current
        assert match is not None and match.matches
        await pilot.press("x")
        await settle(pilot)
        assert messages.selected == {(match.kind, match.id)}

        app.refresh_mail()  # As a sync's end does: the search runs again.
        await settle(pilot, seconds=30)
        assert messages.rows == 1 + TOTAL and messages.opened is not None
        assert messages.cursor == 3 and messages.current == match
        assert messages.selected == {(match.kind, match.id)}


@pytest.mark.parametrize("listed", ["search", "view"])
async def test_a_refresh_keeps_the_cursor_on_the_expanded_conversations_row(
    tmp_path: Path, listed: str
) -> None:
    """With a search's conversation expanded, or a saved view's, and the cursor on its row, the
    search run again, as after a sync, leaves the cursor on the row, though the run makes it a
    new one, and the reader in its thread view (#359); and so it does once a new hit has made
    another one the row's newest, the row then standing for every hit."""
    server = search_server()
    backends = made_backends(tmp_path / "garden", server)
    view = saved_view(backends, "Replies", "from:tobias")
    app = app_of(backends)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        if listed == "search":
            await search_for(pilot, app, "from:tobias")
        else:
            await pilot.press("h")
            sidebar = app.query_one(Sidebar)
            sidebar.move_cursor(sidebar._view_nodes[view.id])
            await settle(pilot, seconds=30)
            assert app._view_shown() == view
            await pilot.press("l")
        messages = app.query_one(MessageList)
        reader = app.query_one(ReaderPane)
        await pilot.press("right")
        await settle(pilot, seconds=30)
        row = messages.current
        assert messages.cursor == 0 and row is not None and messages.opened is row
        assert messages.rows == 1 + TOTAL and reader.in_conversation

        app.refresh_mail()  # As a sync's end does: the search runs again.
        await settle(pilot, seconds=30)
        assert messages.rows == 1 + TOTAL and messages.opened is not None
        assert messages.opened is not row  # Run again: its row is a new one.
        assert messages.cursor == 0 and messages.current == messages.opened
        assert f"({len(TOBIAS)} of {TOTAL}) ▾" in screen(app)
        assert reader.in_conversation and reader.row is not None and reader.row.hits == row.hits

        # Another reply of Tobias's, an hour after Priya's: the conversation's newest message
        # and hit, synced by another connection, as another process would.
        arrived = START + timedelta(hours=LENGTH + 1)
        server.add_message("Sent", message(LENGTH), internal_date=arrived)
        with closing(connect(backends.data_dir / CACHE_FILE, CACHE)) as cache:
            with server.connect() as session:
                assert sync_account(session, cache, "work").swept
        app.refresh_mail()
        await settle(pilot, seconds=30)
        newest = messages.current
        assert messages.cursor == 0 and newest is not None and newest == messages.opened
        assert newest.thread == row.thread and len(newest.hits) == len(TOBIAS) + 1
        assert (newest.kind, newest.id) != (row.kind, row.id)  # Its new newest hit.
        assert messages.rows == 1 + TOTAL + 1
        assert reader.in_conversation and reader.row == newest


async def test_r_on_a_searchs_conversation_removes_its_matches_alone(tmp_path: Path) -> None:
    """With the mailbox archived, ``R`` on a search's conversation's row asks about its hits
    alone, saying they are those of the conversation that match the search, and in its thread
    view too, where ``Enter`` removes them: Tobias's replies go to the vault bin, and Dana's and
    Priya's messages stay in the vault (#289)."""
    server = search_server()
    backends = made_backends(tmp_path / "garden", server)
    vault = open_vault(config_of(backends).vault, create=True)
    with (
        closing(connect(backends.data_dir / CACHE_FILE, CACHE)) as cache,
        closing(vault.open_db()) as vault_db,
    ):
        done = archive(server, cache, vault, vault_db, "work")
    assert done is not None and done.total == MAILBOX
    app = app_of(backends)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot, seconds=30)
        await search_for(pilot, app, "from:tobias")
        messages = app.query_one(MessageList)
        row = messages.current
        assert row is not None and len(row.hits) == len(TOBIAS)
        question = (
            f"Remove {len(TOBIAS)} messages of this conversation that match the search from "
            "your vault?"
        )
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        asked_about = app.screen
        assert isinstance(asked_about, ConfirmRemoval)
        assert [key for key, _ in asked_about.removal.plans] == list(row.keys)
        assert question_of(asked_about) == question
        assert "Garden plans for the spring" in text(app)
        await pilot.press("escape")
        await settle(pilot)
        assert bin_entries(backends) == [] and vault_rows(backends) == MAILBOX

        await pilot.press("enter")  # The thread view.
        await settle(pilot, seconds=30)
        assert app.query_one(ReaderPane).in_conversation
        await pilot.press("R")
        await asked(pilot, app, ConfirmRemoval)
        asked_about = app.screen
        assert isinstance(asked_about, ConfirmRemoval) and question_of(asked_about) == question
        await pilot.press("enter")
        await until(
            pilot,
            lambda: "remove" not in app.jobs and len(bin_entries(backends)) == len(TOBIAS),
            "the removal of the matches",
        )
        await settle(pilot, seconds=30)
        assert not isinstance(app.screen, ConfirmLastCopy)  # The server has every one.
    assert vault_rows(backends) == MAILBOX - len(TOBIAS)
    # Maildir/work/<folder>/cur/<name>: Tobias's replies, in Sent, alone.
    assert {entry.path.split("/")[2] for entry in bin_entries(backends)} == {"Sent"}


def test_a_conversation_without_its_rows_message_opens_at_its_newest_match() -> None:
    """Were a search's row's own message missing from its conversation's messages, the thread
    view would open at the newest of them that matches, never at one that doesn't (#289); a
    folder's conversation, at its newest message, as before."""

    def row(number: int, matches: bool | None = None) -> Row:
        state = MessageState(Place.SERVER_ONLY)
        made = Row(SERVER, number, number, number, None, None, None, False, False, False, state)
        return replace(made, matches=matches)

    oldest_first = [row(1, True), row(2, True), row(3, False)]
    assert _newest(oldest_first, newest_first=False) == 1
    assert _newest(list(reversed(oldest_first)), newest_first=True) == 1
    assert _newest([row(1, False), row(2, False)], newest_first=False) == 1  # None matches.
    assert _newest([row(1), row(2)], newest_first=False) == 1  # A folder's: the newest.
    assert _newest([row(1), row(2)], newest_first=True) == 0
    assert _newest([], newest_first=False) == 0
