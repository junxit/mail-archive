"""The thread view: a conversation's messages as one stack, in the reader (#10, docs/PLAN.md §6.1).

Each message is a card: a line saying where it lives, who wrote it, when, and the folder it is
in, then its body, with its quotes and signature folded as the reader folds one message's
(:class:`~mail_archive.tui.widgets.body.MessageBody`, from :func:`mail_archive.core.mime.fold`),
its links and its attachments. One card is the current one, marked: the reader's keys for links,
attachments and the source act on its message, and ``Enter`` and ``space`` open or close its
folds. The reader fills each card once its message is opened, and says what it can't open, as
it does for one message.

A long conversation shows cards only for the messages near what is in view (#114): at first,
:data:`BATCH` on either side of the one it opens at, and :data:`BATCH` more at a time as what is
in view nears either end of those shown, which the reader watches. A line above them and one
below say how many messages aren't shown. Past :data:`SHOWN_CARDS`, the cards more than two
screens out of view are hidden, and kept for the messages to come. Each body that arrives is
then laid out with the cards shown, not with every card of the conversation, so opening one
costs about the same for each message, however long it is. ``j`` and ``k`` reach every
message: a card is shown for one that has none.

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
from textual.widget import AwaitMount, Widget
from textual.widgets import Static

from mail_archive.core.listing import Row
from mail_archive.core.mime import Block
from mail_archive.tui.text import count, full_date, one_line, sender
from mail_archive.tui.theme import STATE_COLORS, UNICODE, Glyphs, color
from mail_archive.tui.widgets.body import MessageBody

#: What a card's body says until its message is opened.
OPENING = "Opening…"

#: How many cards the view keeps, shown or hidden, for the conversations that come next: more
#: shown at once have more made, which go once fewer are.
KEPT_CARDS = 100

#: How many messages' cards the view shows at first on either side of the one it opens at, and
#: how many more it shows at a time as what is in view nears either end of those shown (#114).
BATCH = 10

#: How many cards the view shows before it hides those far out of view (#114).
SHOWN_CARDS = 40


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
    """A conversation's messages, in the order the config gives: a card each for those near
    what is in view, between a line above and a line below that say how many more there are.

    Attributes:
        rows: Every message of the conversation, in order.
        cards: The cards shown, in order: those of ``rows[first : first + len(cards)]``.
        first: The first card's message's place among the rows.
        current: The current message's place among the rows.
    """

    DEFAULT_CSS = """
    ThreadView { height: auto; }
    ThreadView > .thread-more { color: $text-muted; }
    ThreadView > .thread-above { margin-bottom: 1; }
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
        self.rows: list[Row] = []
        self.cards: list[MessageCard] = []
        self.first = 0
        self.current = 0
        self._spare: list[MessageCard] = []  # Mounted and hidden, for the messages to come.
        self._above = Static(Text(), classes="thread-more thread-above")
        self._below = Static(Text(), classes="thread-more thread-below")

    def compose(self) -> Any:
        """Lay out the lines that say how many messages aren't shown, hidden while there are
        none; the cards go between them.

        Yields:
            The lines.
        """
        self._above.display = False
        yield self._above
        self._below.display = False
        yield self._below

    def show(self, rows: Sequence[Row], current: int, *, near: int | None = None) -> AwaitMount:
        """Lay out cards for the messages around one, none opened yet, in place of the cards
        before: :data:`BATCH` on either side of it, as far as there are messages.

        The cards before take the messages in turn, and more are made only for more messages
        than there are cards; those left over are hidden, kept for the messages to come, up to
        :data:`KEPT_CARDS`.

        Args:
            rows: The messages, in the order they show.
            current: The current one's place among them.
            near: The place of the message to show cards around; None for the current one.

        Returns:
            What to await for the cards made to be mounted; they are, awaited or not.
        """
        self.rows = list(rows)
        self.current = current
        middle = current if near is None else near
        first = max(0, middle - BATCH)
        wanted = self.rows[first : middle + BATCH + 1]
        kept = [child for child in self.children if isinstance(child, MessageCard)]
        for place, (card, row) in enumerate(zip(kept, wanted, strict=False), start=first):
            card.reset(row, current=place == current)
            card.display = True
        for card in kept[len(wanted) :]:
            card.display = False
        made = [
            MessageCard(row, glyphs=self.glyphs, tz=self._tz, current=place == current)
            for place, row in enumerate(wanted[len(kept) :], start=first + len(kept))
        ]
        keep = max(len(wanted), KEPT_CARDS)
        if len(kept) > keep:
            self.remove_children(kept[keep:])
            del kept[keep:]
        self.first = first
        self.cards = [*kept[: len(wanted)], *made]
        self._spare = kept[len(wanted) :]
        self._draw_lines()
        if not made:
            return AwaitMount(self, [])
        return self.mount_all(made, before=self._below)

    def extend(self, before: int = 0, after: int = 0) -> None:
        """Show cards for more of the messages, none opened yet: some before the first card
        shown and some after the last, as far as there are messages. The cards kept hidden
        take them first.

        Args:
            before: How many more before.
            after: How many more after.
        """
        cards = list(self.cards)
        first = self.first
        for place in range(first - 1, max(0, first - before) - 1, -1):
            card = self._card_for(place)
            self._put(card, before=cards[0] if cards else self._below)
            cards.insert(0, card)
            first = place
        end = first + len(cards)
        for place in range(end, min(len(self.rows), end + after)):
            card = self._card_for(place)
            if cards:
                self._put(card, after=cards[-1])
            else:
                self._put(card, before=self._below)
            cards.append(card)
        self.first, self.cards = first, cards
        self._draw_lines()

    def drop(self, before: int = 0, after: int = 0) -> None:
        """Hide some of the first cards shown and of the last, keeping them for the messages to
        come; one card stays shown at least.

        Args:
            before: How many of the first.
            after: How many of the last.
        """
        before = max(0, min(before, len(self.cards) - 1))
        after = max(0, min(after, len(self.cards) - 1 - before))
        kept = self.cards[before : len(self.cards) - after]
        gone = [*self.cards[:before], *self.cards[len(self.cards) - after :]]
        for card in gone:
            card.display = False
        self._spare.extend(gone)
        self.first += before
        self.cards = kept
        self._draw_lines()

    def reveal(self, place: int) -> None:
        """Show a message's card: with those between it and the cards shown, or, for a message
        more than :data:`BATCH` from them, with cards around it in their place.

        Args:
            place: The message's place among the rows.
        """
        end = self.first + len(self.cards)
        if self.first <= place < end:
            return
        if self.first - BATCH <= place < self.first:
            self.extend(before=self.first - place)
        elif end <= place < end + BATCH:
            self.extend(after=place - end + 1)
        else:
            self.show(self.rows, self.current, near=place)

    def _card_for(self, place: int) -> MessageCard:
        """A card for a message, shown: one kept hidden, given the message, or a new one, which
        :meth:`_put` mounts."""
        row = self.rows[place]
        current = place == self.current
        if self._spare:
            card = self._spare.pop()
            card.reset(row, current=current)
            card.display = True
            return card
        return MessageCard(row, glyphs=self.glyphs, tz=self._tz, current=current)

    def _put(
        self, card: MessageCard, *, before: Widget | None = None, after: Widget | None = None
    ) -> None:
        """Put a card in its place among the cards: moved there, or mounted there if new."""
        if card.parent is self:
            if before is not None:
                self.move_child(card, before=before)
            elif after is not None:
                self.move_child(card, after=after)
        else:
            self.mount(card, before=before, after=after)

    def _draw_lines(self) -> None:
        """Say how many messages there are above the cards shown and below them, if any."""
        above = self.first
        below = len(self.rows) - self.first - len(self.cards)
        self._above.update(Text(f"{count(above, 'more message')} above", style="dim italic"))
        self._above.display = above > 0
        self._below.update(Text(f"{count(below, 'more message')} below", style="dim italic"))
        self._below.display = below > 0

    def update(self, rows: Sequence[Row], current: int) -> None:
        """Show the same messages' rows again, as with other states, in their cards.

        Args:
            rows: The messages, in the order they show, as many as before.
            current: The current one's place among them.
        """
        self.rows = list(rows)
        self.current = current
        for place, card in enumerate(self.cards, start=self.first):
            card.row = self.rows[place]
            card.mark(place == current)

    def redraw(self, glyphs: Glyphs) -> None:
        """Draw every card's line again, with a glyph set and the theme's colors, as after either
        changed; the cards kept hidden too, for when they show again.

        Args:
            glyphs: The glyph set.
        """
        self.glyphs = glyphs
        for card in [*self.cards, *self._spare]:
            card.redraw(glyphs)

    def card(self, row: Row) -> MessageCard | None:
        """The card of a message, by its kind and id, if it is shown."""
        key = (row.kind, row.id)
        return next((card for card in self.cards if (card.row.kind, card.row.id) == key), None)

    @property
    def current_card(self) -> MessageCard | None:
        """The current message's card, if it is shown."""
        place = self.current - self.first
        return self.cards[place] if 0 <= place < len(self.cards) else None

    def step(self, delta: int) -> MessageCard | None:
        """Make the next message current, or the one before for a negative number, its card
        shown if it wasn't (:meth:`reveal`). Past :data:`SHOWN_CARDS` and a :data:`BATCH`
        more, as when keys come faster than the reader hides the cards far out of view, those
        farthest behind are hidden.

        Args:
            delta: How many messages on.

        Returns:
            The card now current; None when there is no message that far, and nothing changes.
        """
        place = self.current + delta
        if not 0 <= place < len(self.rows):
            return None
        if (old := self.current_card) is not None:
            old.mark(False)
        self.current = place
        self.reveal(place)
        excess = len(self.cards) - SHOWN_CARDS - BATCH
        if excess > 0 and delta > 0:
            self.drop(before=min(excess, place - self.first))
        elif excess > 0:
            self.drop(after=min(excess, self.first + len(self.cards) - 1 - place))
        card = self.cards[place - self.first]
        card.mark(True)
        return card
