"""The thread view's cards carry only what their messages need (#164), driven with Pilot: a
card's line, with its note below it, and its body, whose runs of text are one widget each and
whose folds are a widget each; its links and its attachments only once a message of its has
some, kept, hidden, for the messages to come. A body shows the next message's runs of text and
folds in the widgets it has of each kind, wherever each comes in it (#315).

The mailbox is made for them: one account on the fake server, whose INBOX holds a conversation
of five messages, newest, so that the app opens on it, with a link in one, an attachment in
another and an HTML part alone in a third; and the 50 messages of the garden conversation
(:mod:`tests.tui.test_conversations`), which have none of those. A mailbox of the garden
conversation alone opens on it, with cards that have shown nothing else; and one of two
conversations, each a question and a reply, opens on the one whose reply quotes the question
below its text, the other's above it.
"""

from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from rich.text import Text
from textual.app import App, ComposeResult
from textual.widgets import Static

from mail_archive.backends import Backends
from mail_archive.core.listing import Row
from mail_archive.core.mime import Block, fold
from mail_archive.core.state import MessageState, Place
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.tui.widgets.body import FoldView, MessageBody
from mail_archive.tui.widgets.reader import Loaded, Problem, ReaderPane
from mail_archive.tui.widgets.thread import OPENING, CardLine, MessageCard, ThreadView
from tests.messages import crlf
from tests.tui.helpers import SIZE, screen_text, settle
from tests.tui.test_conversations import LENGTH, ME, app_of, garden_server, made_backends
from tests.tui.test_long_conversations import conversation_at, opened, thread_view

#: When the gate conversation's first message arrived: after the garden conversation's last.
GATE_START = datetime(2026, 9, 5, 9, 0, tzinfo=UTC)

#: The gate conversation's messages' bodies, by number: plain text, but for the fourth's HTML
#: part, each with the lines its Content-Type and MIME parts take.
GATE_BODIES = (
    (
        "Content-Type: text/plain; charset=utf-8",
        "",
        "Shall we mend the garden gate on Saturday?",
        "The latch sticks again.",
        "",
        "-- ",
        "Dana",
    ),
    (
        "Content-Type: text/plain; charset=utf-8",
        "",
        "Yes. This is the hinge I mean:",
        "https://hardware.example.com/hinge",
        "",
        "On Sat, Sep 5, 2026, Dana wrote:",
        "> Shall we mend the garden gate on Saturday?",
        "",
        "-- ",
        "Tobias",
    ),
    (
        'Content-Type: multipart/mixed; boundary="mixed"',
        "",
        "--mixed",
        "Content-Type: text/plain; charset=utf-8",
        "",
        "Here is a drawing of the latch.",
        "",
        "--mixed",
        'Content-Type: application/pdf; name="latch.pdf"',
        'Content-Disposition: attachment; filename="latch.pdf"',
        "Content-Transfer-Encoding: base64",
        "",
        "JVBERi0xLjQgc3ludGhldGljIHRlc3QgYXR0YWNobWVudA==",
        "--mixed--",
    ),
    (
        "Content-Type: text/html; charset=utf-8",
        "",
        '<p>The <a href="https://hardware.example.com/paint">paint</a> came today.</p>',
    ),
    (
        "Content-Type: text/plain; charset=utf-8",
        "",
        "See you at nine.",
    ),
)

#: How many messages the gate conversation holds.
GATE_LENGTH = len(GATE_BODIES)


def gate_message(number: int) -> bytes:
    """The gate conversation's message of a number: each after the first replies to the one
    before it."""
    me = number % 2 == 1
    name, address = ("Tobias Klein", ME) if me else ("Dana Ortiz", "dana@example.com")
    when = GATE_START + timedelta(hours=number)
    lines = [
        f"Date: {when.strftime('%a, %d %b %Y %H:%M:%S +0000')}",
        f"From: {name} <{address}>",
        f"To: {'dana@example.com' if me else ME}",
        f"Subject: {'Re: ' if number else ''}Mending the gate",
        f"Message-ID: <gate-{number}@example.com>",
    ]
    if number:
        lines.append("References: " + " ".join(f"<gate-{n}@example.com>" for n in range(number)))
        lines.append(f"In-Reply-To: <gate-{number - 1}@example.com>")
    lines += ["MIME-Version: 1.0", *GATE_BODIES[number], ""]
    return crlf("\n".join(lines))


def cards_server() -> FakeImapServer:
    """The fake server with the made mailbox: the garden conversation, and the gate
    conversation, newest."""
    server = garden_server()
    for number in range(GATE_LENGTH):
        when = GATE_START + timedelta(hours=number)
        server.add_message("INBOX", gate_message(number), internal_date=when)
    return server


#: When the first message of :func:`posted_server`'s conversations arrived.
POSTED_START = datetime(2026, 9, 6, 9, 0, tzinfo=UTC)

#: The bodies of :func:`posted_server`'s two conversations, by subject, oldest first: a question,
#: then a reply that quotes it, each signed. The shed's reply quotes the question above its own
#: text, bottom-posted, and the fence's below it, top-posted; the fence's is the newer, so that
#: the app opens on it.
POSTED = {
    "Painting the shed": (
        ("Shall we paint the shed green?", "", "-- ", "Dana"),
        (
            "On Sun, Sep 6, 2026, Dana wrote:",
            "> Shall we paint the shed green?",
            "",
            "Green it is, the darker one.",
            "",
            "-- ",
            "Tobias",
        ),
    ),
    "Mending the fence": (
        ("Can you help mend the fence?", "", "-- ", "Dana"),
        (
            "Yes, I'll bring the post driver.",
            "",
            "On Mon, Sep 7, 2026, Dana wrote:",
            "> Can you help mend the fence?",
            "",
            "-- ",
            "Tobias",
        ),
    ),
}


def posted_message(subject: str, number: int, when: datetime) -> bytes:
    """A message of one of :data:`POSTED`'s conversations: its question, from Dana, or the
    reply to it, from the account's own address."""
    slug = subject.split()[-1]
    me = number == 1
    name, address = ("Tobias Klein", ME) if me else ("Dana Ortiz", "dana@example.com")
    lines = [
        f"Date: {when.strftime('%a, %d %b %Y %H:%M:%S +0000')}",
        f"From: {name} <{address}>",
        f"To: {'dana@example.com' if me else ME}",
        f"Subject: {'Re: ' if me else ''}{subject}",
        f"Message-ID: <{slug}-{number}@example.com>",
    ]
    if me:
        lines += [f"References: <{slug}-0@example.com>", f"In-Reply-To: <{slug}-0@example.com>"]
    lines += ["MIME-Version: 1.0", "Content-Type: text/plain; charset=utf-8", ""]
    return crlf("\n".join([*lines, *POSTED[subject][number], ""]))


def posted_server() -> FakeImapServer:
    """The fake server with a mailbox of :data:`POSTED`'s two conversations, a day apart."""
    server = FakeImapServer()
    for day, subject in enumerate(POSTED):
        for number in range(2):
            when = POSTED_START + timedelta(days=day, hours=number)
            server.add_message("INBOX", posted_message(subject, number, when), internal_date=when)
    return server


@pytest.fixture
def cards_mailbox(tmp_path: Path) -> Iterator[Backends]:
    """The made mailbox's backends.

    Yields:
        The backends.
    """
    yield made_backends(tmp_path / "cards", cards_server())


@pytest.fixture
def garden_mailbox(tmp_path: Path) -> Iterator[Backends]:
    """The garden conversation's mailbox, which opens on the conversation.

    Yields:
        The backends.
    """
    yield made_backends(tmp_path / "garden", garden_server())


@pytest.fixture
def posted_mailbox(tmp_path: Path) -> Iterator[Backends]:
    """The mailbox of a reply quoted below its text and one quoted above it
    (:func:`posted_server`), which opens on the first.

    Yields:
        The backends.
    """
    yield made_backends(tmp_path / "posted", posted_server())


def parts(card: MessageCard) -> list[str]:
    """The widgets a card holds, its body's too, in order: each by its kind, but the lists of
    its links and of its attachments, by what they list."""
    names = []
    for each in card.walk_children():
        if each.has_class("card-links"):
            names.append("links")
        elif each.has_class("card-attachments"):
            names.append("attachments")
        else:
            names.append(type(each).__name__)
    return names


def lists(view: ThreadView) -> list[Static]:
    """The widgets of the links and of the attachments of every card the view holds, shown or
    hidden."""
    cards = [each for each in view.children if isinstance(each, MessageCard)]
    return [each for card in cards for each in card.query(".card-links, .card-attachments")]


#: A card's parts for a reply of text, a quote and a signature, with no note, no links and no
#: attachments: 5 widgets, where it took 8 before #164, with a note, links and attachments
#: hidden.
PLAIN_REPLY = ["CardLine", "MessageBody", "Static", "FoldView", "FoldView"]

#: The gate conversation's cards' parts, oldest first, its bodies arrived.
GATE_PARTS = [
    ["CardLine", "MessageBody", "Static", "FoldView"],
    [*PLAIN_REPLY, "links"],
    ["CardLine", "MessageBody", "Static", "attachments"],
    ["CardLine", "MessageBody", "Static", "links"],
    ["CardLine", "MessageBody", "Static"],
]


async def test_a_card_for_a_message_with_no_note_links_or_attachments_mounts_none_of_them(
    garden_mailbox: Backends,
) -> None:
    """The garden conversation's messages have no note, no links and no attachments: each card
    is its line and its body, the body a widget for its text and one for each of its quote and
    its signature, so 5 widgets a card, where each took 8 before #164. The cards made spare,
    hidden for the messages to come, are a line and an empty body."""
    app = app_of(garden_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        view = thread_view(app)
        assert len(view.rows) == LENGTH and view.cards
        assert all(card.filled and card.row is not view.rows[0] for card in view.cards)
        for card in view.cards:
            assert parts(card) == PLAIN_REPLY, card.row.id
            assert len(list(card.walk_children())) == 5
        cards = [each for each in view.children if isinstance(each, MessageCard)]
        spares = [card for card in cards if not card.display]
        assert spares
        for card in spares:
            assert parts(card) == ["CardLine", "MessageBody"]


async def test_links_and_attachments_that_arrive_with_a_body_show_and_its_folds_work(
    cards_mailbox: Backends, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate conversation's cards are laid out with its bodies held back: each a line, which
    says its message is opening, and an empty body. Then the bodies arrive: a message's links
    and its attachments show under its body, in widgets made for them as they arrive, and an
    HTML part's note shows below its card's line; the cards of the messages with none have
    none. The current message's folds open and close with Enter and space, and a click on one
    opens it."""
    held: list[tuple[Row, Loaded | Problem | None]] = []
    show_message = ReaderPane.show_message

    def hold(reader: ReaderPane, row: Row, member: Row, result: Loaded | Problem | None) -> None:
        held.append((member, result))

    monkeypatch.setattr(ReaderPane, "show_message", hold)
    app = app_of(cards_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        reader, view = app.query_one(ReaderPane), thread_view(app)
        assert len(view.cards) == len(held) == GATE_LENGTH and reader.row is not None
        assert all(parts(card) == ["CardLine", "MessageBody"] for card in view.cards)
        assert all(OPENING in str(card.query_one(CardLine).render()) for card in view.cards)
        for member, result in held:  # The bodies arrive.
            show_message(reader, reader.row, member, result)
        await settle(pilot, seconds=30)
        assert all(card.filled for card in view.cards)
        assert [parts(card) for card in view.cards] == GATE_PARTS
        said = [str(card.query_one(CardLine).render()) for card in view.cards]
        assert not any(OPENING in each for each in said)
        assert "From its HTML part" in said[3] and not any("HTML" in each for each in said[:3])
        hinge = view.cards[1].query_one(".card-links", Static)
        latch = view.cards[2].query_one(".card-attachments", Static)
        paint = view.cards[3].query_one(".card-links", Static)
        assert all(each.display and each.virtual_region.height for each in (hinge, latch, paint))
        assert "[1] https://hardware.example.com/hinge" in str(hinge.content)
        assert "@ latch.pdf · application/pdf" in str(latch.content)
        assert "https://hardware.example.com/paint" in str(paint.content)
        await pilot.press("l", "k", "k", "k")  # The reply that quotes the first message.
        await settle(pilot)
        card = view.cards[1]
        assert reader.current is card.row and card.current
        folds = list(card.query(FoldView))
        await pilot.press("enter")
        await settle(pilot)
        assert [fold.opened for fold in folds] == [True, True]
        assert "> Shall we mend the garden gate" in "\n".join(screen_text(app))
        await pilot.press("space")
        await settle(pilot)
        assert [fold.opened for fold in folds] == [False, False]
        await pilot.click(folds[1])
        await settle(pilot)
        assert [fold.opened for fold in folds] == [False, True]


async def test_a_cards_lists_stay_hidden_for_the_next_messages_and_show_again_for_theirs(
    cards_mailbox: Backends,
) -> None:
    """From the gate conversation to the garden's, and back: the garden's messages take the
    gate's cards first, which keep the widgets of their links and of their attachments, hidden,
    as a body keeps its widgets, rather than leave them to the garbage collector (#115). Back on
    the gate conversation, its messages' lists show in the same widgets: none made, none
    dropped."""
    app = app_of(cards_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        view = thread_view(app)
        made = lists(view)
        assert len(made) == 3 and all(each.display for each in made)
        await opened(pilot, conversation_at(app, LENGTH))
        assert len(view.rows) == LENGTH and all(card.filled for card in view.cards)
        assert lists(view) == made and not any(each.display for each in made)
        await opened(pilot, conversation_at(app, GATE_LENGTH))
        assert [parts(card) for card in view.cards] == GATE_PARTS
        assert lists(view) == made and all(each.display for each in made)


async def test_a_card_shows_a_reply_quoted_below_or_above_its_text_in_the_same_widgets(
    posted_mailbox: Backends,
) -> None:
    """The fence's reply quotes its question below its own text, top-posted, and the shed's
    above it, bottom-posted. The replies' card shows the fence's, then the shed's, as the list's
    cursor moves to its conversation, then the fence's again: each in the widgets the card made
    for the first, its run of text and its two folds, the quote's and the signature's, put in
    the order of the body it shows, none made and none removed (#315). Each time, the folds say
    what they hide, closed, and open and close with Enter, space and a click."""
    app = app_of(posted_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=30)
        await pilot.press("l")  # The reader, whose Enter and space open and close folds.
        reader, view = app.query_one(ReaderPane), thread_view(app)
        card = view.cards[1]
        body = card.query_one(MessageBody)
        text, quote, signature = body.children
        assert isinstance(quote, FoldView) and isinstance(signature, FoldView)
        steps = [  # The list's row to move to, if any; the conversation; the body's widgets.
            (None, "Mending the fence", [text, quote, signature]),
            (1, "Painting the shed", [quote, text, signature]),
            (0, "Mending the fence", [text, quote, signature]),
        ]
        for index, subject, order in steps:
            if index is not None:
                await opened(pilot, index)
            question, reply = POSTED[subject]
            own = next(line for line in reply if line and not line.startswith(("On ", ">")))
            assert view.cards[1] is card and card.row is reader.current, subject
            assert card.row.subject == f"Re: {subject}"
            assert list(body.children) == order, subject
            assert str(text.content) == own
            assert str(quote.content) == "▸ 2 quoted lines"
            assert str(signature.content) == "▸ signature"
            await pilot.press("enter")
            await settle(pilot)
            assert quote.opened and signature.opened, subject
            assert f"> {question[0]}" in "\n".join(screen_text(app))
            await pilot.press("space")
            await settle(pilot)
            assert not (quote.opened or signature.opened), subject
            await pilot.click(quote)
            await settle(pilot)
            assert body.opened == (True, False), subject


#: A message's row, for a card on its own.
ROW = Row(
    kind=0,
    id=1,
    internal_date=None,
    date=None,
    from_name="Dana Ortiz",
    from_address="dana@example.com",
    subject="Mending the gate",
    unread=False,
    starred=False,
    attachment=True,
    state=MessageState(Place.SERVER_ONLY),
)


class OneCard(App[None]):
    """An app of one card, its message not yet opened."""

    def compose(self) -> ComposeResult:
        """Lay out the card.

        Yields:
            The card.
        """
        yield MessageCard(ROW)


async def test_links_made_later_go_between_a_cards_body_and_its_attachments() -> None:
    """A card that has shown a message's attachments, given one with links too, mounts the
    widget of the links after its body and before the attachments', which it keeps; and shown
    as opening again, it hides both."""
    app = OneCard()
    async with app.run_test() as pilot:
        card = app.query_one(MessageCard)
        assert parts(card) == ["CardLine", "MessageBody"]
        blocks = fold(["Here is a drawing of the latch."])
        listed = Text("Attachments\n@ latch.pdf")
        card.fill(blocks, attachments=listed)
        await pilot.pause()
        assert parts(card) == ["CardLine", "MessageBody", "Static", "attachments"]
        attachments = card.query_one(".card-attachments", Static)
        card.reset(ROW, current=False)
        card.fill(blocks, links=Text("Links\n[1] https://example.com/"), attachments=listed)
        await pilot.pause()
        assert parts(card) == ["CardLine", "MessageBody", "Static", "links", "attachments"]
        assert card.query_one(".card-attachments", Static) is attachments
        links = card.query_one(".card-links", Static)
        card.reset(ROW, current=False)
        await pilot.pause()
        assert not (links.display or attachments.display)
        assert OPENING in str(card.query_one(CardLine).render())


class OneBody(App[None]):
    """An app of one message's body."""

    def __init__(self, blocks: Sequence[Block]) -> None:
        """Make the app.

        Args:
            blocks: The body's blocks.
        """
        super().__init__()
        self.blocks = blocks

    def compose(self) -> ComposeResult:
        """Lay out the body.

        Yields:
            The body.
        """
        yield MessageBody(self.blocks)


async def test_a_run_of_text_is_one_widget_however_its_blocks_came_and_each_fold_is_one() -> None:
    """Where a quote of blank lines comes to nothing between two runs of text, as an HTML
    part's can, the two show as one widget, a blank line between them, as the space between
    two widgets showed them. The next message's text, quote, text and signature are a widget
    each, the first in the same widget as before; and its folds open and close."""
    blocks = fold(["Hello", "", "World"], [False, True, False])
    assert [block.fold for block in blocks] == [None, None]
    app = OneBody(blocks)
    async with app.run_test() as pilot:
        body = app.query_one(MessageBody)
        assert [type(each) for each in body.children] == [Static]
        text = body.children[0]
        assert isinstance(text, Static) and str(text.content) == "Hello\n\nWorld"
        assert [line.rstrip() for line in screen_text(app)[:4]] == ["Hello", "", "World", ""]
        replied = ["Thanks.", "On Sat, Dana wrote:", "> Hello", "", "Later.", "", "-- ", "Dana"]
        body.show(fold(replied))
        await pilot.pause()
        assert [type(each) for each in body.children] == [Static, FoldView, Static, FoldView]
        assert body.children[0] is text and str(text.content) == "Thanks."
        assert body.toggle_folds() and body.opened == (True, True)
        assert body.toggle_folds() and body.opened == (False, False)


async def test_a_body_keeps_its_widgets_by_kind_and_makes_or_removes_only_those_over() -> None:
    """A body shows the next message's runs of text in its widgets for runs of text, and its
    folds in its widgets for folds, in the order the message has them (#315). A reply quoted
    between its lines, after one quoted below its text, takes its first run of text and its
    first two folds in the widgets of those, each fold open as it is to be, and makes a widget
    for the run of text and the fold it has over; a note of one run of text then keeps the
    first run of text's widget, and removes the others; and a reply quoted above its text
    after it makes a fold's widget, put before that run of text's. Its folds open and close."""
    top = fold(["Thanks, see you.", "", "On Sat, Dana wrote:", "> Shall we meet?", "-- ", "Tobias"])
    app = OneBody(top)
    async with app.run_test() as pilot:
        body = app.query_one(MessageBody)
        text, quote, signature = body.children
        assert isinstance(quote, FoldView) and isinstance(signature, FoldView)
        between = [
            "On Sat, Dana wrote:",
            "> Shall we meet?",
            "Yes, at nine.",
            "> And the gate?",
            "Next week.",
            "-- ",
            "Tobias",
        ]
        body.show(fold(between), opened=(False, True))
        await pilot.pause()
        shown = list(body.children)
        assert shown[:3] == [quote, text, signature]
        assert [type(each) for each in shown[3:]] == [Static, FoldView]
        assert [str(each.content) for each in shown] == [
            "▸ 2 quoted lines",
            "Yes, at nine.",
            "▾ 1 quoted line\n> And the gate?",
            "Next week.",
            "▸ signature",
        ]
        assert body.opened == (False, True, False)
        assert body.toggle_folds() and body.opened == (True, True, True)
        body.show(fold(["A note."]))
        await pilot.pause()
        assert list(body.children) == [text] and str(text.content) == "A note."
        assert not any(each.is_attached for each in shown if each is not text)
        assert body.opened == () and not body.toggle_folds()
        body.show(fold(["On Sat, Dana wrote:", "> Shall we meet?", "Yes, at nine."]))
        await pilot.pause()
        made, again = body.children
        assert isinstance(made, FoldView) and made not in shown and again is text
        assert [str(each.content) for each in body.children] == [
            "▸ 2 quoted lines",
            "Yes, at nine.",
        ]
        assert body.toggle_folds() and body.opened == (True,)
