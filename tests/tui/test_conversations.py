"""Conversations in the TUI (#10): a conversation's row in the list, which expands and collapses,
and the thread view in the reader, with its folds; driven with Pilot.

Most tests run on a mailbox made for them: one account on the fake server, whose INBOX holds a
conversation of 50 messages, every reply quoting the one before it under an attribution line
and ending with a signature, the account's own replies filed in Sent; and two messages on their
own. The rest run on a copy of the demo mailbox.
"""

import dataclasses
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from textual.widgets import Static

from mail_archive.backends import Backends
from mail_archive.config import load_config
from mail_archive.core import listing
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.listing import Scope
from mail_archive.core.state import Place, attach_vault
from mail_archive.core.sync import sync_account
from mail_archive.core.vault import open_vault
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.mailbox import DemoMailbox, MemoryPasswords
from mail_archive.tui import writing
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.widgets.body import FoldView
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.thread import CardLine, MessageCard, ThreadView
from tests.archiving import archive
from tests.core.test_conversations import Unreadable, note, unreadable
from tests.core.test_jobs import leave_gmail
from tests.messages import crlf
from tests.tui.helpers import NOW, SIZE, app_on, screen_text, settle
from tests.tui.test_actions import notes, until
from tests.tui.test_reader import reader_text

#: How many messages the made conversation holds.
LENGTH = 50

#: When its first message arrived.
START = datetime(2026, 9, 1, 9, 0, tzinfo=UTC)

#: The account's own address: its replies are filed in Sent.
ME = "tobias@example.org"


def message(number: int) -> bytes:
    """The conversation's message of a number: the first asks, each after replies to the one
    before, quoting it, and every one ends with a signature."""
    me = number % 3 == 2
    name, address = ("Tobias Klein", ME) if me else ("Dana Ortiz", "dana@example.com")
    to = "dana@example.com" if me else ME
    when = START + timedelta(hours=number)
    lines = [
        f"Date: {when.strftime('%a, %d %b %Y %H:%M:%S +0000')}",
        f"From: {name} <{address}>",
        f"To: {to}",
        f"Subject: {'Re: ' if number else ''}Garden plans for the spring",
        f"Message-ID: <garden-{number}@example.com>",
    ]
    if number:
        lines.append("References: " + " ".join(f"<garden-{n}@example.com>" for n in range(number)))
        lines.append(f"In-Reply-To: <garden-{number - 1}@example.com>")
    lines += [
        "MIME-Version: 1.0",
        "Content-Type: text/plain; charset=utf-8",
        "",
        f"Message {number} of the garden plans.",
        "We should plant the beans before the peas this year.",
        "",
    ]
    if number:
        earlier = when - timedelta(hours=1)
        lines.append(f"On {earlier.strftime('%a, %b %d, %Y')}, someone wrote:")
        lines += [f"> Message {number - 1} of the garden plans.", "> The peas can wait."]
        lines.append("")
    lines += ["-- ", name, ""]
    return crlf("\n".join(lines))


def single(number: int) -> bytes:
    """A message on its own, of no conversation."""
    return crlf(
        f"Date: Mon, 05 Oct 2026 08:00:00 +0000\n"
        f"From: Sam Lee <sam@example.com>\nTo: {ME}\n"
        f"Subject: Note {number}\nMessage-ID: <note-{number}@example.com>\n"
        "MIME-Version: 1.0\nContent-Type: text/plain; charset=utf-8\n\nA note.\n"
    )


def made_backends(root: Path, server: FakeImapServer, *, order: str = "oldest") -> Backends:
    """A run's backends on a fake server, with its config file and app data dir, synced."""
    root.mkdir()
    config = root / "config.toml"
    config.write_text(
        f'vault = "{root / "vault"}"\nthread_order = "{order}"\n\n'
        '[[accounts]]\nid = "work"\nname = "Work"\n'
        f'email = "{ME}"\nhost = "imap.example.org"\n'
    )
    config.chmod(0o600)
    backends = Backends(
        config_path=config,
        default_vault=root / "vault",
        config_required=True,
        data_dir=root / "data",
        open_session=lambda account, **_: server.connect(),
        open_writable_session=lambda account, *, password: server.connect_writable(),
        read_password=lambda account: "",
        describe_server=lambda account: "the tests' fake server",
        passwords=MemoryPasswords(),
        check_mounts=False,
    )
    backends.data_dir.mkdir(mode=0o700)
    with closing(connect(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with server.connect() as session:
            assert sync_account(session, cache, "work").swept
    return backends


def garden_server(length: int = LENGTH) -> FakeImapServer:
    """The fake server with the made mailbox: the conversation, of :data:`LENGTH` messages or
    as many of its first as given, and two messages on their own."""
    server = FakeImapServer()
    server.add_folder("Sent", special_use="\\Sent")
    for number in range(length):
        folder = "Sent" if number % 3 == 2 else "INBOX"
        flags = {"\\Seen"} if folder == "Sent" else set()
        server.add_message(
            folder, message(number), flags=flags, internal_date=START + timedelta(hours=number)
        )
    for number in range(2):
        when = START - timedelta(days=number + 1)
        server.add_message("INBOX", single(number), internal_date=when)
    return server


@pytest.fixture
def garden(tmp_path: Path) -> Iterator[Backends]:
    """The made mailbox's backends.

    Yields:
        The backends.
    """
    yield made_backends(tmp_path / "garden", garden_server())


def app_of(backends: Backends, *, theme: str | None = None) -> MailArchiveApp:
    """The app on some backends, with the tests' clock and UTC dates, and no live updates
    (#13), so that what a test shows doesn't change under it. ``mark_read_on_open`` is off, as
    in ``app_on()``: these tests only move the cursor, and leaving it on would send a UID STORE
    for each message the cursor rests on (#9, D21).

    Args:
        backends: The backends.
        theme: A theme to start in, as if the config file named it; None for the file's, as
            ``app_on()`` takes one.

    Returns:
        The app, not yet running.
    """
    config = load_config(backends.config_path, default_vault=backends.default_vault, required=True)
    config = dataclasses.replace(config, mark_read_on_open=False)
    if theme is not None:
        config = dataclasses.replace(config, theme=theme)
    return MailArchiveApp(backends, config, now=lambda: NOW, tz=UTC, live=False)


def cards(app: MailArchiveApp) -> list[MessageCard]:
    """The thread view's cards, in order."""
    return app.query_one(ReaderPane).query_one(ThreadView).cards


def offset_in_view(app: MailArchiveApp, card: MessageCard) -> int:
    """How far a card's top is below the top of the reader's view."""
    return card.region.y - app.query_one(ReaderPane).content_region.y


async def test_a_conversation_shows_once_with_its_count_and_its_reply_from_sent(
    garden: Backends,
) -> None:
    """INBOX lists the conversation once, at its newest message there, saying how many it
    holds; and the thread view stacks them all, the replies filed in Sent among them (#10)."""
    app = app_of(garden)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        messages = app.query_one(MessageList)
        assert messages.rows == 3
        row = messages.current
        assert row is not None and row.messages == LENGTH
        assert [address for _, address in row.senders] == ["dana@example.com", ME]
        text = "\n".join(screen_text(app))
        (line,) = [each for each in screen_text(app) if f"({LENGTH}) ▸" in each]
        assert "Dana Ortiz, Tob" in line  # Who wrote it, as far as the list's width goes.
        reader = app.query_one(ReaderPane)
        assert reader.in_conversation and len(reader.members) == LENGTH
        rows = reader.query_one(ThreadView).rows  # Every message, with cards for those near.
        assert len(rows) == LENGTH
        places = {row.place for row in rows}
        assert places == {"INBOX", "Sent"}
        assert "Sent" in text  # A card of the account's own reply, in view.
        reader.scroll_home(animate=False, immediate=True)
        await settle(pilot)
        said = " ".join(reader_text(app).replace("│", " ").split())
        assert f"{LENGTH} messages in this conversation, oldest first" in said


async def test_thread_counts_in_the_list_match_the_thread_view(garden: Backends) -> None:
    """For every row, the count the list shows is the number of messages the thread view
    stacks, and the number the list shows when the row expands."""
    app = app_of(garden)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        messages = app.query_one(MessageList)
        reader = app.query_one(ReaderPane)
        for index in range(messages.rows):
            messages.move_to(index)
            await settle(pilot, seconds=30)
            row = messages.current
            assert row is not None
            if row.messages == 1:
                assert not reader.in_conversation
                continue
            assert len(reader.members) == len(reader.query_one(ThreadView).rows) == row.messages
            before = messages.rows
            assert messages.expand_conversation()
            await settle(pilot)
            assert messages.rows == before + row.messages
            assert messages.collapse_conversation()
            await settle(pilot)


async def test_right_and_left_expand_and_collapse_a_conversation_in_place(
    garden: Backends,
) -> None:
    """right shows the conversation's messages below its row, each named with its folder when
    that is another, and left hides them; the list doesn't scroll, and from one of them left
    goes back to the conversation's row."""
    app = app_of(garden)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        messages = app.query_one(MessageList)
        scrolled = messages.scroll_y
        await pilot.press("right")
        await settle(pilot)
        assert messages.rows == 3 + LENGTH
        assert messages.scroll_y == scrolled
        text = "\n".join(screen_text(app))
        assert f"({LENGTH}) ▾" in text and "Sent · Re: Garden plans" in text
        await pilot.press("j")
        await settle(pilot)
        member = messages.current
        reader = app.query_one(ReaderPane)
        assert member is not None and member.messages == 1 and member.place in ("INBOX", "Sent")
        assert not reader.in_conversation and reader.row is member
        assert reader.loaded is not None  # The message alone, opened.
        await pilot.press("left")
        await settle(pilot)
        assert messages.rows == 3 and messages.cursor == 0
        assert messages.scroll_y == scrolled
        assert f"({LENGTH}) ▸" in "\n".join(screen_text(app))


async def test_a_refresh_keeps_the_cursor_on_an_expanded_conversations_row_or_message(
    garden: Backends,
) -> None:
    """Read again, as at a sync's or a write's end, the folder keeps the cursor on an expanded
    conversation's own row, though the read makes that row a new one, and the reader in its
    thread view (#359); and with the cursor on one of its messages, on that message, which the
    reader shows alone, as before."""
    app = app_of(garden)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        messages = app.query_one(MessageList)
        reader = app.query_one(ReaderPane)
        await pilot.press("right")
        await settle(pilot)
        row = messages.current
        assert messages.cursor == 0 and row is not None and messages.opened is row
        assert reader.in_conversation
        app.refresh_mail()
        await settle(pilot, seconds=30)
        assert messages.rows == 3 + LENGTH and messages.opened is not None
        assert messages.opened is not row  # Read again: its row is a new one.
        assert messages.cursor == 0 and messages.current == messages.opened
        assert reader.in_conversation and reader.row is not None
        assert reader.row.thread == row.thread and len(reader.members) == LENGTH

        await pilot.press("j")  # The conversation's first message, oldest first.
        await settle(pilot, seconds=30)
        member = messages.current
        assert messages.cursor == 1 and member is not None and member.messages == 1
        assert not reader.in_conversation
        app.refresh_mail()
        await settle(pilot, seconds=30)
        assert messages.rows == 3 + LENGTH and messages.cursor == 1
        current = messages.current
        assert current is not None and (current.kind, current.id) == (member.kind, member.id)
        assert not reader.in_conversation and reader.row is not None
        assert (reader.row.kind, reader.row.id) == (member.kind, member.id)


async def test_a_new_newest_message_keeps_the_cursor_on_its_expanded_conversations_row(
    tmp_path: Path,
) -> None:
    """A new message that makes another one an expanded conversation's newest, and so takes
    the conversation above a newer note, leaves the cursor on the conversation's row as read
    again, where it now is, and the reader in its thread view, the new message among the others
    (#359)."""
    server = garden_server()
    note_date = START + timedelta(hours=LENGTH)  # Newer than the conversation, at first.
    server.add_message("INBOX", single(2), internal_date=note_date)
    backends = made_backends(tmp_path / "moved", server)
    app = app_of(backends)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        messages = app.query_one(MessageList)
        reader = app.query_one(ReaderPane)
        await pilot.press("j", "right")  # The conversation, below the note.
        await settle(pilot, seconds=30)
        row = messages.current
        assert messages.cursor == 1 and row is not None and row.messages == LENGTH
        assert messages.opened is row and reader.in_conversation
        # Its next message arrives in INBOX, newer than the note, and another connection syncs
        # it, as another process would.
        arrived = START + timedelta(hours=LENGTH + 1)
        server.add_message("INBOX", message(LENGTH), internal_date=arrived)
        with closing(connect(backends.data_dir / CACHE_FILE, CACHE)) as cache:
            with server.connect() as session:
                assert sync_account(session, cache, "work").swept
        app.refresh_mail()
        await settle(pilot, seconds=30)
        newest = messages.current
        assert messages.cursor == 0 and newest is not None and newest == messages.opened
        assert newest.thread == row.thread and newest.messages == LENGTH + 1
        assert (newest.kind, newest.id) != (row.kind, row.id)  # Its new newest message.
        assert messages.rows == 4 + LENGTH + 1
        assert reader.in_conversation and reader.row == newest
        assert len(reader.members) == LENGTH + 1


async def test_a_50_message_thread_renders_with_folds_and_keeps_its_place(
    garden: Backends,
) -> None:
    """Every message of the conversation renders with its quote and signature folded; the
    reader opens at the message the row stands for, and holds it in view while the bodies
    above it arrive; j and k step through the messages; and opening or closing a message's
    folds keeps the message where it is in the view."""
    app = app_of(garden)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        reader = app.query_one(ReaderPane)
        view = reader.query_one(ThreadView)
        shown = cards(app)  # Those of the messages near the one in view (#114).
        assert len(view.rows) == LENGTH and all(card.filled for card in shown)
        for card in shown:
            folds = 1 if card.row is view.rows[0] else 2  # The first message has no quote.
            assert len(card.query(FoldView)) == folds, card.row.subject  # Its quote, signature.
        current = shown[-1]  # The conversation's newest, the one its row stands for.
        assert reader.current is current.row and current.current
        # The view runs to its end, as far as it goes towards the message, which stays in it.
        assert reader.scroll_y == reader.max_scroll_y > 0
        offset = offset_in_view(app, current)
        assert 0 <= offset <= reader.content_region.height - current.outer_size.height
        await pilot.press("l")
        assert app.focused is reader
        for _ in range(20):
            await pilot.press("k")
        await settle(pilot)
        middle = view.card(view.rows[-21])
        assert middle is not None
        assert reader.current is middle.row and offset_in_view(app, middle) == 0
        folds = list(middle.query(FoldView))
        await pilot.press("enter")
        await settle(pilot)
        assert all(fold.opened for fold in folds)
        assert "> The peas can wait." in "\n".join(screen_text(app))
        assert offset_in_view(app, middle) == 0
        await pilot.press("space")
        await settle(pilot)
        assert not any(fold.opened for fold in folds)
        assert offset_in_view(app, middle) == 0
        # Scrolled by hand, the view keeps what is then in view as the folds open.
        reader.scroll_to(y=reader.scroll_y + 3, animate=False, immediate=True)
        await settle(pilot)
        seen = offset_in_view(app, middle)
        await pilot.press("enter")
        await settle(pilot)
        assert all(fold.opened for fold in folds) and offset_in_view(app, middle) == seen


async def test_j_past_the_last_message_goes_on_to_the_next_row(garden: Backends) -> None:
    """In the reader, j and k step through the conversation's messages, and j past the last
    goes on to the list's next row, as reading on would."""
    app = app_of(garden)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        messages = app.query_one(MessageList)
        reader = app.query_one(ReaderPane)
        await pilot.press("l")
        await pilot.press("k")
        await settle(pilot)
        assert reader.current is cards(app)[-2].row and messages.cursor == 0
        await pilot.press("j", "j")
        await settle(pilot, seconds=30)
        assert messages.cursor == 1 and not reader.in_conversation


def starred(server: FakeImapServer) -> list[str]:
    """The Message-IDs of the messages starred on the fake server, in INBOX and Sent."""
    found: list[str] = []
    with server.connect() as session:
        for folder in ("INBOX", "Sent"):
            session.examine(folder)
            rows = session.fetch_headers(session.search_all_uids())
            found += [row.message_id or "" for row in rows if "\\Flagged" in row.flags]
    return found


def current_is(app: MailArchiveApp, place: int, number: int) -> None:
    """Check that the reader's keys act on the message at a place in the thread view, the made
    conversation's message of a number: it is current, its card the only one marked, and drawn
    so; the banner says where it lives, the oldest, number 0, in your vault and the others
    not; and its body is the one the links, attachments and source keys read."""
    reader = app.query_one(ReaderPane)
    view = reader.query_one(ThreadView)
    shown = cards(app)
    mark = view.glyphs.cursor
    drawn = [card.query_one(CardLine).render().plain.startswith(mark) for card in shown]
    assert reader.current is view.rows[place] is shown[place].row, place
    assert [card.current for card in shown] == drawn == [card is shown[place] for card in shown]
    banner = str(reader.query_one("#reader-banner", Static).content)
    assert ("In your vault" in banner) is (number == 0), banner
    loaded = reader.loaded
    assert loaded is not None and f"<garden-{number}@example.com>".encode() in loaded.opened.raw


@pytest.mark.parametrize(
    ("length", "order"),
    [(10, "oldest"), (2, "newest")],
    ids=["10 messages, oldest first", "2 that fit in the view, newest first"],
)
async def test_home_and_end_make_a_short_conversations_first_and_last_message_current(
    tmp_path: Path, length: int, order: str
) -> None:
    """In a conversation of 21 messages or fewer, each with a card, Home in the reader makes
    its first message current, in the order the thread view shows them, and End its last, as a
    step to it would (#281): its card marked, the banner and the keys on it, the write keys too,
    as s stars it on the server. Then j steps to the second message, and after End, k to the
    one before the last; past either end, j and k move the list's cursor, as they did. A
    conversation that fits in the view, which can't scroll, keeps Home and End too, rather than
    pass them on to the list, whose cursor they took to its first row or its last."""
    server = garden_server(length)
    server.add_message("INBOX", single(2), internal_date=START + timedelta(days=30))  # Row 0.
    backends = made_backends(tmp_path / "short", server, order=order)
    vault = open_vault(backends.default_vault, create=True, check_mounts=False)
    with closing(connect(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with closing(vault.open_db()) as vault_db:  # The oldest message, and the two notes.
            oldest = {"before": START + timedelta(minutes=30)}
            assert archive(server, cache, vault, vault_db, "work", select=oldest) is not None
    numbers = list(range(length)) if order == "oldest" else list(reversed(range(length)))
    app = app_of(backends)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        messages, reader = app.query_one(MessageList), app.query_one(ReaderPane)
        messages.move_to(1)
        await settle(pilot, seconds=30)
        assert reader.in_conversation and len(cards(app)) == length
        assert (reader.max_scroll_y > 0) is (length > 2)
        await pilot.press("l", "home")
        await settle(pilot)
        current_is(app, 0, numbers[0])
        assert reader.scroll_y == 0 and messages.cursor == 1
        await pilot.press("s")
        await until(pilot, lambda: writing.KIND not in app.jobs, "the star")
        await settle(pilot, seconds=30)
        assert starred(server) == [f"<garden-{numbers[0]}@example.com>"]
        await pilot.press("j")
        await settle(pilot)
        current_is(app, 1, numbers[1])
        await pilot.press("end")
        await settle(pilot)
        current_is(app, length - 1, numbers[-1])
        assert reader.scroll_y == reader.max_scroll_y and messages.cursor == 1
        await pilot.press("k")
        await settle(pilot)
        current_is(app, length - 2, numbers[-2])
        await pilot.press("end", "j")  # Past the last: the list's next row, as before.
        await settle(pilot, seconds=30)
        assert messages.cursor == 2 and not reader.in_conversation
        messages.move_to(1)
        await settle(pilot, seconds=30)
        await pilot.press("l", "home", "k")  # Past the first: the row above it.
        await settle(pilot, seconds=30)
        assert messages.cursor == 0 and not reader.in_conversation


async def test_a_step_before_homes_move_is_made_holds_its_card_in_view(garden: Backends) -> None:
    """Home, then j in the same frame, before Home's one move to the top of the conversation of
    50 messages is made (#222): j steps from the first message, which Home made current, to the
    second, and holds its card at the top of the view, as a step does, rather than have Home's
    move, made after it, take the view back to the top (#281)."""
    app = app_of(garden)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        reader = app.query_one(ReaderPane)
        view = reader.query_one(ThreadView)
        assert len(view.rows) == LENGTH and view.current == LENGTH - 1
        reader.action_scroll_home()
        assert reader.step(1)
        await settle(pilot)
        card = view.current_card
        assert view.current == 1 and card is not None and reader.current is card.row
        assert offset_in_view(app, card) == 0 and reader.scroll_y > 0


async def test_the_thread_view_can_run_newest_first(tmp_path: Path) -> None:
    """thread_order = "newest" runs the thread view, and the expanded list, newest first."""
    backends = made_backends(tmp_path / "newest", garden_server(), order="newest")
    app = app_of(backends)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        dates = [card.row.date for card in cards(app)]
        assert dates == sorted(dates, reverse=True)
        reader = app.query_one(ReaderPane)
        assert reader.current is cards(app)[0].row  # The newest, its row's own, comes first.
        reader.scroll_home(animate=False, immediate=True)
        await settle(pilot)
        assert "newest first" in "\n".join(screen_text(app))
        messages = app.query_one(MessageList)
        await pilot.press("right")
        await settle(pilot)
        first, second = messages.row_at(1), messages.row_at(2)
        assert first is not None and second is not None
        assert (first.date or 0) > (second.date or 0)


async def test_e_on_a_conversations_row_archives_every_message_of_it(garden: Backends) -> None:
    """A conversation's row stands for all its messages: e archives every one, Sent's too,
    and each then shows in your vault, in the same cards, the reader staying where it was."""
    app = app_of(garden)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot, seconds=30)
        reader = app.query_one(ReaderPane)
        before, current, scrolled = list(cards(app)), reader.current, reader.scroll_y
        await pilot.press("e")
        # Wait for each of the two, rather than read them once the app has settled. A
        # notification expires six seconds after it is said, and reading them drops the ones
        # that have, so on a loaded machine the note would be gone by then; and the cards'
        # states come of reads that follow the job in turn, the list's and then the
        # conversation's, which the app looks settled between.
        said = f"Archived {LENGTH} messages from Work"

        def told() -> bool:
            return any(note.startswith(said) for note in notes(app))

        def in_vault() -> bool:
            shown = cards(app)
            return bool(shown) and all(card.row.state.place is Place.IN_VAULT for card in shown)

        await until(pilot, told, "the archive's note")
        await until(pilot, lambda: "archive" not in app.jobs, "the archive of the conversation")
        await until(pilot, in_vault, "every message of it in the vault")
        await settle(pilot, seconds=30)
        assert cards(app) == before and reader.scroll_y == scrolled
        assert current is not None and reader.current is not None
        assert (reader.current.kind, reader.current.id) == (current.kind, current.id)
        assert "In your vault" in str(reader.query_one("#reader-banner", Static).content)


async def test_the_thread_view_follows_a_write_the_lists_row_doesnt_show(tmp_path: Path) -> None:
    """The list shows a conversation at its newest message, so a write that leaves that one
    alone leaves its row equal: reading the rows again says nothing has changed, and only
    reading the conversation again shows the other messages in your vault (#165)."""
    server = garden_server()
    backends = made_backends(tmp_path / "followed", server)
    app = app_of(backends)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        messages = app.query_one(MessageList)
        reader = app.query_one(ReaderPane)
        newest = messages.current
        assert newest is not None and newest.messages == LENGTH
        before, scrolled = list(cards(app)), reader.scroll_y
        key = (newest.kind, newest.id)
        others = [row.id for row in reader.members if (row.kind, row.id) != key]
        assert len(others) == LENGTH - 1
        # Archive every message of the conversation but its newest, as another connection
        # would, and read again: the newest's row, which the list shows, hasn't changed.
        vault = open_vault(backends.default_vault, create=True, check_mounts=False)
        with closing(connect(backends.data_dir / CACHE_FILE, CACHE)) as cache:
            with closing(vault.open_db()) as vault_db:
                done = archive(server, cache, vault, vault_db, "work", select={"ids": others})
        assert done is not None and done.total == LENGTH - 1
        app.refresh_mail()

        def followed() -> bool:
            shown = [(row.kind, row.id, row.state.place) for row in reader.members]
            return len(shown) == LENGTH and all(
                (place is Place.SERVER_ONLY) == ((kind, row_id) == key)
                for kind, row_id, place in shown
            )

        await until(pilot, followed, "the conversation's messages read again")
        await settle(pilot, seconds=30)
        assert messages.current == newest  # Equal, so the rows alone said nothing had changed.
        assert cards(app) == before and reader.scroll_y == scrolled
        assert all(
            (card.row.state.place is Place.SERVER_ONLY) == ((card.row.kind, card.row.id) == key)
            for card in cards(app)
        )


async def test_the_demos_conversations_open_in_the_thread_view(demo_mailbox: DemoMailbox) -> None:
    """In the demo, a conversation's row holds as many messages as the thread view shows, and
    the list counts each conversation once."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert app.folder is not None and app.folder.source is not None
        with closing(connect(demo_mailbox.backends.data_dir / CACHE_FILE, CACHE)) as cache:
            with attach_vault(cache, open_vault(demo_mailbox.vault_root)):
                rows = listing.page(
                    cache, app.folder.source, Scope.ALL, limit=1_000, conversations=True
                )
        conversations = [n for n, row in enumerate(rows) if row.messages > 1]
        assert conversations
        messages = app.query_one(MessageList)
        reader = app.query_one(ReaderPane)
        for index in conversations[:4]:
            messages.move_to(index)
            await settle(pilot)
            row = messages.current
            assert row is not None and row.messages == rows[index].messages
            assert len(reader.members) == len(cards(app)) == row.messages


async def test_the_thread_view_keeps_its_cards_from_one_conversation_to_the_next(
    demo_mailbox: DemoMailbox,
) -> None:
    """Going down the list, each conversation's messages take the cards the ones before had,
    and the cards over are hidden: no more are made than the longest conversation so far has
    messages, so that moving about leaves no widgets for the garbage collector, whose pauses
    are the UI thread's."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)
        view = app.query_one(ReaderPane).query_one(ThreadView)
        longest = 0
        made: list[MessageCard] = []
        for index in range(min(messages.rows, 20)):
            messages.move_to(index)
            await settle(pilot)
            row = messages.current
            assert row is not None
            mounted = [card for card in view.children if isinstance(card, MessageCard)]
            assert mounted[: len(made)] == made  # The same cards, in the same order.
            made = mounted
            if row.messages < 2:
                continue
            longest = max(longest, row.messages)
            assert len(mounted) == longest
            assert view.cards == mounted[: row.messages]
            assert all(card.display and card.filled for card in view.cards)
            assert not any(card.display for card in mounted[row.messages :])
        assert longest > 2


@pytest.mark.parametrize("synced", ["before-the-start", "with-ctrl-r"])
async def test_with_a_new_cache_db_an_archived_conversation_shows_once_after_a_sync(
    tmp_path: Path, synced: str
) -> None:
    """The made mailbox, archived whole, its conversation then gone from the server, and
    cache.db deleted: the start's indexing reads the copies' files, and once a sync has swept
    the account, before the start or with ctrl+r after it, INBOX lists the conversation once,
    with every message, Sent's too; the thread view shows them all, and every row's count in
    the list is what the thread view shows (#103)."""
    server = garden_server()
    backends = made_backends(tmp_path / "garden", server)
    path = backends.data_dir / CACHE_FILE
    vault = open_vault(backends.default_vault, create=True, check_mounts=False)
    with closing(connect(path, CACHE)) as cache, closing(vault.open_db()) as vault_db:
        done = archive(server, cache, vault, vault_db, "work")
        assert done is not None and done.total == LENGTH + 2
        placed = cache.execute(
            "SELECT f.name, s.uid FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE s.message_id LIKE '<garden-%'"
        ).fetchall()
    for folder in ("INBOX", "Sent"):  # The two messages on their own stay.
        server.expunge(folder, [uid for name, uid in placed if name == folder])
    for each in backends.data_dir.glob(f"{CACHE_FILE}*"):
        each.unlink()  # Disposable (D8).
    if synced == "before-the-start":
        with closing(connect(path, CACHE)) as cache, server.connect() as session:
            assert sync_account(session, cache, "work").swept
    app = app_of(backends)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await until(pilot, lambda: app._indexed and "index" not in app.jobs, "the indexing")
        messages = app.query_one(MessageList)
        if synced == "with-ctrl-r":
            await settle(pilot, seconds=30)
            assert messages.rows > 3  # Each copy on its own, until a sync.
            await pilot.press("ctrl+r")
            await until(pilot, lambda: "sync" not in app.jobs, "the sync")
        await settle(pilot, seconds=30)
        assert messages.rows == 3
        row = messages.current
        assert row is not None and row.messages == LENGTH and row.kind == listing.VAULT
        reader = app.query_one(ReaderPane)
        assert reader.in_conversation and len(reader.members) == LENGTH
        shown = reader.query_one(ThreadView).rows
        assert len(shown) == LENGTH and {each.place for each in shown} == {"INBOX", "Sent"}
        for index in range(messages.rows):
            messages.move_to(index)
            await settle(pilot, seconds=30)
            row = messages.current
            assert row is not None
            if row.messages > 1:
                assert len(reader.members) == len(reader.query_one(ThreadView).rows)
                assert len(reader.members) == row.messages
        assert not any("thread" in note for note in notes(app))


async def test_a_reply_whose_header_row_cant_be_read_shows_in_its_conversation(
    tmp_path: Path,
) -> None:
    """A reply whose header row sync couldn't read, and whose References name the message it
    answers, is in that message's conversation after the sync, by its own header (#136):
    INBOX lists the conversation once, counting both messages, the row shows both when it
    expands, and the thread view shows both, as many as the row counts."""
    server = FakeImapServer()
    server.add_folder("Sent", special_use="\\Sent")
    server.add_message("INBOX", note("question"), internal_date=START)
    server.add_message("INBOX", single(0), internal_date=START - timedelta(days=1))
    backends = made_backends(tmp_path / "minimal", server)
    answer = note("answer", references=["question"])
    server.add_message("Sent", answer, internal_date=START + timedelta(hours=1))
    with closing(connect(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with server.connect() as session:
            reading = Unreadable(session, unreadable("answer"))
            assert sync_account(reading, cache, "work").swept  # type: ignore[arg-type]
        (flag,) = cache.execute(
            "SELECT unreadable_headers FROM server_messages "
            "WHERE message_id = '<answer@example.com>'"
        ).fetchone()
    assert flag == 1  # A minimal row.
    app = app_of(backends)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        messages = app.query_one(MessageList)
        assert messages.rows == 2  # The conversation, and the note on its own.
        row = messages.current
        assert row is not None and row.messages == 2
        reader = app.query_one(ReaderPane)
        assert reader.in_conversation and len(reader.members) == row.messages
        shown = reader.query_one(ThreadView).rows
        assert len(shown) == row.messages and len(cards(app)) == row.messages
        assert {each.place for each in shown} == {"INBOX", "Sent"}
        text = "\n".join(screen_text(app))
        assert "question." in text and "answer." in text  # Each card's body.
        assert messages.expand_conversation()
        await settle(pilot)
        assert messages.rows == 2 + row.messages


async def test_on_gmail_a_reply_whose_header_row_cant_be_read_shows_in_its_conversation(
    tmp_path: Path,
) -> None:
    """On Gmail, a reply whose header row sync couldn't read is in its conversation after the
    sync, by the X-GM-THRID that the minimal fetch reads (#242), though its header names no
    parent: INBOX, a view of All Mail, lists the conversation once, counting both messages, and
    the thread view shows both, as many as the row counts."""
    server = FakeImapServer(gmail=True)
    server.add_message("INBOX", note("question"), internal_date=START, gm_thrid=7)
    server.add_message("INBOX", single(0), internal_date=START - timedelta(days=1))
    backends = made_backends(tmp_path / "gmail", server)
    answer = note("answer", subject="Re: Plans for Friday")  # It names no parent.
    when = START + timedelta(hours=1)
    server.add_message("[Gmail]/Sent Mail", answer, internal_date=when, gm_thrid=7)
    with closing(connect(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with server.connect() as session:
            reading = Unreadable(session, unreadable("answer"))
            assert sync_account(reading, cache, "work").swept  # type: ignore[arg-type]
        held = cache.execute(
            "SELECT unreadable_headers, minimal_gm_thrid FROM server_messages "
            "WHERE message_id = '<answer@example.com>'"
        ).fetchone()
    assert held == (1, 7)  # A minimal row, with Gmail's conversation.
    app = app_of(backends)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        messages = app.query_one(MessageList)
        assert messages.rows == 2  # The conversation, and the note on its own.
        row = messages.current
        assert row is not None and row.messages == 2
        reader = app.query_one(ReaderPane)
        assert reader.in_conversation and len(reader.members) == row.messages
        shown = reader.query_one(ThreadView).rows
        assert len(shown) == row.messages and len(cards(app)) == row.messages
        text = "\n".join(screen_text(app))
        assert "question." in text and "answer." in text  # Each card's body.


async def test_on_gmail_with_a_new_cache_db_a_reply_only_in_the_vault_shows_in_its_conversation(
    tmp_path: Path,
) -> None:
    """On Gmail, a reply archived, then gone from Gmail, whose header names nothing of its
    conversation, is in it again once cache.db is deleted, by the X-GM-THRID the vault kept for
    it: after a sync and the start's indexing, INBOX lists the conversation once, counting both
    messages, the row shows both when it expands, and the thread view shows both, as many as
    the row counts (#157)."""
    server = FakeImapServer(gmail=True)
    server.add_message("INBOX", note("question"), internal_date=START, gm_thrid=7)
    server.add_message("INBOX", single(0), internal_date=START - timedelta(days=1))
    answer = note("answer", subject="Re: Plans for Friday")  # It names no parent.
    when = START + timedelta(hours=1)
    uid = server.add_message(
        "[Gmail]/All Mail", answer, labels={"\\Inbox"}, internal_date=when, gm_thrid=7
    )
    backends = made_backends(tmp_path / "gmail", server)
    path = backends.data_dir / CACHE_FILE
    vault = open_vault(backends.default_vault, create=True, check_mounts=False)
    with closing(connect(path, CACHE)) as cache, closing(vault.open_db()) as vault_db:
        done = archive(server, cache, vault, vault_db, "work")
        assert done is not None and done.total == 3
    leave_gmail(server, uid)
    for each in backends.data_dir.glob(f"{CACHE_FILE}*"):
        each.unlink()  # Disposable (D8).
    with closing(connect(path, CACHE)) as cache, server.connect() as session:
        assert sync_account(session, cache, "work").swept
    app = app_of(backends)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await until(pilot, lambda: app._indexed and "index" not in app.jobs, "the indexing")
        await settle(pilot, seconds=30)
        messages = app.query_one(MessageList)
        assert messages.rows == 2  # The conversation, and the note on its own.
        row = messages.current
        assert row is not None and row.messages == 2
        reader = app.query_one(ReaderPane)
        assert reader.in_conversation and len(reader.members) == row.messages
        shown = reader.query_one(ThreadView).rows
        assert len(shown) == row.messages and len(cards(app)) == row.messages
        text = "\n".join(screen_text(app))
        assert "question." in text and "answer." in text  # Each card's body.
        assert messages.expand_conversation()
        await settle(pilot)
        assert messages.rows == 2 + row.messages
        assert not any("thread" in note for note in notes(app))


def test_the_made_conversation_is_one_thread(tmp_path: Path) -> None:
    """The made mailbox's conversation is one thread across INBOX and Sent, as sync left it."""
    backends = made_backends(tmp_path / "made", garden_server())
    with closing(connect(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        threads = {
            thread
            for (thread,) in cache.execute(
                "SELECT thread FROM server_messages WHERE message_id LIKE '<garden-%'"
            )
        }
    assert len(threads) == 1
