"""The thread view: a conversation's messages as one stack, in the reader (#10, docs/PLAN.md §6.1).

Each message is a card: a line saying where it lives, who wrote it, when, and the folder it is
in, and of a search's conversation whether it is one of the search's hits (#289), then its
body, with its quotes and signature folded as the reader folds one message's
(:class:`~mail_archive.tui.widgets.body.MessageBody`, from :func:`mail_archive.core.mime.fold`),
its links and its attachments. One card is the current one, marked: the reader's keys for links,
attachments and the source act on its message, and ``Enter`` and ``space`` open or close its
folds. The reader fills each card once its message is opened, and says what it can't open, as
it does for one message.

A card carries only the widgets its messages need (#164): what it says of its message, such as
that it is opening, is drawn below its line, in the line's widget (:class:`CardLine`), and a
widget for its links, or for its attachments, is made only once a message of its has some, then
kept, hidden while its message has none. Its body makes a widget of each run of text and of
each fold. So a card whose messages have no links and no attachments is its line and its body.

A long conversation shows cards only for the messages near what is in view (#114): at first,
:data:`SHOWN_CARDS` around the one it opens at, :data:`AROUND` on either side where there are
as many, and :data:`BATCH` more at a time as what is in view nears either end of those shown,
which the reader watches. A line above them and one below say how many messages aren't shown.
Past :data:`SHOWN_CARDS`, the cards more than two screens out of view are hidden, and kept for
the messages to come. Each body that arrives is then laid out with the cards shown, not with
every card of the conversation, so opening one costs about the same for each message, however
long it is. ``j`` and ``k`` reach every message: a card is shown for one that has none.

A ``j`` or ``k`` step costs the UI thread little, however long the conversation (#133): the two
cards' marks are drawn again with nothing laid out again, each in the rows its line was laid out
in, so that a line out of view isn't looked for on the screen (:class:`CardLine`, #222); and
the first time the view shows a long conversation it makes as many cards as stepping through
one shows at once, the rest hidden, so that no step makes a card, whose parts would take frames
of their own to lay out.
The folds the user opens in a card stay open while its conversation shows, through the card
being hidden and shown again, or given another message's place: the view keeps them by
message, and forgets those of the messages it no longer shows.

The reader's scroll bar stands for the whole of a conversation longer than :data:`SHOWN_CARDS`
(#134), though few of its messages have cards: a :class:`ConversationBar`, whose thumb's size is
the share of the messages in view, and whose place is where they are among them. Dragged, or
clicked, it takes the view to the messages at that place, their cards shown in one move, and
the cards of the messages still shown kept as they are (:meth:`ThreadView.around`).

A card keeps its body's widgets while the reader opens the conversation's other messages, so
opening one more costs only its own card. The cards are kept from one conversation to the next
too: the next conversation's messages go in them, each body in the widgets of the one before,
as :meth:`MessageBody.show` keeps them, by kind (#315), and the cards over are hidden. Moving
the cursor down the list then makes and drops no widgets but where a body has more runs of
text or folds than its card's last, or fewer: their reference cycles would wait for the garbage
collector, whose pauses fall on the UI thread. The chat view (#22) can show the same
conversation as bubbles, from the same rows and the same bodies.

Every string from mail is drawn through ``one_line()`` or ``safe_text()`` as Rich ``Text``,
never as markup (D20).
"""

from collections.abc import Callable, Sequence
from datetime import tzinfo
from typing import Any, ClassVar, NamedTuple, Self

from rich.console import RenderableType
from rich.style import Style
from rich.text import Text
from textual import events
from textual.containers import Vertical
from textual.css.query import NoMatches
from textual.geometry import Region
from textual.scrollbar import ScrollBar
from textual.widget import AwaitMount, Widget
from textual.widgets import Static

from mail_archive.core.listing import Row
from mail_archive.core.mime import Block
from mail_archive.tui.text import count, full_date, one_line, sender
from mail_archive.tui.theme import STATE_COLORS, UNICODE, Glyphs, color
from mail_archive.tui.widgets.body import MessageBody

#: What a card says below its line until its message is opened.
OPENING = "Opening…"

#: What the line of a card says, at its end, when its message is one of a search's hits: of a
#: search's conversation, the thread view shows every message, and tells the matches apart
#: (#289).
MATCHES = "matches"

#: How many cards the view keeps, shown or hidden, for the conversations that come next: more
#: shown at once have more made, which go once fewer are.
KEPT_CARDS = 100

#: How many messages' cards the view shows at first on either side of the one it opens at, where
#: there are as many (#114); near an end, the other side has the rest of :data:`SHOWN_CARDS`.
AROUND = 10

#: How many more it shows at a time as what is in view nears either end of those shown (#114):
#: few, since the step that shows them pays for each (#133).
BATCH = 5

#: How many cards the view shows before it hides those far out of view (#114): as many as it
#: shows at first, since the more shown, the more each step's layout walks (#133).
SHOWN_CARDS = 2 * AROUND + 1

#: How many of the units Textual's scroll bar renderer counts in make one message, for the
#: conversation's scroll bar (#134): the renderer takes whole numbers, and a thumb's place and
#: size are fractions of a message.
BAR_UNITS = 1000


class CardLine(Static):
    """A card's line: the current mark, its state's glyph, who wrote it, when, and where it is;
    then, below it, the card's note, if it has one, such as that its message is opening.

    The note is drawn in the line's widget rather than in one of its own, so that a card whose
    message has nothing to say carries no widget for it (#164). It takes the theme's muted text
    color from the ``card-line--note`` component class, as a widget of its own would from its
    CSS: found as the line is drawn, so a change of theme recolors it.

    Drawn again with nothing laid out, as a step marks the current card
    (:meth:`MessageCard.mark`), it is repainted in the rows it was last laid out in, which a
    repaint alone leaves as they were; the line has no padding or border, so they are all of
    its content. Textual's own repaint looks for where the widget is on the screen, and finds
    one out of view, as the line of the card a ``k`` step goes to is, only by laying the whole
    screen out again (#222).
    """

    COMPONENT_CLASSES: ClassVar[set[str]] = {"card-line--note"}

    DEFAULT_CSS = """
    CardLine > .card-line--note { color: $text-muted; }
    """

    def __init__(self, line: Text, note: Text | None = None, **options: Any) -> None:
        """Make a card's line.

        Args:
            line: The line.
            note: What to say below it; nothing by default.
            **options: Textual's widget options.
        """
        super().__init__(**options)
        self._line = line
        self._note = note if note is not None else Text()

    def show(self, line: Text, note: Text, *, layout: bool = True) -> None:
        """Draw the line and the note again.

        Args:
            line: The line.
            note: What to say below it; nothing when it is empty.
            layout: Lay the card out again too: False only where the line wraps as it did and
                the note is as it was, as for a mark (#133).
        """
        self._line = line
        self._note = note
        self.refresh(layout=layout)

    def render(self) -> Text:
        """The line, then the note below it, if any, in the muted color beneath its own styles.

        Returns:
            What the widget shows.
        """
        if not self._note.plain:
            return self._line
        text = self._line.copy()
        text.append("\n")
        start = len(text)
        text.append_text(self._note)
        muted = self.get_visual_style("card-line--note").rich_style.color
        text.stylize_before(Style(color=muted), start, len(text))
        return text

    def refresh(
        self,
        *regions: Region,
        repaint: bool = True,
        layout: bool = False,
        recompose: bool = False,
    ) -> Self:
        """Have the line drawn again, as Textual's own refresh does; a repaint alone, in the rows
        it was laid out in last, so that it isn't looked for on the screen.

        Args:
            *regions: The regions of the line to draw again; all of it when none are given.
            repaint: Draw it again.
            layout: Lay it out again too.
            recompose: Make its content again.

        Returns:
            The line.
        """
        if repaint and not (regions or layout or recompose) and self.outer_size:
            regions = (self.outer_size.region,)
        return super().refresh(*regions, repaint=repaint, layout=layout, recompose=recompose)


class MessageCard(Vertical):
    """One message of a conversation: its line, with its note below it, then its body, and its
    links and attachments when it has some.

    The card makes a widget for its links, or for its attachments, only once a message of its
    has some, and keeps it, hidden while its message has none, for the messages to come, as its
    body keeps its widgets (#164): a card whose messages had none carries its line and its body
    alone.

    Attributes:
        row: The message.
        current: Whether the keys act on it.
        filled: Whether its body, or why it couldn't be opened, has arrived.
    """

    DEFAULT_CSS = """
    MessageCard { height: auto; margin-bottom: 1; }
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
        opened: Sequence[bool] = (),
        **options: Any,
    ) -> None:
        """Make a card, its message not yet opened.

        Args:
            row: The message, with the folder it is in (:attr:`Row.place`).
            glyphs: The glyph set.
            tz: The zone dates are shown in; None for the local one.
            current: Whether the keys act on it.
            opened: Whether each of its body's folds is to be open once it is filled, in order,
                as the user left them in a card before (#133); none are by default.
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
        self._opened = tuple(opened)
        self._links = Text()
        self._attachments = Text()
        # The widgets of its links and its attachments, once a message of its has some (#164).
        self._links_list: Static | None = None
        self._attachments_list: Static | None = None

    def compose(self) -> Any:
        """Lay out its line, with its note, and its body; and its links and its attachments,
        if it has some.

        Yields:
            The parts.
        """
        yield CardLine(self._line(), self._note, classes="card-line")
        body = MessageBody(self._blocks, opened=self._opened, classes="card-body")
        body.display = bool(self._blocks)
        yield body
        self._links_list = self._attachments_list = None
        if self._links.plain:
            self._links_list = Static(self._links, classes="card-links")
            yield self._links_list
        if self._attachments.plain:
            self._attachments_list = Static(self._attachments, classes="card-attachments")
            yield self._attachments_list

    def _line(self) -> Text:
        """Its line: the current mark, its state's glyph, who wrote it, when, and where it is;
        then, for a search's hit, that it matches (#289)."""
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
        if row.matches:
            line.append(" · ", style="dim")
            line.append(MATCHES, style="bold")
        return line

    def on_mount(self) -> None:
        """Draw its line again, now that the theme's colors can be read."""
        self._redraw_line()

    def _redraw_line(self, *, layout: bool = True) -> None:
        try:
            self.query_one(CardLine).show(self._line(), self._note, layout=layout)
        except NoMatches:  # Not composed yet: compose draws it.
            pass

    def mark(self, current: bool) -> None:
        """Make the card the current one, or not. Its line is drawn again but not laid out
        again: the mark and the space it replaces are each a cell wide, so the line wraps as
        it did, and the note below it is as it was (#133).

        Args:
            current: Whether the keys act on it.
        """
        if current != self.current:
            self.current = current
            self._redraw_line(layout=False)

    def show_row(self, row: Row, *, current: bool) -> None:
        """Show its message's row again, as read anew, and make the card the current one or
        not: its line is drawn again only if either changes it (#133).

        Args:
            row: The message's row.
            current: Whether the keys act on it.
        """
        changed = row != self.row
        self.row = row
        if changed:
            self.current = current
            self._redraw_line()
        else:
            self.mark(current)

    def redraw(self, glyphs: Glyphs) -> None:
        """Draw the card's line again, with a glyph set and the theme's colors, as after either
        changed.

        Args:
            glyphs: The glyph set.
        """
        self._glyphs = glyphs
        self._redraw_line()

    def reset(self, row: Row, *, current: bool, opened: Sequence[bool] = ()) -> None:
        """Show another message, not yet opened, in the card: its widgets stay, its body's, its
        links' and its attachments' hidden until the message's body comes, which they then
        show.

        Args:
            row: The message, with the folder it is in (:attr:`Row.place`).
            current: Whether the keys act on it.
            opened: Whether each of its body's folds is to be open once it is filled, in order
                (#133); none are by default.
        """
        self.row = row
        self.current = current
        self.filled = False
        self._note = Text(OPENING, style="dim italic")
        self._blocks = ()
        self._opened = tuple(opened)
        self._links = Text()
        self._attachments = Text()
        try:
            body = self.query_one(MessageBody)
        except NoMatches:  # Not composed yet: compose lays out what was given.
            return
        self._redraw_line()
        body.display = False
        for shown in (self._links_list, self._attachments_list):
            if shown is not None:
                shown.update(Text())
                shown.display = False

    def fill(
        self,
        blocks: Sequence[Block],
        *,
        note: Text | None = None,
        links: Text | None = None,
        attachments: Text | None = None,
    ) -> None:
        """Show what opening the message gave: its body, or a note saying why there is none.
        Its folds are closed, but for those it was to open. Its links and its attachments show
        in the card's widgets for them, made now for a card that has yet to show any (#164).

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
            body = self.query_one(MessageBody)
        except NoMatches:  # Not composed yet: compose lays out what was given.
            return
        self._redraw_line()
        body.show(self._blocks, opened=self._opened)
        body.display = bool(self._blocks)
        self._links_list = self._show_list(self._links_list, self._links, "card-links", body)
        self._attachments_list = self._show_list(
            self._attachments_list, self._attachments, "card-attachments"
        )

    def _show_list(
        self, shown: Static | None, text: Text, name: str, after: Widget | None = None
    ) -> Static | None:
        """Show the list of the message's links, or of its attachments: in the card's widget for
        it, hidden while the list is empty; or, for a card that has none, in one made now and
        mounted in its place, when there is something to list (#164).

        Args:
            shown: The card's widget for the list, if it has one.
            text: The list; empty for none.
            name: The widget's class.
            after: The widget to mount a new one after; None for the card's end.

        Returns:
            The card's widget for the list, if it has one now.
        """
        if shown is None:
            if not text.plain:
                return None
            shown = Static(text, classes=name)
            self.mount(shown, after=after)
            return shown
        shown.update(text)
        shown.display = bool(text.plain)
        return shown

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

    @property
    def opened(self) -> tuple[bool, ...]:
        """Whether each of its body's folds is open, in order, once filled: as the user left
        them. Until then, whether each is to be open."""
        if not self.filled:
            return self._opened
        try:
            body = self.query_one(MessageBody)
        except NoMatches:  # Not composed yet: it opens them as it lays them out.
            return self._opened
        return body.opened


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
        self,
        *,
        glyphs: Glyphs = UNICODE,
        tz: tzinfo | None = None,
        changed: Callable[[], object] | None = None,
        **options: Any,
    ) -> None:
        """Make an empty view.

        Args:
            glyphs: The glyph set.
            tz: The zone dates are shown in; None for the local one.
            changed: Called each time the cards shown or the messages change, before they are
                laid out again: as for the reader's scroll bar, which stands for them, to be
                drawn again (#134).
            **options: Textual's widget options.
        """
        super().__init__(**options)
        self.glyphs = glyphs
        self._tz = tz
        self._changed = changed
        self.rows: list[Row] = []
        self.cards: list[MessageCard] = []
        self.first = 0
        self.current = 0
        self._spare: list[MessageCard] = []  # Mounted and hidden, for the messages to come.
        # The folds the user left open in cards since hidden or given another message, by
        # message, while it is among the rows: its card, shown again, opens them (#133).
        self._opened: dict[tuple[int, int], tuple[bool, ...]] = {}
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
        before: :data:`SHOWN_CARDS` of them, :data:`AROUND` on either side of it, and more on
        the other side near either end, as far as there are messages.

        The cards before take the messages in turn, and more are made only for more messages
        than there are cards; those left over are hidden, kept for the messages to come, up to
        :data:`KEPT_CARDS`. A message that was among the rows before has its folds as the user
        left them (#133); the folds of the others are forgotten, so that a conversation shown
        afresh has them all closed.

        Args:
            rows: The messages, in the order they show.
            current: The current one's place among them.
            near: The place of the message to show cards around; None for the current one.

        Returns:
            What to await for the cards made to be mounted; they are, awaited or not.
        """
        self._keep_opened(self.cards)
        self.rows = list(rows)
        keys = {(row.kind, row.id) for row in self.rows}
        self._opened = {key: opened for key, opened in self._opened.items() if key in keys}
        self.current = current
        first = self._first_around(current if near is None else near)
        wanted = self.rows[first : first + SHOWN_CARDS]
        kept = [child for child in self.children if isinstance(child, MessageCard)]
        for place, (card, row) in enumerate(zip(kept, wanted, strict=False), start=first):
            card.reset(row, current=place == current, opened=self._opened_of(row))
            card.display = True
        for card in kept[len(wanted) :]:
            card.display = False
        made = [
            MessageCard(
                row,
                glyphs=self.glyphs,
                tz=self._tz,
                current=place == current,
                opened=self._opened_of(row),
            )
            for place, row in enumerate(wanted[len(kept) :], start=first + len(kept))
        ]
        keep = max(len(wanted), KEPT_CARDS)
        if len(kept) > keep:
            self.remove_children(kept[keep:])
            del kept[keep:]
        # As many cards as stepping through the conversation shows at once, the rest hidden:
        # made now, not in a step, where a new card's parts take frames of their own to lay
        # out (#133).
        pool = min(len(self.rows), SHOWN_CARDS + BATCH + 1)
        spares = [
            MessageCard(self.rows[0], glyphs=self.glyphs, tz=self._tz)
            for _ in range(pool - len(kept) - len(made))
        ]
        for card in spares:
            card.display = False
        self.first = first
        self.cards = [*kept[: len(wanted)], *made]
        self._spare = [*kept[len(wanted) :], *spares]
        self._draw_lines()
        mounted = self.mount_all(made, before=self._below) if made else AwaitMount(self, [])
        if spares:  # After the cards shown, and not awaited with them.
            self.mount_all(spares, before=self._below)
        return mounted

    def around(self, place: int) -> None:
        """Show the cards around a message, as many as :meth:`show` shows at first, as a move
        of the reader's scroll bar does (#134). Where they share messages with the cards shown,
        the cards of those stay as they are, and only those at either end are hidden or shown,
        none opened yet, so that only theirs are filled and laid out again; else they take the
        place of them all, as :meth:`show` puts them.

        Args:
            place: The message's place among the rows.
        """
        first = self._first_around(place)
        end = min(len(self.rows), first + SHOWN_CARDS)
        shown_end = self.first + len(self.cards)
        if not (self.cards and first < shown_end and self.first < end):
            self.show(self.rows, self.current, near=place)
            return
        self.drop(max(0, first - self.first), max(0, shown_end - end))
        self.extend(max(0, self.first - first), max(0, end - self.first - len(self.cards)))

    def _first_around(self, place: int) -> int:
        """The place of the first message to show a card for, to show :data:`SHOWN_CARDS`
        around one: :data:`AROUND` on either side where there are as many, and more on the
        other side near either end, so that a step from near an end, as from the newest, reuses
        cards rather than shows more (#133)."""
        return max(0, min(place - AROUND, len(self.rows) - SHOWN_CARDS))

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
        come, and the folds left open in them for their own messages' (#133); one card stays
        shown at least.

        Args:
            before: How many of the first.
            after: How many of the last.
        """
        before = max(0, min(before, len(self.cards) - 1))
        after = max(0, min(after, len(self.cards) - 1 - before))
        kept = self.cards[before : len(self.cards) - after]
        gone = [*self.cards[:before], *self.cards[len(self.cards) - after :]]
        self._keep_opened(gone)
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
        """A card for a message, shown, its folds to open as the user left them: one kept
        hidden, given the message, or a new one, which :meth:`_put` mounts."""
        row = self.rows[place]
        current = place == self.current
        opened = self._opened_of(row)
        if self._spare:
            card = self._spare.pop()
            card.reset(row, current=current, opened=opened)
            card.display = True
            return card
        return MessageCard(row, glyphs=self.glyphs, tz=self._tz, current=current, opened=opened)

    def _keep_opened(self, cards: Sequence[MessageCard]) -> None:
        """Remember the folds the user left open in cards about to be hidden or given another
        message, by message, so that its card, shown again, opens them (#133)."""
        for card in cards:
            key = (card.row.kind, card.row.id)
            opened = card.opened
            if any(opened):
                self._opened[key] = opened
            else:
                self._opened.pop(key, None)

    def _opened_of(self, row: Row) -> tuple[bool, ...]:
        """Whether each of a message's folds is to open, as the user left them (#133)."""
        return self._opened.get((row.kind, row.id), ())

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
        """Say how many messages there are above the cards shown and below them, if any, as
        each change of the cards shown or of the messages does; and say they changed."""
        above = self.first
        below = len(self.rows) - self.first - len(self.cards)
        self._above.update(Text(f"{count(above, 'more message')} above", style="dim italic"))
        self._above.display = above > 0
        self._below.update(Text(f"{count(below, 'more message')} below", style="dim italic"))
        self._below.display = below > 0
        if self._changed is not None:
            self._changed()

    def update(self, rows: Sequence[Row], current: int) -> None:
        """Show the same messages' rows again, as with other states, in their cards: only the
        lines they change are drawn again (#133).

        Args:
            rows: The messages, in the order they show, as many as before.
            current: The current one's place among them.
        """
        self.rows = list(rows)
        self.current = current
        for place, card in enumerate(self.cards, start=self.first):
            card.show_row(self.rows[place], current=place == current)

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

    @property
    def lead(self) -> int:
        """How many rows the line above the cards takes, with the space below it, as it is to be
        laid out (#134): none while every message above has a card."""
        if not self.first:
            return 0
        return (self._above.virtual_region.height or 1) + self._above.styles.margin.bottom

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

    def make_current(self, place: int) -> None:
        """Make a message current, as :meth:`step` does, but show no card for it: its card, if
        shown, is marked, and the card current until then unmarked, each line drawn again with
        nothing laid out (#133, #222); a message with no card shown has it marked once
        :meth:`show`, :meth:`around` or :meth:`extend` shows it, as each marks the current
        message's card. ``Home`` and ``End`` in the reader make the first message current or the
        last this way, and their move shows its card (#281).

        Args:
            place: The message's place among the rows; nothing changes for a place that has
                no message.
        """
        if not 0 <= place < len(self.rows):
            return
        old = self.current_card
        self.current = place
        card = self.current_card
        if old is not None and old is not card:
            old.mark(False)
        if card is not None:
            card.mark(True)


class Span(NamedTuple):
    """Where the view is among a long conversation's messages, as its scroll bar shows it
    (#134).

    Attributes:
        start: Where the messages in view start: the place of the message whose card is at the
            top of the view, and how far into its card the view's top is, as a fraction.
        size: How many messages are in view, in the same fractions.
        total: How many messages the conversation holds.
    """

    start: float
    size: float
    total: int

    @property
    def place(self) -> float:
        """Where the thumb is along the bar: 0 at its top, for the first message, to 1 at its
        bottom, for the last."""
        room = self.total - self.size
        return min(1.0, max(0.0, self.start / room)) if room > 0 else 0.0


class ConversationBar(ScrollBar):
    """The reader's vertical scroll bar: for a conversation longer than :data:`SHOWN_CARDS`, it
    stands for all of its messages, though only those near what is in view have cards (#134).

    Its thumb's size is the share of the messages in view, and its place is where they are
    among them, as the pane measures them in the cards in view (a :class:`Span`) each time the
    bar is drawn. Dragging the thumb, or clicking the bar, tells the pane where along the bar to
    take the view: the thumb follows the mouse, and a click puts the thumb's middle where the bar
    was clicked. While the pane has no span, as for one message, the bar is Textual's own.

    Attributes:
        drawn: The span the bar was last drawn for; None while it is Textual's own.
    """

    def __init__(
        self,
        span: Callable[[], Span | None],
        go_to: Callable[[float], None],
        *,
        thickness: int = 1,
    ) -> None:
        """Make the bar.

        Args:
            span: Where the view is among the conversation's messages, as the frame being drawn
                lays them out; None while the bar is to be Textual's own.
            go_to: Take the view to a place along the bar, from 0 at its top to 1 at its bottom.
            thickness: How wide it is, in cells.
        """
        super().__init__(vertical=True, name="vertical", thickness=thickness)
        self._span = span
        self._go_to = go_to
        self.drawn: Span | None = None  # The span the bar was last drawn for.
        # Where a drag of the thumb began: the mouse's row on the screen, the thumb's place along
        # the bar, and how many rows it travels; None while the bar is Textual's own.
        self._grab: tuple[float, float, float] | None = None
        self._moved = False  # Whether the drag has left the row it began on.
        self._pressed = 0  # The row of the bar the mouse was last pressed on.

    def _render_bar(self, scrollbar_style: Style) -> RenderableType:
        """Draw the thumb for the pane's span, or as Textual does while there is none."""
        span = self.drawn = self._span()
        if span is None:
            return super()._render_bar(scrollbar_style)
        virtual = round(span.total * BAR_UNITS)
        window = min(virtual - 1, max(1, round(span.size * BAR_UNITS)))
        return self.renderer(
            virtual_size=virtual,
            window_size=window,
            position=min(span.start * BAR_UNITS, virtual - window),
            thickness=self.thickness,
            vertical=True,
            style=scrollbar_style,
        )

    def _room(self, span: Span) -> float:
        """How many rows the thumb travels along the bar: the bar's, less the thumb's own, at
        least one row, as Textual's renderer draws it."""
        height = self.size.height
        return height - max(1.0, span.size / span.total * height)

    def _on_mouse_down(self, event: events.MouseDown) -> None:
        """Note the row the bar is pressed on, for a click there to take the view to."""
        self._pressed = event.y

    def _on_mouse_capture(self, event: events.MouseCapture) -> None:
        """Note where a drag of the thumb begins; Textual's handler, next, grabs the thumb."""
        span = self.drawn
        self._moved = False
        if span is None:
            self._grab = None
        else:
            self._grab = (event.mouse_position.y, span.place, self._room(span))

    def _on_mouse_release(self, event: events.MouseRelease) -> None:
        """Forget the drag; Textual's handler, next, lets go of the thumb."""
        self._grab = None

    def _on_mouse_move(self, event: events.MouseMove) -> None:
        """Take the view to where the thumb is dragged: as far along the bar as the mouse has
        moved since the drag began, and to an end of the conversation once the mouse reaches
        that end of the bar from another row, since a thumb's top can be a fraction of a row
        from the cell the mouse grabbed it by; a drag that has yet to leave that end's row keeps
        its place. While the bar is Textual's own, Textual's handler, next, scrolls as for any
        scroll bar."""
        if not self.grabbed or self._grab is None or self.drawn is None:
            return
        began, place, room = self._grab
        y = event.pointer_screen_y
        self._moved = self._moved or int(y) != int(began)
        if y < self.region.y + 1 and (y < began or self._moved):
            self._go_to(0.0)
        elif y >= self.region.bottom - 1 and (y > began or self._moved):
            self._go_to(1.0)
        elif room > 0:
            self._go_to(place + (y - began) / room)
        event.prevent_default()
        event.stop()

    def action_scroll_up(self) -> None:
        """Take the view to where the bar was clicked, above the thumb; while the bar is
        Textual's own, up a page, as Textual's does."""
        if not self._click():
            super().action_scroll_up()

    def action_scroll_down(self) -> None:
        """Take the view to where the bar was clicked, below the thumb; while the bar is
        Textual's own, down a page, as Textual's does."""
        if not self._click():
            super().action_scroll_down()

    def _click(self) -> bool:
        """Take the view to where the bar was clicked, the thumb's middle there, unless the bar
        is Textual's own or the thumb is held.

        Returns:
            Whether it went.
        """
        span = self.drawn
        if span is None or self.grabbed:
            return False
        room = self._room(span)
        thumb = self.size.height - room
        self._go_to((self._pressed + 0.5 - thumb / 2) / room if room > 0 else 0.0)
        return True
