"""The reader pane: the chosen message's state banner, headers, body, links and attachments
(docs/PLAN.md §6.1).

**What it shows.** At once, the row's banner and headers. Then, once the app has opened the
message (:mod:`mail_archive.core.opening`, on a thread worker), its headers as the message
gives them, its body with quotes and signature folded
(:class:`~mail_archive.tui.widgets.body.MessageBody`), its numbered links and its
attachments; or why it can't be opened, such as that it isn't available offline. One that its
account's refused login kept from opening (#125) says so until a login of the account works:
the reader then forgets it, and the app opens it again (#155). So does one that its account's
password kept from opening, as it couldn't be had (#236), until a login of the account works,
or ``ctrl+r``'s sync ends, unless the last read of the password failed (#266). The banner says
where the message lives, in D10's words, with a hint of what can be done, such as ``e archive``
while it is server only (#29's action, by its key in effect), and where the copy shown came
from: the vault, the On Demand cache, or the server.

**Keys** are scoped to this pane (D11): ``Enter`` and ``space`` open or close every fold. From
here or from the list, ``1``-``9`` open a link, ``L`` lists them all, ``o`` saves an attachment
and ``V`` shows the source. A link opens only once its full target has been shown and
confirmed (:mod:`~mail_archive.tui.screens.links`); an attachment is written only where the
user confirms, and never over a file (:mod:`~mail_archive.tui.screens.attachments`).

**Conversations (#10).** A conversation's row shows the thread view
(:mod:`~mail_archive.tui.widgets.thread`) in place of one message: every message of it, as the
list's row counts them, oldest first or newest first as the config says (``thread_order``),
each filled in as the app opens it. The message the row stands for is current at first, and
the reader scrolls to it: of a search's row, which stands for its hits alone, its newest hit,
and each card of a hit says it matches (#289). ``j`` and ``k`` here make the next or the one
before current, ``Home`` and ``End`` the first or the last (#281), and the banner, the keys for
links, attachments and the source, and ``Enter`` and ``space``, which open or close its folds,
all act on it. Whatever opens or closes, or arrives, the text in view stays where it is
(:meth:`ReaderPane.keep_place`). A long conversation has cards only for the messages near what
is in view, and more are shown as the view nears either end of them (#114).
A ``j`` or ``k`` step shows and hides the cards that scrolling to its message would, and
scrolls there, in the frame that draws the step, so that it lays the cards out once at most
(#133); a ``k`` step finds the card above the current one, out of view, from the card below
it, and a ``j`` step the card below a current one taller than the view from the card above it,
rather than have Textual lay the whole screen out to find it (#222, #287). The pane's scroll bar
stands for all of a long conversation's messages
(:class:`~mail_archive.tui.widgets.thread.ConversationBar`): dragging its thumb, or clicking
it, takes the view to the messages at that place in one move (#134), and ``Home`` and ``End``
take it to the first message and the last in one move too (#222). A step or a move that
changes the cards shown also scrolls at once to where its card will be, and a scroll that
shows or hides cards above what is in view, to where that text will be, so that the frame that
lays them out shows them about in place. While the conversation shows, the reader keeps the read
of a message under way (:class:`Reading`): an opening that something cuts short, as a read of
the conversation again does, leaves it for the next opening to take (#270).

Every string from mail is drawn through ``one_line()`` or ``safe_text()`` as Rich ``Text``,
never as markup (D20).
"""

from bisect import bisect_right
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import tzinfo
from functools import partial
from pathlib import Path
from typing import Any

from rich.style import Style
from rich.text import Text
from textual.actions import SkipAction
from textual.containers import VerticalScroll
from textual.geometry import Size
from textual.scrollbar import ScrollBar
from textual.widget import Widget
from textual.widgets import Static
from textual.worker import Worker

from mail_archive.core.listing import Details, Row
from mail_archive.core.mime import Attachment, Headers, Link, Part, Rendered, link_target
from mail_archive.core.opening import Opened, Origin, Where
from mail_archive.core.state import Place
from mail_archive.tui.keys import KeyTable, display
from mail_archive.tui.screens.attachments import (
    SaveAttachment,
    downloads,
    shown_path,
    suggestions,
)
from mail_archive.tui.screens.attachments import describe as describe_attachment
from mail_archive.tui.screens.links import ConfirmLink, LinkList, open_in_browser
from mail_archive.tui.screens.links import describe as describe_link
from mail_archive.tui.screens.source import SourceScreen, source_lines
from mail_archive.tui.text import NO_SENDER, banner, count, full_date, mailbox, one_line, subject
from mail_archive.tui.theme import STATE_COLORS, UNICODE, Glyphs, color
from mail_archive.tui.widgets.body import MessageBody
from mail_archive.tui.widgets.thread import (
    BAR_UNITS,
    BATCH,
    SHOWN_CARDS,
    ConversationBar,
    MessageCard,
    Span,
    ThreadView,
)

#: Where the copy shown came from, for the banner.
ORIGINS = {
    Origin.VAULT: "opened from your vault",
    Origin.CACHE: "opened from this computer's cache",
    Origin.SERVER: "fetched from the server",
}

#: How many refreshes the reader waits at most for a widget it keeps in view to be laid out.
PLACE_TRIES = 10

#: The hints each place's banner gives, as an action's name and what it does: shown while the
#: key table has keys for the action, as archiving (#29) has, and archive & delete (#15) will.
HINTS: dict[Place, tuple[tuple[str, str], ...]] = {
    Place.SERVER_ONLY: (("archive", "archive"), ("archive_and_delete", "archive & delete")),
    Place.IN_VAULT: (),
    Place.ONLY_COPY: (),
}


@dataclass(frozen=True, slots=True)
class Loaded:
    """A message opened and read.

    Attributes:
        opened: Its bytes, and where they came from.
        rendered: What the reader shows of it.
    """

    opened: Opened
    rendered: Rendered


@dataclass(frozen=True, slots=True)
class Problem:
    """Why a message couldn't be opened.

    Attributes:
        message: Why, in a few words. It can quote a server: untrusted text (D20).
        offline: Whether that is because the server can't be reached, for mail that isn't in
            the vault.
        refused: The account whose server refused its login, now or before, so that nothing
            fetched the message (#125): once a login of it works, the reader opens the message
            again (#155). None for any other reason.
        no_password: The account whose password couldn't be had, as when the keychain has none
            for it, or its ``password_cmd`` failed, so that nothing logged in for the message
            (#236): once a login of it works, or ``ctrl+r``'s sync ends, the reader opens the
            message again, unless the last read of the password failed (#266). None for any
            other reason. Not compared: it says what ends the problem, not what the reader says
            of it, so a ``Problem`` of the same words equals it.
    """

    message: str
    offline: bool = False
    refused: str | None = None
    no_password: str | None = field(default=None, compare=False)


@dataclass(frozen=True, slots=True)
class Reading:
    """One of a conversation's messages being read for the thread view, on a thread worker.

    An opening of the conversation that something cuts short, as a read of the conversation
    again does, leaves the read under way, and the next opening takes what it gives rather than
    read the message again, so that it is fetched and opened once (#270).

    Attributes:
        worker: The thread worker that reads it: its result is what opening it gave, or None
            when it was skipped, as the reader left the conversation first.
        where: Where it is read from, which the opening that takes it indexes it by.
        news: How many times news had come for its account as the read began (#266).
    """

    worker: Worker[Loaded | Problem | None]
    where: Where
    news: int


@dataclass(frozen=True, slots=True)
class Measured:
    """How the thread view's cards were laid out, to scroll to where one is to be before they
    are laid out again (#134).

    Attributes:
        top: Where the thread view's own content starts in the pane's content.
        rows: How many rows each card took, the space below it counted, by its message's kind
            and id.
        average: How many rows a card took on average.
    """

    top: int
    rows: dict[tuple[int, int], int]
    average: float


class ReaderPane(VerticalScroll):
    """The chosen message.

    Attributes:
        keys: The keys in effect, for the hints.
        row: The message shown, or the conversation's row; or None.
        loaded: The message, once opened; None until then, or when it couldn't be. For a
            conversation, the current message's.
        problem: Why it couldn't be opened, if it couldn't.
        newest_first: Whether a conversation's messages run newest first.
        members: For a conversation, its messages, in the order they show; else empty.
        current: For a conversation, the message the keys act on, once its messages are read.
    """

    DEFAULT_CSS = """
    ReaderPane { padding: 0 1; }
    ReaderPane > #reader-banner { margin-bottom: 1; }
    ReaderPane > #reader-headers { margin-bottom: 1; }
    ReaderPane > #reader-note { color: $text-muted; }
    ReaderPane > #reader-body { height: auto; }
    ReaderPane > #reader-links { margin-bottom: 1; }
    """

    #: What the pane says while no message is chosen.
    EMPTY = "Select an email to read."

    def __init__(
        self,
        *,
        keys: KeyTable | None = None,
        tz: tzinfo | None = None,
        glyphs: Glyphs = UNICODE,
        newest_first: bool = False,
        **options: Any,
    ) -> None:
        """Make an empty pane.

        Args:
            keys: The keys in effect; the defaults when None.
            tz: The zone dates are shown in; None for the local one.
            glyphs: The glyph set.
            newest_first: Show a conversation's messages newest first.
            **options: Textual's widget options.
        """
        super().__init__(**options)
        self.keys = keys if keys is not None else KeyTable.from_config({})
        self._tz = tz
        self.glyphs = glyphs
        self.newest_first = newest_first
        self.row: Row | None = None
        self.loaded: Loaded | None = None
        self.problem: Problem | None = None
        self.members: list[Row] = []
        self.current: Row | None = None
        self._opened: dict[tuple[int, int], Loaded | Problem] = {}
        self._reading: dict[tuple[int, int], Reading] = {}  # Reads under way (#270).
        self._anchor: tuple[Widget, int] | None = None  # What keep_place() holds in view.
        self._held: tuple[Widget, int] | None = None  # The card scrolled to, till scrolled away.
        self._placing = False
        self._scrolling = False
        self._covering = False  # Whether _cover() is to run after the next refresh.
        self._showing = False  # Whether show_thread() is laying out cards and their place.
        self._going = False  # Whether _go() is to run after the next refresh (#134).
        self._target: float | None = None  # Where along the scroll bar _go() takes the view.
        self._thread_view: ThreadView | None = None
        self._details: Details | None = None
        self._folder: str | None = None

    def compose(self) -> Any:
        """Lay out the banner, the headers, a note, the body, the links and the attachments,
        and the thread view, hidden until a conversation shows.

        Yields:
            The parts.
        """
        yield Static(Text(self.EMPTY, style="dim"), id="reader-banner")
        yield Static(Text(), id="reader-headers")
        yield Static(Text(), id="reader-note")
        body = MessageBody((), id="reader-body")
        body.display = False
        yield body
        yield Static(Text(), id="reader-links")
        yield Static(Text(), id="reader-attachments")
        thread = ThreadView(
            glyphs=self.glyphs, tz=self._tz, changed=self._redraw_bar, id="reader-thread"
        )
        thread.display = False
        self._thread_view = thread
        yield thread

    # --- What it shows ----------------------------------------------------------------------

    def show(self, row: Row | None, details: Details | None, folder: str | None = None) -> None:
        """Show a message's banner and headers, or nothing; another message's body goes.

        Args:
            row: The message's row in the list.
            details: Its headers from the cache, once read.
            folder: Where it is, such as ``INBOX · Personal``, already safe to draw.
        """
        new = row is not self.row
        self.row = row
        self._details = details
        self._folder = folder
        if new:
            self._leave_conversation()
            self.loaded = None
            self.problem = None
            self._draw_body()
        if row is None:
            self.border_title = None
            self.query_one("#reader-banner", Static).update(Text(self.EMPTY, style="dim"))
            self.query_one("#reader-headers", Static).update(Text())
            self._note(Text())
            return
        self._draw_banner()
        self._draw_headers()
        if new:
            self.scroll_home(animate=False)

    def redraw(self) -> None:
        """Draw the banner again, where the pane is scrolled to, as after the theme or the glyph
        set changed, and the thread view's cards' lines (#10): they are the parts drawn with
        their colors and glyphs, which the rest of the pane takes from its styles."""
        self._draw_banner()
        self.query_one("#reader-thread", ThreadView).redraw(self.glyphs)

    def opening(self, row: Row, *, fetching: bool) -> None:
        """Say that the message is being opened, or fetched from the server.

        Args:
            row: The message.
            fetching: Whether it has to come from the server, or the cache.
        """
        if row is self.row and self.loaded is None and self.problem is None:
            words = "Fetching from the server…" if fetching else "Opening…"
            self._note(Text(words, style="dim italic"))

    def show_body(self, row: Row, result: Loaded | Problem | None) -> None:
        """Show what opening a message gave: its body, links and attachments, or why not.

        Args:
            row: The message.
            result: What opening it gave; None when it was skipped.
        """
        if row is not self.row or result is None:
            return
        if isinstance(result, Problem):
            self.loaded, self.problem = None, result
        else:
            self.loaded, self.problem = result, None
        self._draw_banner()
        self._draw_headers()
        self._draw_body()

    def forget_problems(self, account: str, *, refused: bool, no_password: bool) -> bool:
        """Forget what the reader shows as kept from opening by an account's login, so that the
        app can open it again: as refused, once a login has ended the refusal (#155); or as the
        account's password couldn't be had, once it can be (#266). The message shown, or each
        of a conversation's messages so kept, whose cards say they are opening again. What
        opened, or failed another way, stays.

        Args:
            account: The account id.
            refused: Forget what a refusal of the account's login kept from opening.
            no_password: Forget what the account's password, which couldn't be had, kept.

        Returns:
            Whether it showed anything so kept for the account.
        """

        def kept(result: Loaded | Problem | None) -> bool:
            return isinstance(result, Problem) and (
                (refused and result.refused == account)
                or (no_password and result.no_password == account)
            )

        if not self.in_conversation:
            if not kept(self.problem):
                return False
            self.problem = None
            self._draw_body()
            return True
        forgotten = {key for key, result in self._opened.items() if kept(result)}
        if not forgotten:
            return False
        for key in forgotten:
            del self._opened[key]
        view = self.query_one("#reader-thread", ThreadView)
        cards = [card for card in view.cards if (card.row.kind, card.row.id) in forgotten]
        if cards:
            self.keep_place(partial(_unfill, cards))
        self._current_opened()
        return True

    # --- A conversation (#10) -----------------------------------------------------------------

    @property
    def in_conversation(self) -> bool:
        """Whether the thread view shows, for a conversation's row."""
        return self.row is not None and self.row.messages > 1

    def show_conversation(
        self, row: Row, folder: str | None = None, *, again: bool = False
    ) -> None:
        """Show a conversation's row while its messages are read: its banner, its subject and
        how many messages it holds. The same conversation read again, as after a refresh, keeps
        the messages opened already, and its current message; but one whose row stands for
        other hits, as another search's, or for every message rather than a search's hits,
        opens afresh at the message its row stands for (#289), unless it is the same list's
        row read again, as a search's once a reply has come in (#404).

        Args:
            row: The conversation's row in the list.
            folder: Where the row is, such as ``INBOX · Personal``, already safe to draw.
            again: Whether it is the row the list showed last, read again: then the same
                conversation keeps its current message whatever hits the row stands for now.
        """
        same = (
            self.in_conversation
            and self.row is not None
            and self.row.thread == row.thread
            and (again or self.row.hits == row.hits)
        )
        self.row = row
        self._details = None
        self._folder = folder
        if not same:
            self._leave_conversation()
            self.loaded = None
            self.problem = None
            self.scroll_home(animate=False, immediate=True)
        for each in ("#reader-body", "#reader-links", "#reader-attachments"):
            self.query_one(each).display = False
        self._note(Text())
        self.query_one("#reader-thread", ThreadView).display = True
        self._draw_banner()
        self._draw_headers()

    async def show_thread(self, row: Row, members: Sequence[Row]) -> None:
        """Lay out a conversation's messages, once read, each filled in as it is opened: those
        opened already at once. The message the row stands for is current, its newest hit for a
        search's row; else the newest, of a search's conversation the newest that matches, so
        that it opens at a match (#289). The view scrolls to it once the cards are laid out:
        those around it (#114).

        The same conversation shown again, as after a refresh, keeps its current message and
        its place in view: with the same messages, their cards stay and only their lines change,
        as when their states do; else the card in view is found again among the new ones, with
        the cards around it. Of the messages still in it, it keeps what opening them gave, and
        the reads of them under way (#270).

        Whichever it is, the cards are put in their place even when the wait for them to mount
        is cut short, as a read of the mail that supersedes this one cuts it short: the show
        that keeps the place would otherwise keep the wrong one for good (#165).

        Args:
            row: The conversation's row.
            members: Its messages, oldest first, as
                :func:`~mail_archive.core.listing.conversation_rows` reads them.
        """
        if row is not self.row:
            return
        shown = list(reversed(members)) if self.newest_first else list(members)
        keys = [(each.kind, each.id) for each in shown]
        own = (row.kind, row.id)
        place = keys.index(own) if own in keys else _newest(shown, newest_first=self.newest_first)
        before = self.current
        if before is not None and (before.kind, before.id) in keys:
            place = keys.index((before.kind, before.id))
        self.members = shown
        self.current = shown[place] if shown else None
        known = set(keys)
        self._opened = {key: result for key, result in self._opened.items() if key in known}
        self._reading = {key: each for key, each in self._reading.items() if key in known}
        view = self.query_one("#reader-thread", ThreadView)
        if before is not None and [(each.kind, each.id) for each in view.rows] == keys:
            view.update(shown, place)
            self._current_opened()
            self._draw_banner()
            self._draw_headers()
            return
        kept = self._card_in_view() if before is not None else None
        held = self._held is not None
        found = kept is not None and kept[0] in keys and not (before is None or held)

        def place_cards() -> None:
            """Hold the current card at the top of the view, or put back the card that was in
            view, once the cards are laid out."""
            card = view.current_card
            if before is None or held:
                if card is not None:
                    self._scroll_to_card(card)
            elif found and kept is not None:
                again = view.cards[keys.index(kept[0]) - view.first]
                self._anchor = (again, kept[1])
                self._place_later()

        # Till the view is scrolled to its place, what is in view isn't where the cards are.
        self._showing = True
        mounted = None
        try:
            mounted = view.show(shown, place, near=keys.index(kept[0]) if found else None)
            self._fill_shown()
            self._current_opened()
            self._draw_banner()
            self._draw_headers()
            await mounted
        finally:
            self._showing = False
            # Even when the wait for the cards was cut short, as a read of the mail that
            # supersedes this one cuts it short (#165): they are laid out and nothing holds
            # them, and the next show of the same messages takes the path above, which keeps
            # the place it finds, so the view would keep the wrong end for good.
            if mounted is not None and row is self.row:
                place_cards()
            self._cover_later()

    def _card_in_view(self) -> tuple[tuple[int, int], int] | None:
        """The card held in view, else the card of the text still to be put back in view, else
        the first card in view: its message, and how far its top is below the view's.

        Text still to be put back (:meth:`keep_place`, :meth:`_go`) says where it is to be, not
        where the view is: the view can have jumped ahead to about there before the cards are
        laid out again (#134), so that their layout doesn't yet say what is in view. Text that
        isn't laid out says nothing of where its card is, as a widget its card has just hidden,
        such as its links' as it is given another message (#315), which stays to be put back
        for a few refreshes: then the first card in view stands for it (#222). A card's note is
        drawn in its line (#164), which stays laid out as the message's body arrives and the
        note goes, so the line stands for the note's text.
        """
        pending = self._anchor if self._held is None else None
        if pending is not None and pending[0].is_attached:
            widget, offset = pending
            card = _card_of(widget)
            if card is None:
                return None
            if widget is card:
                return (card.row.kind, card.row.id), offset
            y, within = self._content_y(card), self._content_y(widget)
            if y is not None and within is not None:  # Where it is in its card, as it was.
                return (card.row.kind, card.row.id), offset - (within - y)
        found = self._held or self._in_view()
        card = _card_of(found[0]) if found is not None else None
        y = self._content_y(card) if card is not None else None
        if card is None or y is None:
            return None
        return (card.row.kind, card.row.id), y - round(self.scroll_y)

    def _scroll_to_card(self, card: MessageCard, *, at: int | None = None) -> None:
        """Scroll so that a card's top is at the top of the view, as far as the view scrolls,
        once it is laid out; and hold it where that leaves it while other cards' bodies
        arrive and folds open, until the view is scrolled otherwise.

        Args:
            card: The card.
            at: Where the card's top is in the pane's content, for a card laid out where it
                stays: the view scrolls there now too, so that the same frame draws the scroll
                (#133); it is put in place again once laid out all the same.
        """
        self._held = self._anchor = (card, 0)
        if at is not None and not self._placing:
            self._place(PLACE_TRIES, None, at)
        else:
            self._place_later()

    def wants(self, row: Row, member: Row) -> bool:
        """Say whether a conversation's message is still to be opened for the thread view.

        Args:
            row: The conversation's row.
            member: The message.

        Returns:
            True while the row shows and the message has no body yet.
        """
        return row is self.row and (member.kind, member.id) not in self._opened

    def holds(self, member: Row) -> bool:
        """Say whether the thread view still holds a message, as one of the conversation it
        shows, whichever of the conversation's rows the list announced last: what a read of the
        message under way asks, on its thread worker, once its account's turn at the server
        comes (#270). Once the reader has left the conversation, as for another row, it holds
        none of its messages, so nothing is fetched for them.

        Args:
            member: The message.

        Returns:
            True while its conversation shows.
        """
        key = (member.kind, member.id)
        return any((each.kind, each.id) == key for each in self.members)

    def under_way(self, row: Row, member: Row) -> Reading | None:
        """Give the read under way of a conversation's message: one that an opening of the
        conversation began and something cut short, as a read of the conversation again does,
        for the opening that follows to take (#270).

        Args:
            row: The conversation's row.
            member: The message.

        Returns:
            The read, while the row shows and the message is being read; else None.
        """
        return self._reading.get((member.kind, member.id)) if row is self.row else None

    def keep_under_way(self, row: Row, member: Row, reading: Reading) -> None:
        """Keep a read of a conversation's message as under way, until what it gave is shown,
        the message leaves the conversation, or the reader leaves the conversation (#270).

        Args:
            row: The conversation's row.
            member: The message.
            reading: The read.
        """
        if row is self.row:
            self._reading[member.kind, member.id] = reading

    def show_message(self, row: Row, member: Row, result: Loaded | Problem | None) -> None:
        """Show what opening one of a conversation's messages gave, keeping the text in view
        where it is. Its read is no longer under way.

        Args:
            row: The conversation's row.
            member: The message.
            result: What opening it gave; None when it was skipped.
        """
        if row is not self.row or result is None:
            return
        self._opened[member.kind, member.id] = result
        self._reading.pop((member.kind, member.id), None)
        view = self.query_one("#reader-thread", ThreadView)
        card = view.card(member)
        if card is not None:
            self.keep_place(partial(self._fill, card, result))
        current = self.current
        if current is not None and (current.kind, current.id) == (member.kind, member.id):
            self._current_opened()
            self._draw_banner()

    def step(self, delta: int) -> bool:
        """Make the conversation's next message current, or the one before for a negative
        number, and scroll to it.

        Args:
            delta: How many messages on.

        Returns:
            Whether there was one that far.
        """
        if not self.in_conversation:
            return False
        view = self.query_one("#reader-thread", ThreadView)
        shown = (view.first, len(view.cards))
        # The cards are measured, as laid out, only for a step that shows or hides some
        # (#134): most don't, and finding cards out of view lays the screen out again.
        place = view.current + delta
        unshown = not view.first <= place < view.first + len(view.cards)
        many = len(view.cards) > SHOWN_CARDS + BATCH  # Past which the step hides some.
        changing = 0 <= place < len(view.rows) and (unshown or many)
        measured = self._measure(view) if changing else None
        card = view.step(delta)
        if card is None:
            return False
        # A move of the view still to be made, as Home's or a drag's, would take the view from
        # the card the step holds: the step came after it, so it goes in the move's place (#281).
        self._target = None
        moved = (view.first, len(view.cards)) != shown
        y = None if moved else self._card_top(view, card)
        if y is not None:
            # The cards that scrolling to it would show and hide, shown and hidden now, so
            # that they are laid out in the frame that draws the step, not in frames of their
            # own after it (#133).
            changes = self._changes_at(view, min(y, round(self.max_scroll_y)))
            if changes is not None and any(changes):
                measured = self._measure(view)  # Still as laid out: none has changed.
                self._change_cards(*changes)
                moved = True
        self._fill_shown()
        self.current = card.row
        self._current_opened()
        self._draw_banner()
        if moved:  # So that the frame that lays the cards out shows the card about in place.
            self._scroll_ahead(measured, view, view.current)
        # With the same cards shown, nothing has moved: the card is where it was laid out.
        self._scroll_to_card(card, at=None if moved else y)
        return True

    @property
    def opening_order(self) -> list[Row]:
        """A conversation's messages in the order to open them: the current one, then the
        others, the nearest to it first, those after it before those before it at the same
        distance, so that the cards around it are filled first (#114)."""
        place = self.query_one("#reader-thread", ThreadView).current
        rows = self.members
        order = sorted(range(len(rows)), key=lambda each: (abs(each - place), each < place))
        return [rows[each] for each in order]

    def _fill_shown(self) -> None:
        """Fill the thread view's cards whose messages were opened before they were shown."""
        for card in self.query_one("#reader-thread", ThreadView).cards:
            if not card.filled:
                result = self._opened.get((card.row.kind, card.row.id))
                if result is not None:
                    self._fill(card, result)

    def _current_opened(self) -> None:
        """Take the current message's body as the one the keys act on."""
        current = self.current
        result = self._opened.get((current.kind, current.id)) if current is not None else None
        self.loaded = result if isinstance(result, Loaded) else None
        self.problem = result if isinstance(result, Problem) else None

    def _fill(self, card: MessageCard, result: Loaded | Problem) -> None:
        """Fill a card with what opening its message gave."""
        if isinstance(result, Problem):
            card.fill((), note=_problem_text(result))
            return
        rendered = result.rendered
        notes = self._notes(rendered)
        card.fill(
            rendered.blocks,
            note=notes if notes.plain.strip() else None,
            links=self._links_text(rendered.links),
            attachments=self._attachments_text(rendered.attachments),
        )

    def _leave_conversation(self) -> None:
        """Hide the thread view, and forget its conversation: what its messages opened to, and
        the reads of them under way, which then skip their fetch if it hasn't begun (#270)."""
        view = self.query_one("#reader-thread", ThreadView)
        if view.display or self.members:
            view.display = False
            view.show([], 0)
        self.members = []
        self.current = None
        self._opened = {}
        self._reading = {}
        self._held = self._anchor = None
        self._target = None  # Where the bar was dragged, in that conversation (#134).
        for each in ("#reader-links", "#reader-attachments"):
            self.query_one(each).display = True

    def keep_place(self, change: Callable[[], object]) -> None:
        """Make a change that can grow or shrink what is above the text in view, such as a
        fold opening or a message arriving, and keep that text where it is on the screen.

        The text is the first line of text in view: the widget that holds it, and how far it
        is below the top of the view. Its place is measured in the pane's own layout, which
        scrolling doesn't move, and put back once the change is laid out. Changes that come
        before that keep the first one's text, so however many arrive at once, it is put back
        once, where it was.

        Args:
            change: The change.
        """
        if self._anchor is None:
            self._anchor = self._held or self._in_view()
        change()
        self._place_later()

    def _in_view(self) -> tuple[Widget, int] | None:
        """The first widget of text in view, and how far its top is below the view's: never
        the thread view's lines above and below its cards, which stay at its ends as cards are
        shown inside them (#133)."""
        top = round(self.scroll_y)
        for each in self.query(Static):
            if not each.display or each.has_class("thread-more"):
                continue
            y = self._content_y(each)
            if y is not None and y + each.virtual_region.height > top:
                return each, y - top
        return None

    def _content_y(self, widget: Widget) -> int | None:
        """Where a widget's top is in the pane's content, which scrolling doesn't move; None
        for one that isn't laid out in it."""
        if not widget.virtual_region.height:
            return None
        y = 0
        node: Widget = widget
        while node is not self:
            parent = node.parent
            if not isinstance(parent, Widget):
                return None
            y += node.virtual_region.y + (parent.styles.gutter.top if parent is not self else 0)
            node = parent
        return y

    def _card_top(self, view: ThreadView, card: MessageCard) -> int | None:
        """Where a card shown is in the pane's content, as :meth:`_content_y` says, without
        laying the whole screen out again, as Textual does to find a widget out of view (#222).

        A card out of view just above a card in view, as the one a ``k`` step goes to is, above
        the current card at the top of the view, starts where the card below it does, less the
        space Textual's vertical layout leaves between them and the rows the card took when it
        was last laid out. A card out of view just below a card in view, as the one a ``j`` step
        goes to is, below a current card taller than the view, starts where the card above it
        does, plus the rows that card took when it was last laid out and the space between them
        (#287). Any other card, or one whose rows, or the card above's, are yet to be laid out, is
        looked for."""
        if self.can_view_partial(card):
            return self._content_y(card)
        index = view.cards.index(card)
        if index + 1 < len(view.cards):
            below = view.cards[index + 1]
            y = self._content_y(below) if self.can_view_partial(below) else None
            rows = card.outer_size.height
            if y is not None and rows:
                return y - max(card.styles.margin.bottom, below.styles.margin.top) - rows
        if index > 0:
            above = view.cards[index - 1]
            y = self._content_y(above) if self.can_view_partial(above) else None
            rows = above.outer_size.height
            if y is not None and rows:
                return y + rows + max(above.styles.margin.bottom, card.styles.margin.top)
        return self._content_y(card)

    @property
    def placing(self) -> bool:
        """Whether the pane has yet to put the text in view back where it was, after a change
        that is still being laid out, to show the thread view's cards around it (#114), or to
        take the view where its scroll bar was dragged (#134)."""
        return self._placing or self._covering or self._going

    def _place_later(self) -> None:
        """Put the text in view back where it was, once what changed is laid out."""
        if not self._placing:
            self._placing = True
            self.call_after_refresh(self._place, PLACE_TRIES, None)

    def _place(self, tries: int, before: int | None, at: int | None = None) -> None:
        """Scroll so that the widget kept in view is where it was, and again after each
        refresh while its place still moves, as when a card's body mounts widgets of its own,
        which are laid out a refresh later; a few times at most.

        Args:
            tries: How many more times it may look.
            before: Where the widget was the last time it looked, if it did.
            at: Where the widget is in the pane's content, if that is known already, so that
                it isn't looked for this time (:meth:`_card_top`).
        """
        self._placing = False
        anchor = self._anchor
        if anchor is None or not anchor[0].is_attached:
            self._anchor = None
            self._cover_later()
            return
        widget, offset = anchor
        y = self._content_y(widget) if at is None else at
        if y is not None:
            # At once, not after the next refresh as by default: the next change measures
            # what is in view from where this leaves it.
            self._scrolling = True
            try:
                self.scroll_to(y=max(0, y - offset), animate=False, immediate=True)
            finally:
                self._scrolling = False
        if tries > 1 and (y is None or y != before):
            self._placing = True
            self.call_after_refresh(self._place, tries - 1, y)
        else:
            self._anchor = None
            self._cover_later()

    def _cover_later(self) -> None:
        """Show more of a long conversation's cards, or fewer, once what is in view is laid out
        and in its place (#114)."""
        if not self._covering and self.in_conversation:
            self._covering = True
            self.call_after_refresh(self._cover)

    def _cover(self) -> None:
        """Show :data:`BATCH` more cards at an end of those shown that is within a screen of
        what is in view, and, past :data:`SHOWN_CARDS`, hide the cards more than two screens
        out of view, keeping the text in view where it is. Each change is laid out, and put in
        place, before the next is worked out; cards are hidden only well past where more would
        be shown, so the two never take turns, and never at an end where more are.

        The ends are measured by the thread view's own place, which is in view while a
        conversation shows, so that no card out of view has to be found in the screen's layout
        unless some are to be hidden. Cards shown or hidden above what is in view also scroll
        the view at once to about where the text in view is to be put back (:meth:`_keep_ahead`).
        """
        self._covering = False
        if self._showing or self._placing or not self.in_conversation:
            return  # show_thread() and _place() cover once done.
        view = self.query_one("#reader-thread", ThreadView)
        changes = self._changes_at(view, round(self.scroll_y))
        if changes is None:
            return  # Not laid out: its new size, once it is, covers.
        before, after, above, below = changes
        if before or above:
            measured = self._measure(view)
            self.keep_place(partial(self._change_cards, before, after, above, below))
            self._keep_ahead(measured, view)
        elif after or below:
            self._change_cards(0, after, 0, below)  # Nothing above what is in view moves.

    def _keep_ahead(self, measured: Measured | None, view: ThreadView) -> None:
        """Scroll at once to about where :meth:`_place` is to put the text kept in view back,
        once the cards shown and hidden above it are laid out (:meth:`_scroll_ahead`), so that
        the frame that lays them out shows it about where it was, rather than where the view
        was (#134). Text outside the cards, as above them, isn't moved by them: the view stays.

        Args:
            measured: How the cards were laid out before they changed (:meth:`_measure`).
            view: The thread view, its cards changed.
        """
        anchor = self._anchor
        if measured is None or anchor is None:
            return
        widget, offset = anchor
        card = _card_of(widget)
        if card is None or card not in view.cards:
            return
        # Where the text is in its card, which the cards shown and hidden around it don't
        # change: in the layout from before they changed, as nothing is laid out again yet.
        y, top = self._content_y(widget), self._content_y(card)
        rows = measured.rows.get((card.row.kind, card.row.id), measured.average)
        if y is None or top is None or rows <= 0:
            return
        place = view.first + view.cards.index(card)
        self._scroll_ahead(measured, view, place, (y - top - offset) / rows)

    def _changes_at(self, view: ThreadView, top: int) -> tuple[int, int, int, int] | None:
        """The cards :meth:`_cover` shows and hides for the view scrolled to a place: how many
        to show before those shown and after, and how many of the first and of the last to
        hide; None while the thread view isn't laid out.

        Args:
            view: The thread view.
            top: Where the top of the view is, or is to be, in the pane's content.
        """
        y = self._content_y(view)
        screen = self.scrollable_content_region.height
        if y is None or not view.cards or screen <= 0:
            return None
        before = BATCH if view.first > 0 and y > top - screen else 0
        unshown = view.first + len(view.cards) < len(view.rows)
        after = BATCH if unshown and y + view.virtual_region.height < top + 2 * screen else 0
        above, below = self._far(view, top, screen, len(view.cards) + before + after)
        return before, after, above, below

    def _change_cards(self, before: int, after: int, above: int, below: int) -> None:
        """Hide some of the first cards shown and of the last, and show cards for more of the
        conversation's messages before and after, filled for those opened."""
        view = self.query_one("#reader-thread", ThreadView)
        if above or below:
            view.drop(above, below)
        if before or after:
            view.extend(before, after)
            self._fill_shown()

    def _far(self, view: ThreadView, top: int, screen: int, shown: int) -> tuple[int, int]:
        """How many of the first cards shown, and of the last, are to be hidden, for so many
        shown: those past :data:`SHOWN_CARDS` more than two screens out of view."""
        excess = shown - SHOWN_CARDS
        if excess <= 0:
            return 0, 0
        above = 0
        for card in view.cards:
            if above >= excess:
                break
            y = self._content_y(card)
            if y is None or y + card.virtual_region.height >= top - 2 * screen:
                break
            above += 1
        below = 0
        for card in reversed(view.cards[above:]):
            if above + below >= excess:
                break
            y = self._content_y(card)
            if y is None or y <= top + 3 * screen:
                break
            below += 1
        return above, below

    def watch_scroll_y(self, old: float, new: float) -> None:
        """Let go of the card the view holds once the view is scrolled otherwise, as by the
        user, so that what is then in view is kept instead; and show the cards around it. Brought
        back to the end of what the pane holds as that shrinks, as when the thread view shows
        cards above and hides some below at once (#114), the view isn't scrolled otherwise.

        The scrollbar's thumb follows too while the scrollbar is hidden, which Textual's own
        watcher skips: a message shown after a conversation scrolled down goes back to the top
        before its body is laid out, and would show the thumb where the conversation was."""
        super().watch_scroll_y(old, new)
        self.vertical_scrollbar.position = new
        brought_back = new == self.max_scroll_y < old
        if not self._scrolling and not brought_back:
            self._held = self._anchor = None
            self._cover_later()

    def watch_virtual_size(self, old: Size, new: Size) -> None:
        """Keep the card the view holds where it is as what is around it is laid out: a body's
        widgets are, a refresh or more after it arrives, which can be after its place was put
        back, so that it moves again. Then show the cards around what is in view (#114)."""
        if self._held is not None and new.height != old.height:
            if self._anchor is None:
                self._anchor = self._held
            self._place_later()
        self._cover_later()

    def _size_updated(
        self, size: Size, virtual_size: Size, container_size: Size, layout: bool = True
    ) -> bool:
        """Take the pane's new size as Textual does, and answer a change in the height of what it
        holds as :meth:`watch_virtual_size` does, however Textual sets it.

        Textual lays out only what is in view after a scroll, and sets the height it finds then
        without calling the watcher (``layout`` False). That layout can be the first to find a
        body laid out late: one whose request to be laid out was still on its way to the screen
        when the scroll's refresh came, which then takes it in all the same. The full layout that
        follows finds the height as it is and calls nothing, so the view would stay short of the
        card it holds for good, the rows the body added above it (#411).

        Args:
            size: The pane's size on the screen.
            virtual_size: The size of what it holds.
            container_size: The size of its container.
            layout: Whether Textual calls the watchers of the size: False for its layout of what
                is in view alone.

        Returns:
            Whether any of the sizes changed, for Textual to send the pane a resize.
        """
        before = self.virtual_size
        resized = super()._size_updated(size, virtual_size, container_size, layout)
        if not layout and self.virtual_size != before:
            self.watch_virtual_size(before, self.virtual_size)
        return resized

    # --- The scroll bar (#134) ----------------------------------------------------------------

    @property
    def vertical_scrollbar(self) -> ScrollBar:
        """The pane's vertical scroll bar, made the first time it is asked for, as Textual makes
        its own: a :class:`~mail_archive.tui.widgets.thread.ConversationBar`, which stands for a
        long conversation's messages, and is Textual's own bar otherwise.

        Returns:
            The bar.
        """
        if self._vertical_scrollbar is None:
            bar = ConversationBar(self._span, self._go_to, thickness=self.scrollbar_size_vertical)
            bar.display = False
            self._vertical_scrollbar = bar
            self.app._start_widget(self, bar)  # As Textual's own property starts its bars.
        return self._vertical_scrollbar

    def _redraw_bar(self) -> None:
        """Have the scroll bar drawn again in the next frame, once the thread view's cards or
        messages, which its thumb stands for, have changed and are laid out again.

        Textual draws a bar again only as the scroll, the height of what the pane holds, a
        grab or the mouse over it changes: a move, or a read of the mail, whose cards lay out
        to the scroll and the height the last ones did changes none of them.
        """
        if self._vertical_scrollbar is not None:
            self._vertical_scrollbar.refresh()

    def _span(self) -> Span | None:
        """Where the view is among a long conversation's messages, for the scroll bar to stand
        for: the place of the message whose card is at the top of the view, with how far into
        its card, and how many messages are in view, measured in the cards laid out.

        None for one message, for a conversation of :data:`SHOWN_CARDS` messages at most, all of
        whose cards the view shows, so that Textual's bar stands for them as it is, and while the
        cards aren't laid out.

        It looks only at the cards in view, as a rule: after a scroll, Textual finds a widget
        out of view only by laying the whole screen out again, which each draw of the bar would
        then cost.
        """
        view = self._thread_view
        if view is None or not self.in_conversation or len(view.rows) <= SHOWN_CARDS:
            return None
        seen = [index for index, card in enumerate(view.cards) if self.can_view_partial(card)]
        top = self.scroll_y
        start = self._spot(view, top, seen)
        end = self._spot(view, top + self.scrollable_content_region.height, seen)
        if start is None or end is None:
            return None
        return Span(start, max(end - start, 1 / BAR_UNITS), len(view.rows))

    def _spot(self, view: ThreadView, y: float, seen: Sequence[int] = ()) -> float | None:
        """Where a row of the pane's content is among the conversation's messages: the place of
        the message whose card it is in, and how far into the card as a fraction, the space
        below the card counted in it. Above the cards, the first card's place; below them, past
        the last one's. None while the cards aren't laid out.

        Args:
            view: The thread view.
            y: The row.
            seen: The places among the cards shown of those in view, in order, if any: the row
                is looked for among them, but for a row above them, in the space below a card
                out of view, which is looked for among all the cards shown.
        """
        top = self._content_y(view)
        cards = view.cards
        if top is None or not cards:
            return None
        inside = y - top - view.styles.gutter.top
        among: Sequence[int] = range(len(cards))
        if seen and (seen[0] == 0 or _card_y(cards[seen[0]]) <= inside):
            among = seen
        at = bisect_right(among, inside, key=lambda each: _card_y(cards[each])) - 1
        if at < 0:
            return float(view.first)
        index = among[at]
        box = self._card_box(view, index)
        if box is None:
            return None
        card_top, height = box
        return view.first + index + min(1.0, (y - card_top) / height)

    def _card_box(self, view: ThreadView, index: int) -> tuple[int, int] | None:
        """Where a card shown is in the pane's content, and how many rows it takes with the
        space below it, down to the next card; None while it isn't laid out. The next card
        starts below that space, so it isn't looked at: out of view, finding it would lay the
        screen out again."""
        card = view.cards[index]
        region = card.virtual_region
        top = self._content_y(view)
        if top is None or not region.height:
            return None
        return top + view.styles.gutter.top + region.y, region.height + card.styles.margin.bottom

    def action_scroll_home(self) -> None:
        """``Home``: in a conversation, make its first message current and go to the top
        (:meth:`_go_to_end`); else scroll to the top, as Textual's own ``Home`` does."""
        self._go_to_end(last=False)

    def action_scroll_end(self) -> None:
        """``End``: in a conversation, make its last message current and go to the end
        (:meth:`_go_to_end`); else scroll to the end, as Textual's own ``End`` does."""
        self._go_to_end(last=True)

    def _go_to_end(self, *, last: bool) -> None:
        """Make a conversation's first message current, or its last, in the order the view shows
        them, as a step to it would: its card marked, and the banner and the keys on it (#281).
        Then take the view to that end: in a long conversation, whose scroll bar stands for its
        messages, to the message's card in one move, as dragging the bar's thumb to that end
        does (#222), which shows the card; else as Textual's own ``Home`` and ``End`` scroll,
        for one message too. Where the pane can't scroll, Textual's leave the key to the list,
        whose cursor it moves: one message does so still, but a conversation keeps the key, so
        that it doesn't leave the conversation.

        Nothing holds the view there, as nothing holds it after a drag of the bar (#165). A
        step holds its card's top at the top of the view (:meth:`_scroll_to_card`), and a read
        of the mail takes the view back there; ``Home`` goes to the top of the pane, with the
        banner and headers above the first card, and ``End`` to the end of the last card, so a
        hold would move the view at the next read of the mail. The message made current is in
        view at either end, and a read of the mail keeps what is in view.

        Args:
            last: Go to the last message; else to the first.
        """
        view = self._thread_view
        conversation = self.in_conversation
        if conversation and view is not None and view.rows:
            view.make_current(len(view.rows) - 1 if last else 0)
            self.current = view.rows[view.current]
            self._current_opened()
            self._draw_banner()
            self._held = self._anchor = None  # Not a step's card, nor a place to put back.
        if self._span() is not None:
            self._go_to(1.0 if last else 0.0)
            return
        try:
            if last:
                super().action_scroll_end()
            else:
                super().action_scroll_home()
        except SkipAction:
            if not conversation:
                raise

    def _go_to(self, ratio: float) -> None:
        """Take the view to a place along a long conversation, as its scroll bar's thumb is
        dragged there or the bar clicked there: once the screen has been drawn again, so that
        however many times the mouse moves before then, the view goes once, to the last place.

        Args:
            ratio: Where along the bar: 0 at its top, for the first message, to 1 at its bottom,
                for the last.
        """
        self._target = min(1.0, max(0.0, ratio))
        if not self._going:
            self._going = True
            self.call_after_refresh(self._go)

    def _go(self) -> None:
        """Take the view where :meth:`_go_to` was last asked to, in one move.

        A place along the bar is a message's place, and how far into its card, among those the
        top of the view can be at; at the bar's top, the top of the pane, and at its bottom,
        the end of the conversation. Where the cards shown are those that the view there would
        show (:meth:`_changes_at`), it scrolls there. Else the view shows the cards around the
        message, as many as it shows at first, rather than more at a time as it nears them,
        those it shares with the cards shown kept as they are (:meth:`ThreadView.around`); and
        once they are laid out, the message's card is put where the place says, the view
        scrolled about there at once (:meth:`_scroll_ahead`).

        Nothing is held there: the view is where the user took it, as when scrolled, so that a
        read of the mail keeps what is in view rather than the current message (#165).
        """
        self._going = False
        ratio, self._target = self._target, None
        view = self._thread_view
        span = self._span()
        if ratio is None or view is None or span is None:
            return
        spot = ratio * (span.total - span.size)
        place, into = (span.total - 1, 0.0) if ratio >= 1 else (int(spot), spot - int(spot))
        self._held = self._anchor = None
        y = self._view_at(view, place, into, ratio)
        changes = self._changes_at(view, y) if y is not None else None
        if y is not None and changes is not None and not any(changes):
            self.scroll_to(y=y, animate=False, immediate=True)
            return
        measured = self._measure(view)
        view.around(place)
        self._fill_shown()
        if ratio <= 0:  # Nothing above the cards moves as they are laid out.
            self.scroll_home(animate=False, immediate=True)
            return
        card = view.cards[place - view.first]
        self._anchor = (card, -self._scroll_ahead(measured, view, place, into))
        self._place_later()

    def _view_at(self, view: ThreadView, place: int, into: float, ratio: float) -> int | None:
        """Where the top of the view is to be, in the pane's content, for a place along the
        conversation's scroll bar (:meth:`_go`), by the cards laid out: None while the message
        has no card laid out."""
        if not view.first <= place < view.first + len(view.cards):
            return None
        box = self._card_box(view, place - view.first)
        if box is None:
            return None
        end = round(self.max_scroll_y)
        if ratio <= 0:
            return 0
        if ratio >= 1:
            return end
        top, height = box
        return min(end, round(top + into * height))

    def _measure(self, view: ThreadView) -> Measured | None:
        """How the thread view's cards are laid out, for :meth:`_scroll_ahead`: None while they
        aren't."""
        cards = view.cards
        top = self._content_y(view)
        regions = [card.virtual_region for card in cards]
        if top is None or not cards or not all(region.height for region in regions):
            return None
        ends = [region.y for region in regions[1:]]
        ends.append(regions[-1].bottom + cards[-1].styles.margin.bottom)
        rows = {
            (card.row.kind, card.row.id): end - region.y
            for card, region, end in zip(cards, regions, ends, strict=True)
        }
        return Measured(top + view.styles.gutter.top, rows, (ends[-1] - regions[0].y) / len(cards))

    def _scroll_ahead(
        self, measured: Measured | None, view: ThreadView, place: int, into: float = 0.0
    ) -> int:
        """Scroll at once to where a message's card is to be once the cards now shown are laid
        out, by how the cards were laid out before they changed (#134): each card as tall as its
        message's was, and one whose message had none as tall as they were on average.

        Textual draws the frame that lays the cards out before the card can be put in its place
        exactly, after it: scrolled now, that frame shows the cards about where they go, and
        just where they go while their messages' cards were laid out, rather than where the view
        was.

        Args:
            measured: How the cards were laid out (:meth:`_measure`).
            view: The thread view, its cards changed.
            place: The message's place among the rows.
            into: How far into the card the top of the view is to be, as a fraction of it.

        Returns:
            How many rows into the card that is, as the view scrolled; 0 when it didn't.
        """
        if measured is None:
            return 0
        y = measured.top + view.lead
        for card in view.cards[: place - view.first]:
            y += measured.rows.get((card.row.kind, card.row.id), measured.average)
        card = view.cards[place - view.first]
        rows = round(into * measured.rows.get((card.row.kind, card.row.id), measured.average))
        self._scrolling = True
        try:
            self.scroll_to(y=round(y) + rows, animate=False, immediate=True)
        finally:
            self._scrolling = False
        return rows

    @property
    def links(self) -> tuple[Link, ...]:
        """The open message's links, by number."""
        return self.loaded.rendered.links if self.loaded is not None else ()

    @property
    def attachments(self) -> tuple[Attachment, ...]:
        """The open message's attachments."""
        return self.loaded.rendered.attachments if self.loaded is not None else ()

    def _note(self, text: Text) -> None:
        """Say something above the body, or nothing, which takes no line."""
        note = self.query_one("#reader-note", Static)
        note.update(text)
        note.display = bool(text.plain.strip())

    def _hint(self, name: str) -> str:
        """An action's first key, as the hints show it, or empty when it has none."""
        keys = self.keys.keys_for(name)
        return display(keys[0]) if keys else ""

    def _draw_banner(self) -> None:
        """The state's glyph and words, then the hints and where the copy shown came from: of
        the message shown, or a conversation's current message. A message of a search's
        conversation that doesn't match has no hints, since ``e`` takes the matches alone
        (#289)."""
        row = self.current if self.in_conversation and self.current is not None else self.row
        if row is None:
            return
        state = row.state
        shade = color(self, STATE_COLORS[state.place])
        line = Text()
        line.append(f"{self.glyphs.places[state.place]} ", style=shade + Style(bold=True))
        line.append(banner(state), style=shade)
        if state.backup:
            line.append(f" {self.glyphs.backup}", style=color(self, "state-backup"))
        hints = HINTS[state.place] if row.matches is not False else ()
        notes = [f"{key} {words}" for name, words in hints if (key := self._hint(name))]
        if self.loaded is not None:
            notes.append(ORIGINS[self.loaded.opened.origin])
        if notes:
            line.append("\n  " + "   ".join(notes), style="dim")
        shown = self.query_one("#reader-banner", Static)
        if shown.content != line:  # As when j or k goes to a message of the same state (#133).
            shown.update(line)

    def _draw_headers(self) -> None:
        """The headers: the message's own once opened, else the cache's; for a conversation,
        its subject above, and how many messages it holds, in which order."""
        row = self.row
        if row is None:
            return
        if self.in_conversation:
            self.border_title = Text(subject(row.subject))
            order = "newest first" if self.newest_first else "oldest first"
            line = Text(f"{count(row.messages, 'message')} in this conversation, {order}")
            if row.hits:  # A search's: how many match, each card of them saying so (#289).
                line.append(f"; {row.matching:,} {_match(row.matching)} the search")
            line.stylize("dim")
            self.query_one("#reader-headers", Static).update(line)
            return
        if self.loaded is not None:
            headers = self.loaded.rendered.headers
            title = subject(headers.subject or (self._details.subject if self._details else None))
            drawn = _parsed_headers(row, headers, self._folder, self._tz)
        else:
            title = subject(self._details.subject if self._details is not None else row.subject)
            drawn = _headers(row, self._details, self._folder, self._tz)
        self.border_title = Text(title)
        self.query_one("#reader-headers", Static).update(drawn)

    def _draw_body(self) -> None:
        """The body, links and attachments of the message opened; or why it couldn't be.

        The body's widgets stay, hidden while no body shows, and the next message's blocks
        reuse them by kind (:meth:`MessageBody.show`, #315): going from message to message
        makes and removes no widget unless one has more runs of text or folds than the other,
        which keeps the UI thread's work for each small."""
        body = self.query_one("#reader-body", MessageBody)
        links = self.query_one("#reader-links", Static)
        attachments = self.query_one("#reader-attachments", Static)
        links.update(Text())
        attachments.update(Text())
        if self.problem is not None or self.loaded is None:
            body.display = False
            self._note(_problem_text(self.problem) if self.problem is not None else Text())
            return
        rendered = self.loaded.rendered
        self._note(self._notes(rendered))
        body.show(rendered.blocks)
        body.display = bool(rendered.blocks)
        links.update(self._links_text(rendered.links))
        attachments.update(self._attachments_text(rendered.attachments))

    def _notes(self, rendered: Rendered) -> Text:
        """What the reader says about the body: where it came from, and what is missing."""
        notes = []
        if rendered.shown is Part.HTML:
            notes.append("From its HTML part: images and other remote content aren't loaded.")
        elif rendered.shown is Part.NONE:
            notes.append("This message has no text to show.")
        if rendered.truncated:
            source = self._hint("view_source")
            more = f": {source} shows its source" if source else ""
            notes.append(f"It's too long to show in full{more}.")
        text = Text("\n".join(notes), style="dim")
        if notes:
            text.append("\n")
        return text

    def _links_text(self, links: Sequence[Link]) -> Text:
        """The footnote list of the body's links."""
        if not links:
            return Text()
        text = Text("Links", style="bold")
        keys = self.keys.keys_for("open_link")
        hints = []
        if keys:
            hints.append(f"{self.keys.shown('open_link')} open one")
        if listing := self._hint("list_links"):
            hints.append(f"{listing} lists them")
        if hints:
            text.append("   " + " · ".join(hints), style="dim")
        for link in links:
            text.append("\n")
            text.append_text(describe_link(link))
        return text

    def _attachments_text(self, attachments: Sequence[Attachment]) -> Text:
        """The list of the message's attachments."""
        if not attachments:
            return Text()
        text = Text("Attachments", style="bold")
        if key := self._hint("save_attachment"):
            text.append(f"   {key} saves one", style="dim")
        for attachment in attachments:
            text.append("\n@ ")
            text.append_text(describe_attachment(attachment))
        return text

    # --- What its keys do -------------------------------------------------------------------

    def toggle_folds(self) -> None:
        """Open every fold of the body, or close them all once all are open: of a
        conversation, the current message's. The text in view stays where it is."""
        toggled: list[bool] = []
        if self.in_conversation:
            card = self.query_one("#reader-thread", ThreadView).current_card
            if card is not None:
                self.keep_place(lambda: toggled.append(card.toggle_folds()))
        else:
            body = self.query_one("#reader-body", MessageBody)
            if body.display:
                self.keep_place(lambda: toggled.append(body.toggle_folds()))
        if not any(toggled):
            self.app.bell()

    def open_link(self, number: int | None = None) -> None:
        """Open a link, by its number, once its target is confirmed; with no number, list them.

        Args:
            number: The link's number.
        """
        links = self.links
        if not links:
            self.app.notify("This message has no links.", markup=False)
            return
        if number is None:
            self.list_links()
            return
        link = next((each for each in links if each.number == number), None)
        if link is None:
            count = len(links)
            has = f"{count} link{'' if count == 1 else 's'}"
            self.app.notify(f"This message has no link {number}: it has {has}.", markup=False)
            return
        self._confirm(link)

    def list_links(self) -> None:
        """List every link, each to open once its target is confirmed."""
        links = self.links
        if not links:
            self.app.notify("This message has no links.", markup=False)
            return
        self.app.push_screen(LinkList(links), callback=self._chosen)

    def _chosen(self, link: Link | None) -> None:
        if link is not None:
            self._confirm(link)

    def _confirm(self, link: Link) -> None:
        """Show a link's full target, and open it only if the user says so."""
        self.app.push_screen(ConfirmLink(link), callback=partial(self._confirmed, link))

    def _confirmed(self, link: Link, yes: bool | None) -> None:
        target = link_target(link.url)
        if yes and target is not None:
            self.run_worker(
                partial(self._browse, target), thread=True, group="browser", exit_on_error=False
            )

    def _browse(self, target: str) -> None:
        """Hand a confirmed link to the browser, on a thread worker."""
        if not open_in_browser(target):
            self.app.call_from_thread(
                self.app.notify, "The browser didn't take the link.", severity="warning"
            )

    def save_attachment(self) -> None:
        """Ask which attachment to save, and where; nothing is written until the user says."""
        if self.loaded is None:
            self.app.notify("Open a message first: this one isn't open.", markup=False)
            return
        attachments = self.attachments
        if not attachments:
            self.app.notify("This message has no attachments.", markup=False)
            return
        self.run_worker(
            partial(self._prepare_save, self.loaded.opened.raw, attachments),
            thread=True,
            group="attachments",
            exit_on_error=False,
        )

    def _prepare_save(self, raw: bytes, attachments: tuple[Attachment, ...]) -> None:
        """Find where each attachment would go, on a thread worker, then ask."""
        suggested = suggestions(downloads(), attachments)
        self.app.call_from_thread(self._ask_save, raw, attachments, suggested)

    def _ask_save(
        self, raw: bytes, attachments: tuple[Attachment, ...], suggested: dict[int, Path]
    ) -> None:
        if self.loaded is not None and self.loaded.opened.raw is raw:
            dialog = SaveAttachment(raw, attachments, suggested)
            self.app.push_screen(dialog, callback=self._saved)

    def _saved(self, path: Path | None) -> None:
        if path is not None:
            self.app.notify(f"Saved {one_line(shown_path(path))}", markup=False)

    def view_source(self) -> None:
        """Show the message's raw source."""
        if self.loaded is None:
            self.app.notify("Open a message first: this one isn't open.", markup=False)
            return
        loaded = self.loaded
        self.run_worker(
            partial(self._prepare_source, loaded), thread=True, group="source", exit_on_error=False
        )

    def _prepare_source(self, loaded: Loaded) -> None:
        """Make the source safe to draw, on a thread worker, then show it."""
        lines = source_lines(loaded.opened.raw)
        self.app.call_from_thread(
            self.app.push_screen, SourceScreen(lines, loaded.rendered.headers.subject)
        )


def _match(number: int) -> str:
    """The verb for how many messages match a search: ``matches`` for one, else ``match``."""
    return "matches" if number == 1 else "match"


def _newest(shown: Sequence[Row], *, newest_first: bool) -> int:
    """Where the thread view opens when its row's own message isn't among those shown: at the
    newest message; of a search's conversation, at the newest that matches, if any does (#289).

    Args:
        shown: The conversation's messages, in the order they show.
        newest_first: Whether they run newest first.

    Returns:
        Its place among them.
    """
    order = range(len(shown)) if newest_first else range(len(shown) - 1, -1, -1)
    return next((each for each in order if shown[each].matches), order[0] if shown else 0)


def _card_y(card: MessageCard) -> int:
    """Where a card's top is in the thread view's layout, for finding a row's card (#134)."""
    return card.virtual_region.y


def _card_of(widget: Widget) -> MessageCard | None:
    """The card a widget is in, or is; None for one in no card, such as the headers."""
    return next(
        (each for each in widget.ancestors_with_self if isinstance(each, MessageCard)), None
    )


def _unfill(cards: Sequence[MessageCard]) -> None:
    """Show cards as not yet opened, as their messages are to be opened again (#155, #266)."""
    for card in cards:
        card.reset(card.row, current=card.current, opened=card.opened)


def _problem_text(problem: Problem) -> Text:
    """Say why a message couldn't be opened."""
    why = one_line(problem.message).strip()
    if problem.offline:
        return Text(
            f"Not available offline: this message isn't in your vault, and {why}.\n"
            "Archived mail opens without a connection.\n",
            style="bold",
        )
    return Text(f"Can't open this message: {why}.\n", style="bold")


def _headers(row: Row, details: Details | None, folder: str | None, tz: tzinfo | None) -> Text:
    """Lay out a message's headers from the cache: From, To, Cc, Date and Subject; the Date
    header is the sender's own claim (D18), and the time the server received it stands in for a
    missing one."""
    lines: list[tuple[str, str]] = []
    if details is None:
        lines.append(("From", mailbox(row.from_name, row.from_address)))
        lines.append(("Subject", subject(row.subject)))
    else:
        lines.append(("From", mailbox(details.from_name, details.from_address)))
        to = ", ".join(filter(None, (mailbox(name, address) for name, address in details.to)))
        cc = ", ".join(filter(None, (mailbox(name, address) for name, address in details.cc)))
        if to:
            lines.append(("To", to))
        if cc:
            lines.append(("Cc", cc))
        if not to and not cc and details.recipients:
            lines.append(("To, Cc", one_line(details.recipients)))
        if details.date is not None:
            lines.append(("Date", full_date(details.date, tz)))
        elif row.date is not None:
            lines.append(("Received", full_date(row.date, tz)))
        lines.append(("Subject", subject(details.subject)))
    return _lay_out(lines, folder)


def _parsed_headers(row: Row, headers: Headers, folder: str | None, tz: tzinfo | None) -> Text:
    """Lay out the headers the message itself gives: From, To, Cc, Date and Subject (D18)."""
    lines: list[tuple[str, str]] = []
    sender = ", ".join(filter(None, (mailbox(name, address) for name, address in headers.sender)))
    lines.append(("From", sender or NO_SENDER))
    to = ", ".join(filter(None, (mailbox(name, address) for name, address in headers.to)))
    cc = ", ".join(filter(None, (mailbox(name, address) for name, address in headers.cc)))
    if to:
        lines.append(("To", to))
    if cc:
        lines.append(("Cc", cc))
    if headers.date is not None:
        lines.append(("Date", full_date(headers.date, tz)))
    elif row.date is not None:
        lines.append(("Received", full_date(row.date, tz)))
    lines.append(("Subject", subject(headers.subject)))
    return _lay_out(lines, folder)


def _lay_out(lines: list[tuple[str, str]], folder: str | None) -> Text:
    """Lay out headers, a name and a value a line, and where the message is."""
    if folder:
        lines.append(("Folder", folder))
    text = Text()
    for number, (name, value) in enumerate(lines):
        if number:
            text.append("\n")
        text.append(f"{name}: ", style="bold")
        text.append(value)
    return text
