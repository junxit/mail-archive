"""The message list: a virtual list of a folder's mail, drawn a line at a time (docs/PLAN.md §6.1).

It is a Line API widget (``ScrollView``): Textual asks it for each visible line, and it draws the
row from a small cache of pages, never from the whole folder. A page it lacks is read on the
data thread (:class:`~mail_archive.tui.data.MailData`): the next page after a page it has, or
the one before, by keyset (:func:`mail_archive.core.listing.page`); the folder's last page from
its end; and only for a jump, as when the scroll bar is dragged, by offset. Until a page
arrives its rows show as placeholders. At most :data:`MAX_PAGES` pages are kept, so memory
doesn't grow with the folder.

Each row takes two lines: the cursor or selection mark, the state glyph, the backup dot, the
sender, the star and the date; then the subject and the attachment mark. Senders and subjects
are drawn through :func:`~mail_archive.tui.text.one_line`, as plain segments, never markup
(D20). A list of several accounts' mail, a unified one such as All Inboxes (#12), a search's
or a saved view's, marks each row under its state with its account's color.

Keys come from the app's key table (:mod:`mail_archive.tui.keys`), which calls :meth:`move`,
:meth:`page`, :meth:`toggle_selection` and :meth:`deselect_all`; this widget binds none of
its own, so overrides apply to it as to everything else.

**Searches and refreshes (#29).** :meth:`show_rows` lists rows given whole, a search's, in
place of a folder's. :meth:`reload` reads a folder's rows in view again, as after another
process wrote: the old rows stay drawn until the new ones are in, and the cursor stays on its
message, wherever that has moved.

**Conversations (#10).** A folder lists each conversation once, at its newest row there
(:func:`mail_archive.core.listing.page` with ``conversations``). A conversation of more than one
message shows who wrote it and how many messages it holds, ``(5) ▸``.
:meth:`~MessageList.expand_conversation` shows its messages below it, from every folder of the
account, each with the folder it is in when that is another, oldest first or newest first as
the config says (``thread_order``), and :meth:`~MessageList.collapse_conversation` hides them;
one conversation is expanded at a time, and the rows above it don't move, so the list keeps its
place. Read again, the list keeps the cursor on the expanded conversation's row, which it tells
by its thread, wherever that row now is (#359). Selecting a conversation's row selects every
message of it.

**A search's conversations (#289).** A search's rows are gathered into conversations too, each
at its newest hit (:func:`mail_archive.core.listing.found` with ``conversations``), and such a
row stands for its hits alone: it says how many of its messages match, ``(3 of 5) ▸``, and
selecting it selects only those. Expanded, it shows the whole conversation, the messages that
don't match muted; those stand for no message, so they can't be selected. Run again, the search
gives the expanded conversation's messages read again with its rows, which stay shown.
"""

import json
from collections import OrderedDict
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, tzinfo
from typing import Any

from rich.cells import cell_len
from rich.segment import Segment
from rich.style import Style
from textual.events import Click
from textual.geometry import Region, Size
from textual.message import Message
from textual.scroll_view import ScrollView
from textual.strip import Strip

from mail_archive.core import listing
from mail_archive.core.db import read_transaction
from mail_archive.core.listing import Listed, Matching, Row, Scope, Unified
from mail_archive.core.state import VAULT_SCHEMA, Place
from mail_archive.tui.data import MailData
from mail_archive.tui.text import DATE_WIDTH, fit, list_date, one_line, sender, subject
from mail_archive.tui.theme import UNICODE, Glyphs, text_style
from mail_archive.tui.widgets.body import CLOSED, OPEN
from mail_archive.tui.work import later

#: Lines each row takes.
ROW_HEIGHT = 2

#: How far a conversation's messages are set in, below its row.
INDENT = 2

#: Rows a page holds, and the most pages kept at once.
PAGE_ROWS = listing.PAGE
MAX_PAGES = 8

#: The component class that colors each state's glyph.
_PLACE_CLASSES = {
    Place.SERVER_ONLY: "message-list--server",
    Place.IN_VAULT: "message-list--vault",
    Place.ONLY_COPY: "message-list--only",
}

#: What an empty list says, by scope.
_EMPTY = {
    Scope.ALL: "No mail in this folder.",
    Scope.SERVER: "Nothing on the server in this folder.",
    Scope.VAULT: "Nothing from this folder in your vault.",
}

#: What an empty unified list says, by scope.
_EMPTY_UNIFIED = {
    Scope.ALL: "No mail in any inbox.",
    Scope.SERVER: "Nothing on the server in any inbox.",
    Scope.VAULT: "Nothing from any inbox in your vault.",
}

#: What a view's mail says with no rows in a scope, as a group of it shows in Explorer (#163).
_EMPTY_MATCHING = {
    Scope.ALL: "No mail matches this view.",
    Scope.SERVER: "Nothing on the server matches this view.",
    Scope.VAULT: "Nothing in your vault matches this view.",
}

#: What a retired account's folder says in the Server scope: its server is never read (D7).
RETIRED_SERVER = "Retired account: its server isn't read."


@dataclass(slots=True)
class _Opened:
    """The conversation whose messages show below its row.

    Attributes:
        top: Its row, among the list's own rows: what the folder's pages count.
        row: That row.
        members: Its messages, as rows, in the order they show.
        home: The folder its row is in, which its messages there don't name.
    """

    top: int
    row: Row
    members: list[Row]
    home: str | None


class MessageList(ScrollView, can_focus=True, inherit_bindings=False):
    """The list of a folder's messages.

    Attributes:
        source: The folder shown, or the unified list of folders, such as All Inboxes; or None.
        scope: Which of its rows.
        cursor: The row the cursor is on, counting from 0, an expanded conversation's messages
            included.
        selected: The selected messages, each ``(kind, id)``.
        note: What the list says while it has no rows, such as why it can't show any.
        conversations: Whether a folder lists each conversation once (#10).
        newest_first: Whether a conversation's messages run newest first.
        account_colors: Each account's color, by its id. A list of several accounts' mail, a
            unified list or rows given whole, as a search's, marks each row with its account's
            color (#12); an account without one, as a retired account, is marked muted.
    """

    DEFAULT_CSS = """
    MessageList { overflow-x: hidden; scrollbar-size-vertical: 1; background: transparent; }
    MessageList > .message-list--cursor { background: $accent 22%; }
    MessageList:focus > .message-list--cursor { background: $accent 30%; }
    MessageList > .message-list--selected { background: $secondary 25%; }
    MessageList > .message-list--mark { color: $accent; text-style: bold; }
    MessageList > .message-list--server { color: $state-server; }
    MessageList > .message-list--vault { color: $state-vault; }
    MessageList > .message-list--only { color: $state-only; }
    MessageList > .message-list--backup { color: $state-backup; }
    MessageList > .message-list--unread { text-style: bold; }
    MessageList > .message-list--star { color: $warning; }
    MessageList > .message-list--muted { color: $text-muted; }
    MessageList > .message-list--placeholder { color: $text-disabled; }
    """

    COMPONENT_CLASSES = {
        "message-list--cursor",
        "message-list--selected",
        "message-list--mark",
        "message-list--server",
        "message-list--vault",
        "message-list--only",
        "message-list--backup",
        "message-list--unread",
        "message-list--star",
        "message-list--muted",
        "message-list--placeholder",
    }

    class Highlighted(Message):
        """The cursor is on a row, or on none.

        Attributes:
            row: The row, or None when the list is empty.
            again: Whether the row is the one message the row announced last was, read again
                with another state or flags, as after a write, a sync or another client's
                change, rather than a row the cursor came to: the reader shows it again, but
                doesn't mark it read again (#318). Of a conversation's row, whether it is the
                same conversation's, read again, whatever hits it stands for now, as a search's
                once a reply has come in: the thread view keeps its current message (#404).
                False for the first row a list shows.
            slid: Whether the row came under the cursor as the list was read again, in place of
                a row the read couldn't find though the list still holds its message, as when a
                new message took an expanded conversation's row off the pages read (#382): the
                reader shows it, but the user didn't come to it, so it isn't marked read until
                they do (#404). False for a row the cursor moved to, and for one that took the
                place of a message that left the list, as after a delete, which the reader
                comes to as ever.
        """

        def __init__(self, row: Row | None, *, again: bool = False, slid: bool = False) -> None:
            """Make the message.

            Args:
                row: The row, or None.
                again: Whether it is the message last announced, read again.
                slid: Whether it slid under the cursor, rather than the cursor came to it.
            """
            super().__init__()
            self.row = row
            self.again = again
            self.slid = slid

    class SelectionChanged(Message):
        """Rows were selected or deselected.

        Attributes:
            count: How many are selected now.
        """

        def __init__(self, count: int) -> None:
            """Make the message.

            Args:
                count: How many rows are selected.
            """
            super().__init__()
            self.count = count

    def __init__(
        self,
        data: MailData,
        *,
        now: Callable[[], datetime],
        tz: tzinfo | None = None,
        glyphs: Glyphs = UNICODE,
        newest_first: bool = False,
        **options: Any,
    ) -> None:
        """Make an empty list.

        Args:
            data: Where pages are read.
            now: The clock, for dates such as "Yesterday".
            tz: The zone dates are shown in; None for the local one.
            glyphs: The glyph set.
            newest_first: Show a conversation's messages newest first.
            **options: Textual's widget options, such as ``id``.
        """
        super().__init__(**options)
        self._data = data
        self._now = now
        self._tz = tz
        self.glyphs = glyphs
        self.conversations = True
        self.newest_first = newest_first
        self.source: Listed | None = None
        self.scope = Scope.ALL
        self._count = listing.Size()
        self._known = False
        self.cursor = 0
        self.selected: set[tuple[int, int]] = set()
        self.note: str | None = None
        self._pages: OrderedDict[int, list[Row]] = OrderedDict()
        self._loading: set[int] = set()
        self._generation = 0
        self._highlighted: Row | None = None
        # Whether the next row announced slid under the cursor as the list was read again,
        # rather than the cursor came to it (#404), until it is announced or the cursor moves.
        self._slid = False
        self._restore = 0
        self._opened: _Opened | None = None
        self.account_colors: dict[str, str] = {}
        self._marked = False  # Whether rows show their account's mark.
        self._owners: dict[tuple[int, int], str | None] = {}  # Each selected message's account.
        self._texts: dict[str, Style] = {}  # The text classes' styles worked out, by name.

    # --- What it lists ----------------------------------------------------------------------

    @property
    def rows(self) -> int:
        """How many rows the list holds, as far as it knows: an expanded conversation's
        messages included."""
        return self._count.rows + self._extra

    @property
    def _extra(self) -> int:
        """How many rows the expanded conversation's messages add."""
        return len(self._opened.members) if self._opened is not None else 0

    def _split(self, index: int) -> tuple[int, int | None]:
        """Say which row a line of rows shows: one of the list's own, or a message of the
        expanded conversation.

        Returns:
            The list's own row, and the message's place among the conversation's, or None.
        """
        opened = self._opened
        if opened is None or index <= opened.top:
            return index, None
        if index <= opened.top + len(opened.members):
            return opened.top, index - opened.top - 1
        return index - len(opened.members), None

    def _shown(self, top: int) -> int:
        """Where one of the list's own rows shows, once the expanded conversation's messages
        are counted."""
        opened = self._opened
        return top if opened is None or top <= opened.top else top + len(opened.members)

    @property
    def opened(self) -> Row | None:
        """The row of the conversation whose messages show, if one does."""
        return self._opened.row if self._opened is not None else None

    @property
    def busy(self) -> bool:
        """Whether a page, or the folder's size, is still being read."""
        return bool(self._loading) or (self.source is not None and not self._known)

    @property
    def cached_rows(self) -> int:
        """How many rows the page cache holds now: never more than :data:`MAX_PAGES` pages."""
        return sum(len(rows) for rows in self._pages.values())

    def show(
        self, source: Listed | None, scope: Scope, *, note: str | None = None, cursor: int = 0
    ) -> None:
        """List a folder in a scope, from its first row, or show a note in place of rows.

        Args:
            source: The folder, a unified list of folders, or a view's mail, as an Explorer
                group's messages (#163); or None for no folder.
            scope: Which of its rows.
            note: What to say while there are no rows, as when the mail can't be read.
            cursor: The row to put the cursor on once the folder is counted, as when a search
                gives back the folder it was on.
        """
        self._generation += 1
        self.workers.cancel_group(self, "list")
        self.workers.cancel_group(self, "conversation")
        self.source, self.scope = source, scope
        self._marked = isinstance(source, Unified | Matching)  # Each account's rows, marked.
        self._count = listing.Size()
        self._known = source is None
        self._pages.clear()
        self._loading.clear()
        self._opened = None
        self.cursor = 0
        self._restore = cursor
        self.selected.clear()
        self._owners.clear()
        self._highlighted = None
        self._slid = False
        self.note = note if source is None else "Loading…"
        self._resize()
        self.scroll_to(0, 0, animate=False)
        self.refresh()
        self.post_message(self.SelectionChanged(0))
        if source is None:
            self.post_message(self.Highlighted(None))
            return
        generation = self._generation
        self.run_worker(
            later(self._read_size, source, scope, generation), group="list", exit_on_error=False
        )

    async def _read_size(self, source: Listed, scope: Scope, generation: int) -> None:
        """Count the folder's rows, then let the visible pages load."""
        try:
            size = await self._data.call(
                _size,
                source,
                scope,
                self.conversations,
                wanted=lambda: generation == self._generation,
            )
        except Exception as error:  # Shown in the list, never as a traceback.
            if generation == self._generation:
                self._fail(error)
            return
        if generation != self._generation:
            return
        self._count = size
        self._known = True
        self.note = _empty(source, scope) if size.rows == 0 else None
        self._resize()
        self.refresh()
        if size.rows == 0:
            self.post_message(self.Highlighted(None))
        restore, self._restore = self._restore, 0
        if restore and size.rows:
            self.move_to(restore)
        self._want_visible()

    def show_rows(
        self,
        rows: Sequence[Row],
        *,
        note: str | None = None,
        keep: bool = False,
        opened: tuple[Row, Sequence[Row]] | None = None,
    ) -> None:
        """List rows given whole, such as a search's, in place of a folder's.

        They are kept as pages, so a search shows at most :data:`MAX_PAGES` pages.

        Args:
            rows: The rows, in order.
            note: What to say when there are none, or while they are read.
            keep: Keep the cursor on its row, and the selection, as when the same search runs
                again, but for messages the rows no longer hold (#300's review); else start
                from the first row, with nothing selected. A search run again keeps the
                messages under the cursor among its rows itself (:meth:`held`, :meth:`alone`,
                #404), and the cursor finds a conversation's row by its thread, as a reply that
                came in may have moved it; so a row that takes the cursor's place is one whose
                message left, which the reader comes to.
            opened: A conversation's row among them, with its messages, read again, to show
                below it, as when the same search runs again while they show (#289); None
                for none.
        """
        before, cursor = self.current, self.cursor
        self._slid = False
        self._generation += 1
        self.workers.cancel_group(self, "list")
        self.workers.cancel_group(self, "conversation")
        self.source = None
        self._marked = True  # A search's rows come from every account.
        self._known = True
        self._loading.clear()
        self._opened = None
        if opened is not None:
            row, members = opened
            top = next((index for index, each in enumerate(rows) if each == row), None)
            if top is not None:
                self._opened = self._open(top, row, members)
        self._count = listing.Size(len(rows), sum(row.internal_date is not None for row in rows))
        self._pages = OrderedDict(
            (number, list(rows[start : start + PAGE_ROWS]))
            for number, start in enumerate(range(0, len(rows), PAGE_ROWS))
        )
        self.note = note if not rows else None
        if keep:
            self._place_cursor(before, cursor, by_thread=True)
            listed = {key for row in rows for key in row.keys}  # A search's row's: its hits.
            self.deselect(self.selected - listed)
        else:
            self.cursor = 0
            self._highlighted = None
            self._owners.clear()
            if self.selected:
                self.selected.clear()
                self.post_message(self.SelectionChanged(0))
            self.scroll_to(0, 0, animate=False)
        self._resize()
        self.refresh()
        if not rows:
            self._highlighted = None
            self.post_message(self.Highlighted(None))
        self._announce()

    def reload(self, source: Listed | None = None) -> None:
        """Read the folder's rows again, as after another process wrote: the cursor stays on
        its message, or on the expanded conversation's row (#359), and the selection stays, but
        for messages whose rows are gone (#300's review); the rows shown stay until the new ones
        are in.

        A view's mail keeps the message under the cursor listed, though its query no longer
        matches it, as once the read mark has made it read, while it is there (#404). In a
        folder's list, or All Inboxes', where the read can't put the cursor back on its row
        though the list still holds its message, as when a new message took the expanded
        conversation's row off the pages read (#382), the row the cursor lands on slid there:
        the reader shows it, but doesn't come to it (#404). Not in a view's, where a hit the
        user didn't come to is never shown unmarked: one that slides under the cursor there, as
        its row moved off the pages read, is come to, as ever.

        Args:
            source: The folder as it is now, such as with a vault folder of its own since its
                first archive; None for the one shown.
        """
        if source is not None:
            self.source = source
        if self.source is None:
            return
        matching = isinstance(self.source, Matching)
        if matching:  # Rows chosen by the query: keep the cursor's (#404).
            self.source = replace(self.source, kept=self.held())
        self._generation += 1
        self.workers.cancel_group(self, "list")
        self.workers.cancel_group(self, "conversation")
        self._loading.clear()
        generation = self._generation
        numbers = sorted({*self._visible_pages(), self._split(self.cursor)[0] // PAGE_ROWS})
        opened = self._opened.row.thread if self._opened is not None else None
        anchor = None if matching else self._anchor()  # A folder's alone slides (#404).
        self.run_worker(
            later(self._read_again, self.source, self.scope, numbers, opened, anchor, generation),
            group="list",
            exit_on_error=False,
        )

    async def _read_again(
        self,
        source: Listed,
        scope: Scope,
        numbers: list[int],
        opened: int | None,
        anchor: tuple[int, int] | None,
        generation: int,
    ) -> None:
        """Count the folder again and read the pages in view, and the expanded conversation's
        messages, then show them at once; and deselect the messages whose rows are gone. A row
        that takes the cursor's place, where the list still holds the cursor's message but the
        read didn't find its row, slid there (#404)."""
        try:
            size, pages, members, gone, still = await self._data.call(
                _pages_again,
                source,
                scope,
                numbers,
                self.conversations,
                opened,
                sorted(self.selected),
                anchor,
                wanted=lambda: generation == self._generation,
            )
        except Exception as error:  # Shown as a notification, never as a traceback.
            if generation == self._generation:
                why = one_line(f"Can't read this folder: {error}")
                self.app.notify(why, severity="error", markup=False)
            return
        if generation != self._generation:
            return
        before, cursor = self.current, self.cursor  # As keys may have moved it meanwhile.
        moved = self._anchor() != anchor  # Then the read can't say where its message is.
        self._count = size
        self._known = True
        self._pages = OrderedDict(pages)
        self._opened = None
        if members is not None:
            top, row, shown = members
            self._opened = self._open(top, row, shown)
        self.note = _empty(source, scope) if size.rows == 0 else None
        found = self._place_cursor(before, cursor)
        self._slid = before is not None and not found and still and not moved
        self._resize()
        self.refresh()
        if size.rows == 0:
            self._highlighted = None
            self._slid = False
            self.post_message(self.Highlighted(None))
        self.deselect(gone)
        self._want_visible()
        self._announce()

    def held(self) -> tuple[tuple[int, int], ...]:
        """The messages a read of the list again keeps listed though they no longer match, as
        once the read mark has made them read, while the cursor is on them (#404): the cursor's
        row's own, a message alone or the hits a search's conversation's row stands for; and on a
        message of the expanded conversation, that message, if it is one the row stands for,
        with the conversation's row's.

        Returns:
            Each as ``(kind, id)``; none while the cursor's row isn't loaded.
        """
        opened = self._opened
        member = self._split(self.cursor)[1]
        if opened is not None and member is not None:
            row = opened.members[member]
            own = [(row.kind, row.id)] if row.matches else []
            return tuple(dict.fromkeys([*own, *_stands_for(opened.row)]))
        row = self.current
        return _stands_for(row) if row is not None else ()

    def alone(self) -> tuple[int, int] | None:
        """The message on the cursor's row when that row is one message alone, not one of the
        expanded conversation's: a search run again keeps it a row of its own, though a new
        reply would gather it into its conversation's row, so that the cursor stays on it and
        the reader keeps showing it (#404).

        Returns:
            The message, as ``(kind, id)``; None for a conversation's row, a message of the
            expanded conversation, or a row not loaded.
        """
        if self._split(self.cursor)[1] is not None:
            return None
        row = self.current
        return (row.kind, row.id) if row is not None and row.messages == 1 else None

    def _anchor(self) -> tuple[int, int] | None:
        """The cursor's own row among the list's, by its message: the expanded conversation's
        row for one of its messages, whose message the list holds though it isn't a row of its
        own; None while it isn't loaded."""
        top = self._split(self.cursor)[0]
        row = self.row_at(self._shown(top))
        return (row.kind, row.id) if row is not None else None

    def _place_cursor(self, row: Row | None, index: int, *, by_thread: bool = False) -> bool:
        """Put the cursor back on a row the pages hold now, or a message of the expanded
        conversation, else at its index, in sight.

        The expanded conversation's own row is told by its thread, not by its message: read
        again, it is a new row, and a new message may have made another one its newest, which
        is then one of the messages below it. So the cursor stays on the conversation's row, as
        read again, wherever the read found it (#359).

        Args:
            row: The cursor's row as it was, or None.
            index: Where the cursor was.
            by_thread: Tell a conversation's row by its thread too, as a search's rows, read
                whole, can (#404): a reply that came in may have made another hit its newest
                and moved it, where its old row's message is now one of its others.

        Returns:
            Whether it found the row; False when it stays at the index, on another row.
        """
        found = None
        opened = self._opened
        if row is not None and opened is not None and _same_conversation(row, opened.row):
            found = opened.top  # Where it shows too, as its messages are below it.
        elif row is not None:
            key = (row.kind, row.id)
            if opened is not None:
                found = next(
                    (
                        opened.top + 1 + offset
                        for offset, each in enumerate(opened.members)
                        if (each.kind, each.id) == key
                    ),
                    None,
                )
            if found is None:
                found = next(
                    (
                        self._shown(number * PAGE_ROWS + offset)
                        for number, rows in self._pages.items()
                        for offset, each in enumerate(rows)
                        if (each.kind, each.id) == key
                    ),
                    None,
                )
            if found is None and by_thread:
                found = next(
                    (
                        self._shown(number * PAGE_ROWS + offset)
                        for number, rows in self._pages.items()
                        for offset, each in enumerate(rows)
                        if _same_thread(each, row)
                    ),
                    None,
                )
        self.cursor = found if found is not None else max(0, min(index, self.rows - 1))
        if self.rows and self.cursor != index:
            top = self.cursor * ROW_HEIGHT
            width = max(1, self.scrollable_content_region.width)
            self.scroll_to_region(Region(0, top, width, ROW_HEIGHT), animate=False)
        return found is not None

    def _fail(self, error: Exception) -> None:
        """Say in the list why it can't show rows."""
        self._known = True
        self._count = listing.Size()
        self.note = one_line(f"Can't read this folder: {error}")
        self._resize()
        self.refresh()
        self.post_message(self.Highlighted(None))

    def _resize(self) -> None:
        """Make the scrollable height the rows' lines."""
        self.virtual_size = Size(self.scrollable_content_region.width, self.rows * ROW_HEIGHT)

    def on_resize(self) -> None:
        """Keep the width the view's, and the cursor in sight."""
        self._resize()
        self._want_visible()

    # --- Pages ----------------------------------------------------------------------------

    def row_at(self, index: int) -> Row | None:
        """The row at an index, a message of the expanded conversation included, if its page
        is loaded."""
        top, member = self._split(index)
        if member is not None and self._opened is not None:
            return self._opened.members[member]
        rows = self._pages.get(top // PAGE_ROWS)
        if rows is None:
            return None
        offset = top % PAGE_ROWS
        return rows[offset] if offset < len(rows) else None

    def show_flags(
        self, key: tuple[int, int], *, unread: bool, starred: bool | None = None
    ) -> bool:
        """Show a message as read or unread, starred or not, before the server has answered.

        The rows in the page cache, and an expanded conversation's, are replaced with rows
        that read that way, so the change shows at once; rolling it back is the same call with
        the flags the row had (#9). The next read of the folder takes the cache's own flags,
        which a write has written by then.

        Args:
            key: The message, as ``(kind, id)``.
            unread: Whether to show it as unread.
            starred: Whether to show it as starred; None to leave each row's star as it is, as
                a read mark made once the vault was free does, whose row is as old as its
                opening (#386).

        Returns:
            Whether any row changed, so the caller can tell a message the list has dropped
            since from one it still shows.
        """
        found = False
        for rows in self._pages.values():
            for index, row in enumerate(rows):
                if (row.kind, row.id) == key:
                    star = row.starred if starred is None else starred
                    rows[index] = replace(row, unread=unread, starred=star)
                    found = True
        if self._opened is not None:
            members = self._opened.members
            for index, row in enumerate(members):
                if (row.kind, row.id) == key:
                    star = row.starred if starred is None else starred
                    members[index] = replace(row, unread=unread, starred=star)
                    found = True
        if found:
            self.refresh()
        return found

    def unread_shown(self, key: tuple[int, int]) -> bool | None:
        """Say whether the list shows a message as unread, with what :meth:`show_flags` shows
        before the server has answered, as of a read mark that waits for the vault (#386).

        Args:
            key: The message, as ``(kind, id)``.

        Returns:
            Whether its row reads as unread; None when no row the list holds is the message's.
        """
        members = self._opened.members if self._opened is not None else []
        for rows in (*self._pages.values(), members):
            for row in rows:
                if (row.kind, row.id) == key:
                    return row.unread
        return None

    def _visible_pages(self) -> range:
        """The pages the view shows, with one more each way."""
        first = int(self.scroll_offset.y) // ROW_HEIGHT
        top = self._split(first)[0]
        bottom = self._split(first + max(1, self.size.height // ROW_HEIGHT) + 1)[0]
        last = max(0, (self._count.rows - 1) // PAGE_ROWS)
        return range(max(0, top // PAGE_ROWS - 1), min(last, bottom // PAGE_ROWS + 1) + 1)

    def _want_visible(self) -> None:
        """Ask for each page the view needs that isn't loaded or loading."""
        if not self._known or self._count.rows == 0:
            return
        for number in self._visible_pages():
            self._want(number)

    def _want(self, number: int) -> None:
        """Ask for a page, unless it is loaded or loading."""
        if number in self._pages:
            self._pages.move_to_end(number)
            return
        if number in self._loading or self.source is None:
            return
        self._loading.add(number)
        generation = self._generation
        self.run_worker(
            later(self._read_page, self.source, self.scope, number, generation),
            group="list",
            exit_on_error=False,
        )

    def _how(self, number: int) -> dict[str, Any]:
        """Pick how to read a page: by keyset from a neighbor, from an end, or by offset."""
        before = self._pages.get(number - 1)
        if before is not None and len(before) == PAGE_ROWS:
            return {"after": before[-1].edge}
        after = self._pages.get(number + 1)
        if after:
            return {"before": after[0].edge}
        if number == 0:
            return {}
        last = (self._count.rows - 1) // PAGE_ROWS
        if number == last:
            return {"last": self._count.rows - number * PAGE_ROWS}
        return {"offset": number * PAGE_ROWS, "size": self._count}

    async def _read_page(self, source: Listed, scope: Scope, number: int, generation: int) -> None:
        """Read a page on the data thread, keep it, and draw it."""
        how = self._how(number)
        last = how.pop("last", None)

        def wanted() -> bool:
            return generation == self._generation and number in self._visible_pages()

        grouped = self.conversations
        try:
            if last is not None:
                rows = await self._data.call(
                    _last_page, source, scope, last, grouped, wanted=wanted
                )
            else:
                rows = await self._data.call(_page, source, scope, how, grouped, wanted=wanted)
        except Exception as error:  # Shown in the list, never as a traceback.
            if generation == self._generation:
                self._loading.discard(number)
                why = one_line(f"Can't read this folder: {error}")
                self.app.notify(why, severity="error", markup=False)
            return
        finally:
            if generation == self._generation:
                self._loading.discard(number)
        if generation != self._generation:
            return
        self._keep(number, rows)

    def _keep(self, number: int, rows: Sequence[Row]) -> None:
        """Keep a page that arrived, dropping the least recently used beyond the limit."""
        self._pages[number] = list(rows)
        self._pages.move_to_end(number)
        visible = set(self._visible_pages())
        while len(self._pages) > MAX_PAGES:
            oldest = next(iter(self._pages))
            if oldest in visible and len(visible) >= MAX_PAGES:
                break
            if oldest in visible:
                self._pages.move_to_end(oldest)
                continue
            del self._pages[oldest]
        if len(rows) < PAGE_ROWS and number * PAGE_ROWS + len(rows) < self._count.rows:
            # The folder ends sooner than it was counted, as after another process synced.
            last = number * PAGE_ROWS + len(rows)
            self._count = listing.Size(last, min(self._count.dated, last))
            if self._opened is not None and self._opened.top >= last:
                self._opened = None
            self.cursor = min(self.cursor, max(0, self.rows - 1))
            self._resize()
        self.refresh()
        self._announce()

    # --- Drawing ---------------------------------------------------------------------------

    def render_line(self, y: int) -> Strip:
        """Draw one line of the view.

        Args:
            y: The line, counting from the top of the view.

        Returns:
            The line.
        """
        width = self.scrollable_content_region.width
        base = self.rich_style
        line = int(self.scroll_offset.y) + y
        index, part = divmod(line, ROW_HEIGHT)
        if self._count.rows == 0 or index >= self.rows:
            if line == 0 and self.note:
                text = fit(f" {self.note}", width)
                return Strip([Segment(text, base + self._text("muted"))], width)
            return Strip.blank(width, base)
        row = self.row_at(index)
        if row is None:
            self._want(self._split(index)[0] // PAGE_ROWS)
            dots = "·" * min(24, max(0, width - 5)) if part == 0 else ""
            text = fit(f"    {dots}", width)
            return Strip([Segment(text, base + self._text("placeholder"))], width)
        return self._draw(row, index, part, width, base)

    def _style(self, name: str) -> Style:
        """A component class's style, by its name after ``message-list--``."""
        return self.get_component_rich_style(f"message-list--{name}", partial=True)

    def _text(self, name: str) -> Style:
        """A text class's style, ``muted`` or ``placeholder``, in its color worked out against
        the list's background (#398): once for each change of the styles, such as the theme's,
        rather than for each segment. Textual restyles the component classes for a change of
        focus without calling :meth:`notify_style_update`, so neither class may have a
        ``:focus`` rule."""
        style = self._texts.get(name)
        if style is None:
            style = self._texts[name] = text_style(self, f"message-list--{name}")
        return style

    def notify_style_update(self) -> None:
        """Forget the text classes' styles worked out, as when the theme changes, so that the
        next line drawn works them out again."""
        super().notify_style_update()
        self._texts.clear()

    def _shade(self, name: str) -> tuple[Style, Style]:
        """The style of the cursor's row or a selected one, and of its muted text (#423).

        Each row is drawn on its class's own shade: its share of ``$accent`` or ``$secondary``
        laid over the list's background, as ``get_visual_style()`` gives it, with the muted
        color worked out against that shade. Read as the classes' partial styles, which drop
        the alpha, the shades came out in the full colors (#398). Textual caches each style by
        the list's focus, which the cursor's shade changes with, and clears its cache when the
        styles change, as with the theme; so they are looked up once a line, with no cache of
        their own. The focused cursor's ``$accent 30%`` is where, in both themes, the text, the
        muted text, the marks and the glyphs read on it at the owner's bars: 5:1, 4.5:1 and
        3:1.

        Args:
            name: The row's class after ``message-list--``: ``cursor`` or ``selected``.

        Returns:
            The row's style, to add to the list's, and its muted text's.
        """
        row = f"message-list--{name}"
        return (
            self.get_visual_style(row).rich_style,
            self.get_visual_style(row, "message-list--muted").rich_style,
        )

    def _tag(self, row: Row) -> str:
        """What a conversation's row says after who wrote it, such as `` (5) ▸``; for a
        search's, how many of its messages match, `` (3 of 5) ▸`` (#289); empty for a row of
        one message."""
        if row.messages < 2:
            return ""
        opened = self._opened is not None and self._opened.row is row
        held = f"{row.matching:,} of {row.messages:,}" if row.hits else f"{row.messages:,}"
        return f" ({held}) {OPEN if opened else CLOSED}"

    def _draw(self, row: Row, index: int, part: int, width: int, base: Style) -> Strip:
        """Draw one of a row's two lines: one of the list's own, or, set in, a message of the
        expanded conversation; one of a search's that doesn't match, muted (#289)."""
        chosen = self._chosen(row)
        if index == self.cursor or chosen:
            on, faint = self._shade("cursor" if index == self.cursor else "selected")
            base = base + on
        else:
            faint = self._text("muted")
        if row.matches is False:  # Told apart from the matches, which x and e take alone.
            base = base + faint
        glyphs = self.glyphs
        unread = self._style("unread") if row.unread else Style()
        muted = base + faint
        indent = " " * INDENT if self._split(index)[1] is not None else ""
        if part == 0:
            if index == self.cursor:
                mark = glyphs.cursor
            else:
                mark = glyphs.selected if chosen else " "
            star = f" {glyphs.star}" if row.starred else ""
            date = list_date(row.date, self._now(), self._tz)
            room = width - 4 - len(indent) - len(star) - 1 - DATE_WIDTH - 1
            tag = self._tag(row)
            if row.senders:
                who = ", ".join(sender(name, address) for name, address in row.senders)
            else:
                who = sender(row.from_name, row.from_address)
            segments = [
                Segment(mark, base + self._style("mark")),
                Segment(glyphs.places[row.state.place], base + self._style(_place(row))),
                Segment(glyphs.backup if row.state.backup else " ", base + self._style("backup")),
                Segment(" " + indent, base),
                Segment(fit(who, max(0, room - len(tag))), base + unread),
                Segment(tag[: max(0, room)], muted),
                Segment(star, base + self._style("star")),
                Segment(" " + date.rjust(DATE_WIDTH) + " ", muted),
            ]
        else:
            room = width - 4 - len(indent) - 3
            mark = f" {glyphs.attachment} " if row.attachment else "   "
            place = ""
            if indent and self._opened is not None and row.place != self._opened.home:
                place = f"{one_line(row.place)} · "
            place = fit(place, min(cell_len(place), max(0, room)))
            lead = [Segment("    " + indent, base)]
            if self._marked and row.account is not None:  # Under the state, its account's mark.
                color = self.account_colors.get(row.account)
                own = base + Style(color=color) if color else muted
                dot = Segment(glyphs.account, own)
                lead = [Segment(" ", base), dot, Segment("  " + indent, base)]
            segments = [
                *lead,
                Segment(place, muted),
                Segment(
                    fit(subject(row.subject), max(0, room - cell_len(place))),
                    (muted if not row.unread else base) + unread,
                ),
                Segment(mark, muted),
            ]
        return Strip(segments).crop_extend(0, width, base)

    # --- Moving and selecting ---------------------------------------------------------------

    def move(self, delta: int) -> None:
        """Move the cursor some rows down, or up for a negative number.

        Args:
            delta: How many rows.
        """
        self.move_to(self.cursor + delta)

    def move_to(self, index: int) -> None:
        """Move the cursor to a row, keeping it in sight.

        Args:
            index: The row, counting from 0; clamped to the list.
        """
        if self._count.rows == 0:
            return
        self._slid = False  # The cursor goes where it is sent: the reader comes to that row.
        self.cursor = max(0, min(index, self.rows - 1))
        top = self.cursor * ROW_HEIGHT
        self.scroll_to_region(
            Region(0, top, max(1, self.scrollable_content_region.width), ROW_HEIGHT), animate=False
        )
        self.refresh()
        self._want(self._split(self.cursor)[0] // PAGE_ROWS)
        self._want_visible()
        self._announce()

    def page(self, pages: int) -> None:
        """Move the cursor a screenful down, or up for a negative number."""
        self.move(pages * max(1, self.size.height // ROW_HEIGHT))

    def toggle_selection(self) -> None:
        """Select the cursor's row, or deselect it: a conversation's row, every message of it;
        a search's, its hits alone, and a message of it that doesn't match, none (#289)."""
        row = self.row_at(self.cursor)
        if row is None or not row.keys:
            return
        keys = set(row.keys)
        if self._chosen(row):
            self.selected -= keys
        else:
            self.selected |= keys
            self._owners.update(dict.fromkeys(keys, row.account))  # A conversation is one's.
        self.refresh()
        self.post_message(self.SelectionChanged(len(self.selected)))

    def _chosen(self, row: Row) -> bool:
        """Whether a row is selected: every message it stands for; never one that stands for
        none, as a search's message that doesn't match (#289)."""
        return bool(row.keys) and all(key in self.selected for key in row.keys)

    def account_of(self, key: tuple[int, int]) -> str | None:
        """The account of a message the list shows, as its row says: one selected, or one the
        cursor's row stands for.

        Args:
            key: The message, ``(kind, id)``.

        Returns:
            Its account's id; None when the list can't say.
        """
        if key in self.selected and self._owners.get(key) is not None:
            return self._owners[key]
        row = self.current
        return row.account if row is not None and key in row.keys else None

    # --- Conversations (#10) ------------------------------------------------------------------

    def expand_conversation(self) -> bool:
        """Show the messages of the conversation the cursor is on, below its row, in place of
        any other's; the rows above don't move.

        Returns:
            Whether the cursor is on a conversation of more than one message, of a folder or of
            a search (#289).
        """
        top, member = self._split(self.cursor)
        row = self.row_at(self.cursor) if member is None else None
        if row is None or row.messages < 2:
            return False
        if self._opened is not None and self._opened.row is row:
            return True
        generation = self._generation
        self.workers.cancel_group(self, "conversation")
        self.run_worker(
            later(self._read_members, top, row, generation),
            group="conversation",
            exit_on_error=False,
        )
        return True

    async def _read_members(self, top: int, row: Row, generation: int) -> None:
        """Read a conversation's messages on the data thread, then show them below its row: a
        search's, each saying whether it matches (#289)."""
        try:
            members = await self._data.call(
                listing.conversation_rows,
                row.members,
                row.hits,
                wanted=lambda: generation == self._generation,
            )
        except Exception as error:  # Shown as a notification, never as a traceback.
            if generation == self._generation:
                why = one_line(f"Can't read this conversation: {error}")
                self.app.notify(why, severity="error", markup=False)
            return
        if generation != self._generation or self.row_at(self._shown(top)) is not row:
            return
        before = self.current
        self._opened = self._open(top, row, members)
        self._place_cursor(before, self.cursor)
        self._resize()
        self.refresh()

    def _open(self, top: int, row: Row, members: Sequence[Row]) -> _Opened:
        """Describe an expanded conversation: its messages in the order they show, and the
        folder its row is in, which its messages there don't name."""
        own = (row.kind, row.id)
        home = next((each.place for each in members if (each.kind, each.id) == own), None)
        shown = list(reversed(members)) if self.newest_first else list(members)
        return _Opened(top, row, shown, home)

    def collapse_conversation(self) -> bool:
        """Hide the expanded conversation's messages; the cursor goes to its row if it was on
        one of them.

        Returns:
            Whether a conversation was expanded.
        """
        opened = self._opened
        if opened is None:
            return False
        on_member = self._split(self.cursor)[1] is not None
        after = self.cursor > opened.top + len(opened.members)
        self._opened = None
        if on_member:
            self.cursor = opened.top
        elif after:
            self.cursor -= len(opened.members)
        self._resize()
        self.refresh()
        self.move_to(self.cursor)
        return True

    def toggle_conversation(self) -> bool:
        """Expand the conversation the cursor is on, or collapse it.

        Returns:
            Whether there was one.
        """
        opened = self._opened
        if opened is not None and self._split(self.cursor)[0] == opened.top:
            return self.collapse_conversation()
        return self.expand_conversation()

    def deselect_all(self) -> bool:
        """Deselect every row.

        Returns:
            Whether any was selected.
        """
        if not self.selected:
            return False
        self.selected.clear()
        self._owners.clear()
        self.refresh()
        self.post_message(self.SelectionChanged(0))
        return True

    def deselect(self, keys: Collection[tuple[int, int]]) -> bool:
        """Deselect some messages, as those a removal from the vault takes, or whose rows are
        gone: a vault row's id may be given to another message once its row is gone, so a key
        left selected could stand for mail never chosen (#300's review).

        Args:
            keys: The messages, each as ``(kind, id)``.

        Returns:
            Whether any of them was selected.
        """
        dropped = self.selected & set(keys)
        if not dropped:
            return False
        self.selected -= dropped
        for key in dropped:
            self._owners.pop(key, None)
        self.refresh()
        self.post_message(self.SelectionChanged(len(self.selected)))
        return True

    @property
    def current(self) -> Row | None:
        """The cursor's row, if its page is loaded."""
        return self.row_at(self.cursor) if self._count.rows else None

    def _announce(self) -> None:
        """Say which row the cursor is on, once it is loaded and has changed: another row, or
        the same message read again with another state or flags, or the same conversation's row
        read again, whatever hits it stands for, which it says it is (#318, #404); and whether
        another row slid under the cursor as the list was read again, rather than the cursor
        came to it (#404)."""
        row = self.current
        if row is None:
            return
        before = self._highlighted
        slid, self._slid = self._slid, False
        if row != before:
            self._highlighted = row
            again = before is not None and (_same_message(row, before) or _same_thread(row, before))
            self.post_message(self.Highlighted(row, again=again, slid=slid and not again))

    def watch_scroll_y(self, old: float, new: float) -> None:
        """Ask for the pages the view scrolls to."""
        super().watch_scroll_y(old, new)
        self._want_visible()

    def on_click(self, event: Click) -> None:
        """Put the cursor on the row clicked; a click on a conversation's ``(5) ▸`` expands it
        or collapses it too."""
        self.focus()
        line = int(self.scroll_offset.y) + event.y
        self.move_to(line // ROW_HEIGHT)
        row = self.current
        if row is None or line % ROW_HEIGHT or self._split(self.cursor)[1] is not None:
            return
        star = 2 if row.starred else 0
        end = self.scrollable_content_region.width - star - 1 - DATE_WIDTH - 1
        if end - cell_len(self._tag(row)) <= event.x < end:
            self.toggle_conversation()


def _place(row: Row) -> str:
    """The component class, after ``message-list--``, of a row's state glyph."""
    return _PLACE_CLASSES[row.state.place].removeprefix("message-list--")


def _same_message(row: Row, before: Row) -> bool:
    """Whether a row is the one message another row was, as read before: both rows of one
    message, of the same kind and id (#318). A conversation's row is never, as the thread view
    keeps which of its messages it has opened itself."""
    return (
        row.messages == 1
        and before.messages == 1
        and (row.kind, row.id) == (before.kind, before.id)
    )


def _same_thread(row: Row, before: Row) -> bool:
    """Whether a row is the same conversation's row as another, as read before: both rows of more
    than one message, of one thread, whatever hits each stands for, as a search run again gives
    it once a reply has come in (#404). A list shows each conversation at one row, and no thread
    id is given twice, in any account."""
    return (
        row.messages > 1
        and before.messages > 1
        and row.thread is not None
        and row.thread == before.thread
    )


def _same_conversation(row: Row, conversation: Row) -> bool:
    """Whether a row is a conversation's own row, as read before or after a re-read: one of
    more than one message, of its thread (#359). A list that shows conversations shows each at
    one row, and no thread id is given twice, in any account; a message of the conversation,
    shown below its row, is a row of one message."""
    return row.messages > 1 and row.thread is not None and row.thread == conversation.thread


def _empty(source: Listed, scope: Scope) -> str:
    """What a folder with no rows in a scope says: for a retired account's, in Server, why."""
    if isinstance(source, Unified):
        return _EMPTY_UNIFIED[scope]
    if isinstance(source, Matching):
        return _EMPTY_MATCHING[scope]
    if source.retired and scope is Scope.SERVER:
        return RETIRED_SERVER
    return _EMPTY[scope]


def _size(cache: Any, source: Listed, scope: Scope, conversations: bool) -> listing.Size:
    """Count a folder on the data thread: :func:`mail_archive.core.listing.size`."""
    return listing.size(cache, source, scope, conversations=conversations)


def _page(
    cache: Any, source: Listed, scope: Scope, how: dict[str, Any], conversations: bool = True
) -> list[Row]:
    """Read a page on the data thread: :func:`mail_archive.core.listing.page`."""
    return listing.page(cache, source, scope, limit=PAGE_ROWS, conversations=conversations, **how)


def _last_page(
    cache: Any, source: Listed, scope: Scope, count: int, conversations: bool = True
) -> list[Row]:
    """Read the folder's last page on the data thread: :func:`listing.last_page`."""
    return listing.last_page(cache, source, scope, limit=max(1, count), conversations=conversations)


def _stands_for(row: Row) -> tuple[tuple[int, int], ...]:
    """The messages a row of the list stands for, as a read of the list again keeps them while
    the cursor is on it (#404): a search's conversation's hits, else the row's own message, as
    for a row a search keeps though it doesn't match (:attr:`Row.keys` has none then)."""
    if row.hits:
        return tuple((edge.kind, edge.id) for edge in row.hits)
    return ((row.kind, row.id),)


def _pages_again(
    cache: Any,
    source: Listed,
    scope: Scope,
    numbers: list[int],
    conversations: bool = True,
    opened: int | None = None,
    selected: Sequence[tuple[int, int]] = (),
    anchor: tuple[int, int] | None = None,
) -> tuple[
    listing.Size,
    dict[int, list[Row]],
    tuple[int, Row, list[Row]] | None,
    set[tuple[int, int]],
    bool,
]:
    """Count a folder and read some of its pages on the data thread, on one snapshot: each by
    keyset from the one before it when that one is full, else by its offset; the messages of the
    expanded conversation, by its thread, when the pages still hold its row; which selected
    messages' rows are gone; and whether the folder still holds the message of the cursor's own
    row, wherever its row is now (:func:`~mail_archive.core.listing.holds`, #404).

    Returns:
        The folder's size, the pages it still has, by number, the expanded conversation's row,
        where it is among the list's own rows, and its messages, or None; the selected
        messages whose rows are gone (:func:`_gone`); and whether the folder still holds the
        cursor's row's message, False when none is given.
    """
    pages: dict[int, list[Row]] = {}
    members = None
    with read_transaction(cache):
        size = listing.size(cache, source, scope, conversations=conversations)
        for number in numbers:
            if number * PAGE_ROWS >= size.rows:
                break
            previous = pages.get(number - 1)
            if previous is not None and len(previous) == PAGE_ROWS:
                how: dict[str, Any] = {"after": previous[-1].edge}
            elif number == 0:
                how = {}
            else:
                how = {"offset": number * PAGE_ROWS, "size": size}
            pages[number] = _page(cache, source, scope, how, conversations)
        found = [
            (number * PAGE_ROWS + offset, row)
            for number, rows in pages.items()
            for offset, row in enumerate(rows)
            if opened is not None and row.thread == opened and row.messages > 1
        ]
        if found:
            top, row = found[0]
            members = (top, row, listing.conversation_rows(cache, row.members))
        gone = _gone(cache, selected)
        seen = members is not None or any(  # Then the cursor finds its row: no need to ask.
            (row.kind, row.id) == anchor for rows in pages.values() for row in rows
        )
        still = anchor is not None and (seen or listing.holds(cache, source, scope, anchor))
    return size, pages, members, gone, still


def _gone(cache: Any, keys: Sequence[tuple[int, int]]) -> set[tuple[int, int]]:
    """Find which of some messages' rows are gone: a vault copy whose row ``vault.db`` no longer
    has, as once it is removed from the vault, and a server row no longer on the server. A
    vault row's id may be given to another message once its row is gone (#300's review).

    Args:
        cache: The header cache, with ``vault.db`` attached, in a read.
        keys: The messages, each as ``(kind, id)``.

    Returns:
        Those gone.
    """
    vault_ids = [row_id for kind, row_id in keys if kind == listing.VAULT]
    server_ids = [row_id for kind, row_id in keys if kind == listing.SERVER]
    here: set[tuple[int, int]] = set()
    if vault_ids:
        here.update(
            (listing.VAULT, row_id)
            for (row_id,) in cache.execute(
                f"SELECT id FROM {VAULT_SCHEMA}.messages "  # noqa: S608 - built from constants
                "WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(vault_ids),),
            )
        )
    if server_ids:
        here.update(
            (listing.SERVER, row_id)
            for (row_id,) in cache.execute(
                "SELECT id FROM server_messages "
                "WHERE id IN (SELECT value FROM json_each(?)) AND present = 1",
                (json.dumps(server_ids),),
            )
        )
    return set(keys) - here
