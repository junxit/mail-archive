"""The thread view: a conversation's messages as one stack, in the reader (#10, docs/PLAN.md §6.1).

Each message is a card: a line saying where it lives, who wrote it, when, and the folder it is
in, then its body, with its quotes and signature folded as the reader folds one message's
(:class:`~mail_archive.tui.widgets.body.MessageBody`, from :func:`mail_archive.core.mime.fold`),
its links and its attachments. One card is the current one, marked: the reader's keys for links,
attachments and the source act on its message, and ``Enter`` and ``space`` open or close its
folds. The reader fills each card once its message is opened, and says what it can't open, as
it does for one message.

A card keeps its body's widgets while the reader opens the conversation's other messages, so
opening one more costs only its own card. The cards are kept from one conversation to the next
too: the next conversation's messages go in them, each body in the widgets of the one before,
as :meth:`MessageBody.show` keeps them, and the cards over are hidden. Moving the cursor down
the list then makes and drops no widgets: their reference cycles would wait for the garbage
collector, whose pauses fall on the UI thread. The chat view (#22) can show the same
conversation as bubbles, from the same rows and the same bodies.

Every string from mail is drawn through ``one_line()`` or ``safe_text()`` as Rich ``Text``,
never as markup (D20).
"""

from collections.abc import Sequence
from datetime import tzinfo
from typing import Any

from rich.style import Style
from rich.text import Text
from textual.containers import Vertical
from textual.css.query import NoMatches
from textual.widget import AwaitMount
from textual.widgets import Static

from mail_archive.core.listing import Row
from mail_archive.core.mime import Block
from mail_archive.tui.text import full_date, one_line, sender
from mail_archive.tui.theme import STATE_COLORS, UNICODE, Glyphs, color
from mail_archive.tui.widgets.body import MessageBody

#: What a card's body says until its message is opened.
OPENING = "Opening…"

#: How many cards the view keeps, shown or hidden, for the conversations that come next: a
#: longer one has more made, which go once it does.
KEPT_CARDS = 100


class MessageCard(Vertical):
    """One message of a conversation: its line, then its body, links and attachments.

    Attributes:
        row: The message.
        current: Whether the keys act on it.
        filled: Whether its body, or why it couldn't be opened, has arrived.
    """

    DEFAULT_CSS = """
    MessageCard { height: auto; margin-bottom: 1; }
    MessageCard > .card-note { color: $text-muted; }
    MessageCard > MessageBody { height: auto; }
    MessageCard > .card-links { margin-top: 1; }
    """

    def __init__(
        self,
        row: Row,
        *,
        glyphs: Glyphs = UNICODE,
        tz: tzinfo | None = None,
        current: bool = False,
        **options: Any,
    ) -> None:
        """Make a card, its message not yet opened.

        Args:
            row: The message, with the folder it is in (:attr:`Row.place`).
            glyphs: The glyph set.
            tz: The zone dates are shown in; None for the local one.
            current: Whether the keys act on it.
            **options: Textual's widget options.
        """
        super().__init__(**options)
        self.row = row
        self.current = current
        self.filled = False
        self._glyphs = glyphs
        self._tz = tz
        self._note = Text(OPENING, style="dim italic")
        self._blocks: tuple[Block, ...] = ()
        self._links = Text()
        self._attachments = Text()

    def compose(self) -> Any:
        """Lay out its line, a note, its body, its links and its attachments.

        Yields:
            The parts.
        """
        yield Static(self._line(), classes="card-line")
        note = Static(self._note, classes="card-note")
        note.display = bool(self._note.plain)
        yield note
        body = MessageBody(self._blocks, classes="card-body")
        body.display = bool(self._blocks)
        yield body
        links = Static(self._links, classes="card-links")
        links.display = bool(self._links.plain)
        yield links
        attachments = Static(self._attachments, classes="card-attachments")
        attachments.display = bool(self._attachments.plain)
        yield attachments

    def _line(self) -> Text:
        """Its line: the current mark, its state's glyph, who wrote it, when, and where it is."""
        row = self.row
        line = Text()
        line.append(f"{self._glyphs.cursor if self.current else ' '} ", style="bold")
        shade = color(self, STATE_COLORS[row.state.place]) if self.is_attached else Style()
        line.append(self._glyphs.places[row.state.place], style=shade + Style(bold=True))
        line.append(" ")
        line.append(sender(row.from_name, row.from_address), style="bold")
        when = full_date(row.date, self._tz)
        if when:
            line.append(f" · {when}", style="dim")
        if row.place:
            line.append(f" · {one_line(row.place)}", style="dim")
        return line

    def on_mount(self) -> None:
        """Draw its line again, now that the theme's colors can be read."""
        self._redraw_line()

    def _redraw_line(self) -> None:
        try:
            self.query_one(".card-line", Static).update(self._line())
        except NoMatches:  # Not composed yet: compose draws it.
            pass

    def mark(self, current: bool) -> None:
        """Make the card the current one, or not.

        Args:
            current: Whether the keys act on it.
        """
        self.current = current
        self._redraw_line()

    def redraw(self, glyphs: Glyphs) -> None:
        """Draw the card's line again, with a glyph set and the theme's colors, as after either
        changed.

        Args:
            glyphs: The glyph set.
        """
        self._glyphs = glyphs
        self._redraw_line()

    def reset(self, row: Row, *, current: bool) -> None:
        """Show another message, not yet opened, in the card: its widgets stay, its body's
        hidden until the message's body comes, which they then show.

        Args:
            row: The message, with the folder it is in (:attr:`Row.place`).
            current: Whether the keys act on it.
        """
        self.row = row
        self.current = current
        self.filled = False
        self._note = Text(OPENING, style="dim italic")
        self._blocks = ()
        self._links = Text()
        self._attachments = Text()
        try:
            note = self.query_one(".card-note", Static)
            body = self.query_one(MessageBody)
            links = self.query_one(".card-links", Static)
            attachments = self.query_one(".card-attachments", Static)
        except NoMatches:  # Not composed yet: compose lays out what was given.
            return
        self._redraw_line()
        note.update(self._note)
        note.display = True
        body.display = False
        links.update(self._links)
        links.display = False
        attachments.update(self._attachments)
        attachments.display = False

    def fill(
        self,
        blocks: Sequence[Block],
        *,
        note: Text | None = None,
        links: Text | None = None,
        attachments: Text | None = None,
    ) -> None:
        """Show what opening the message gave: its body, or a note saying why there is none.

        Args:
            blocks: Its body's blocks, from :func:`~mail_archive.core.mime.fold`.
            note: What to say above the body, such as why it couldn't be opened.
            links: The list of its links.
            attachments: The list of its attachments.
        """
        self.filled = True
        self._note = note if note is not None else Text()
        self._blocks = tuple(blocks)
        self._links = links if links is not None else Text()
        self._attachments = attachments if attachments is not None else Text()
        try:
            note_widget = self.query_one(".card-note", Static)
            body = self.query_one(MessageBody)
            links_widget = self.query_one(".card-links", Static)
            attachments_widget = self.query_one(".card-attachments", Static)
        except NoMatches:  # Not composed yet: compose lays out what was given.
            return
        note_widget.update(self._note)
        note_widget.display = bool(self._note.plain)
        body.show(self._blocks)
        body.display = bool(self._blocks)
        links_widget.update(self._links)
        links_widget.display = bool(self._links.plain)
        attachments_widget.update(self._attachments)
        attachments_widget.display = bool(self._attachments.plain)

    def toggle_folds(self) -> bool:
        """Open every fold of its body, or close them all once all are open.

        Returns:
            Whether there was a fold to toggle.
        """
        try:
            body = self.query_one(MessageBody)
        except NoMatches:
            return False
        return body.display and body.toggle_folds()


class ThreadView(Vertical):
    """A conversation's messages, one card each, in the order the config gives.

    Attributes:
        cards: The cards shown, in order.
        current: The current card's place among them.
    """

    DEFAULT_CSS = """
    ThreadView { height: auto; }
    """

    def __init__(
        self, *, glyphs: Glyphs = UNICODE, tz: tzinfo | None = None, **options: Any
    ) -> None:
        """Make an empty view.

        Args:
            glyphs: The glyph set.
            tz: The zone dates are shown in; None for the local one.
            **options: Textual's widget options.
        """
        super().__init__(**options)
        self.glyphs = glyphs
        self._tz = tz
        self.cards: list[MessageCard] = []
        self.current = 0
        self._kept: list[MessageCard] = []  # Every card mounted, those shown first.

    def show(self, rows: Sequence[Row], current: int) -> AwaitMount:
        """Lay out a card for each message, none opened yet, in place of the cards before.

        The cards before take the messages in turn, and more are made only for more messages
        than there are cards; those left over are hidden, kept for the conversations to come,
        up to :data:`KEPT_CARDS`.

        Args:
            rows: The messages, in the order they show.
            current: The current one's place among them.

        Returns:
            What to await for the cards made to be mounted; they are, awaited or not.
        """
        self.current = current
        kept = self._kept
        for number, (card, row) in enumerate(zip(kept, rows, strict=False)):
            card.reset(row, current=number == current)
            card.display = True
        for card in kept[len(rows) :]:
            card.display = False
        made = [
            MessageCard(row, glyphs=self.glyphs, tz=self._tz, current=number == current)
            for number, row in enumerate(rows[len(kept) :], start=len(kept))
        ]
        keep = max(len(rows), KEPT_CARDS)
        if len(kept) > keep:
            self.remove_children(kept[keep:])
            del kept[keep:]
        kept.extend(made)
        self.cards = kept[: len(rows)]
        return self.mount_all(made)

    def update(self, rows: Sequence[Row], current: int) -> None:
        """Show the same messages' rows again, as with other states, in their cards.

        Args:
            rows: The messages, in the order their cards show, one for each card.
            current: The current one's place among them.
        """
        self.current = current
        for number, (card, row) in enumerate(zip(self.cards, rows, strict=True)):
            card.row = row
            card.mark(number == current)

    def redraw(self, glyphs: Glyphs) -> None:
        """Draw every card's line again, with a glyph set and the theme's colors, as after either
        changed; the cards kept hidden too, for when they show again.

        Args:
            glyphs: The glyph set.
        """
        self.glyphs = glyphs
        for card in self._kept:
            card.redraw(glyphs)

    def card(self, row: Row) -> MessageCard | None:
        """The card of a message, by its kind and id."""
        key = (row.kind, row.id)
        return next((card for card in self.cards if (card.row.kind, card.row.id) == key), None)

    @property
    def current_card(self) -> MessageCard | None:
        """The current card, if there is one."""
        return self.cards[self.current] if 0 <= self.current < len(self.cards) else None

    def step(self, delta: int) -> MessageCard | None:
        """Make the next card current, or the one before for a negative number.

        Args:
            delta: How many cards on.

        Returns:
            The card now current; None when there is no card that far, and nothing changes.
        """
        place = self.current + delta
        if not 0 <= place < len(self.cards):
            return None
        if (old := self.current_card) is not None:
            old.mark(False)
        self.current = place
        self.cards[place].mark(True)
        return self.cards[place]
