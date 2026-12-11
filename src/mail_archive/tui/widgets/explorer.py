"""Explorer (#11): a folder's mail as a tree of groups, by date, sender or conversation
(docs/PLAN.md §6.3).

Two widgets take the place of the list's header and rows in its pane:

- :class:`ExplorerBar`, three lines: how the folder is grouped (``Browse by [Date] Sender
  Conversation``, with the date groups' detail), the breadcrumbs of the group under the cursor
  with its counts, and the keys.
- :class:`ExplorerTree`, a Line API widget like the message list: a line for each group, set in
  by its level, ``▾`` before a group whose groups show below it and ``▸`` before the rest, then
  its emails, how many are in the vault and how many are unread.

A group's messages show in the message list itself, which the app gives the folder kept to the
group (:attr:`~mail_archive.core.listing.Source.within`), so they are the List's rows, with its
state glyphs, selection and reader.

**All Inboxes and a view (#163)** are browsed the same way, through the same reads: the bar's
breadcrumbs begin with what is browsed, and in either a conversation's line names its account,
in the account's color, since two conversations of two accounts can have the same subject.

**Reading.** Every level is read on the data thread (:class:`~mail_archive.tui.data.MailData`),
a page at a time (:func:`mail_archive.core.explorer.page`, #161), each group with all its counts:
its emails, how many are in the vault and how many are unread. The next page of a level is read
as the cursor or the view comes within two screens of its last group, so a keystroke never waits
for one, and ``End`` reads the rest. :meth:`ExplorerTree.show` reads the top level and each level
down to a position, as at the start (D19), as far as that position's group; and
:meth:`ExplorerTree.reload` reads every level it shows again, as many groups of each as it had,
as after another process wrote, keeping the cursor on its group. A page lands only on a level
that still ends on the group it was read after: one a reload has left ending on another, after
a write, is read on from its own end; and ``End``, pressed while a reload reads or still reading
when one comes, goes on to the last group once it is in (#204).

Keys come from the app's key table (:mod:`mail_archive.tui.keys`); this widget binds none of its
own. Sender names, addresses and subjects are drawn through
:func:`~mail_archive.tui.text.one_line`, as plain segments, never markup (D20).
"""

from collections.abc import Callable, Sequence
from datetime import tzinfo
from functools import partial
from typing import Any

from rich.cells import cell_len
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual.events import Click
from textual.geometry import Region, Size
from textual.message import Message
from textual.scroll_view import ScrollView
from textual.strip import Strip
from textual.widget import Widget

from mail_archive.core import explorer
from mail_archive.core.explorer import Group, Mode
from mail_archive.core.listing import Listed, Matching, Scope, Unified
from mail_archive.tui.data import MailData
from mail_archive.tui.keys import KeyTable, display
from mail_archive.tui.text import fit, one_line
from mail_archive.tui.theme import UNICODE, Glyphs, color, text_style
from mail_archive.tui.widgets.body import CLOSED, OPEN

#: What each mode is called in the bar.
MODES = {Mode.DATE: "Date", Mode.SENDER: "Sender", Mode.CONVERSATION: "Conversation"}

#: How far each level is set in.
INDENT = 2

#: What an empty folder says, by scope.
_EMPTY = {
    Scope.ALL: "No mail in this folder.",
    Scope.SERVER: "Nothing on the server in this folder.",
    Scope.VAULT: "Nothing from this folder in your vault.",
}

#: What All Inboxes say with no mail in a scope (#163), as their List does.
_EMPTY_UNIFIED = {
    Scope.ALL: "No mail in any inbox.",
    Scope.SERVER: "Nothing on the server in any inbox.",
    Scope.VAULT: "Nothing from any inbox in your vault.",
}

#: What a view says when nothing it finds is in a scope (#163).
_EMPTY_MATCHING = {
    Scope.ALL: "No mail matches this view.",
    Scope.SERVER: "Nothing on the server matches this view.",
    Scope.VAULT: "Nothing in your vault matches this view.",
}


def empty_note(source: Listed, scope: Scope) -> str:
    """Say that a folder, All Inboxes or a view has no mail in a scope."""
    if isinstance(source, Unified):
        return _EMPTY_UNIFIED[scope]
    if isinstance(source, Matching):
        return _EMPTY_MATCHING[scope]
    return _EMPTY[scope]


def _unreadable(source: Listed | None, error: Exception) -> str:
    """Say why a level can't be read, safe to draw."""
    what = "the" if isinstance(source, Unified | Matching) else "this folder's"
    return one_line(f"Can't read {what} groups: {error}")


def counts_text(group: Group) -> str:
    """Say a group's counts, as its line and the breadcrumbs do: ``812 emails · 790 in vault ·
    11 unread``."""
    counts = group.counts
    emails = counts.emails
    text = f"{emails:,} {'email' if emails == 1 else 'emails'} · {counts.in_vault:,} in vault"
    if counts.unread:
        text += f" · {counts.unread:,} unread"
    return text


def label_of(group: Group) -> str:
    """Name a group for its line, safe to draw: an address with its sender's name after it."""
    label = one_line(group.label)
    name = one_line(group.name).strip()
    return f"{label}  {name}" if name else label


class ExplorerBar(Widget):
    """The three lines above Explorer's tree or a group's messages."""

    DEFAULT_CSS = """
    ExplorerBar { height: 3; padding: 0 1; text-wrap: nowrap; text-overflow: ellipsis; }
    """

    def __init__(self, *, keys: KeyTable, **options: Any) -> None:
        """Make an empty bar.

        Args:
            keys: The keys in effect, for the hints.
            **options: Textual's widget options.
        """
        super().__init__(**options)
        self.keys = keys
        self.mode = Mode.DATE
        self.days = False
        self.crumbs: list[str] = []
        self.group: Group | None = None
        self.rows = False
        self.whole = "folder"

    def show(
        self,
        mode: Mode,
        days: bool,
        crumbs: Sequence[str],
        group: Group | None,
        *,
        rows: bool = False,
        whole: str = "folder",
    ) -> None:
        """Show how the folder is grouped, and where the cursor is.

        Args:
            mode: How it is grouped.
            days: Whether date groups go down to days.
            crumbs: What it browses, as the account and the folder, All Inboxes or a view's
                name (#163), then each group down to the cursor's, safe to draw.
            group: The cursor's group, or the one whose messages show, for its counts; None for
                none.
            rows: Whether that group's messages show, in the tree's place.
            whole: What ``S`` searches, for its hint: ``folder``, ``inboxes`` or ``view``.
        """
        self.mode, self.days, self.group, self.rows = mode, days, group, rows
        self.crumbs = list(crumbs)
        self.whole = whole
        self.refresh()

    def _key(self, name: str) -> str | None:
        """An action's first key, as shown, or None when it has none."""
        keys = self.keys.keys_for(name)
        return display(keys[0]) if keys else None

    def render(self) -> Text:
        """Draw the three lines.

        Returns:
            The bar.
        """
        text = Text(no_wrap=True, overflow="ellipsis")
        text.append("Browse by ", style="dim")
        for mode, name in MODES.items():
            if mode is self.mode:
                text.append(f"[{name}]", style="bold")
            else:
                text.append(f" {name} ", style="dim")
            text.append(" ")
        if self.mode is Mode.DATE:
            text.append("   Detail ", style="dim")
            for days, name in ((False, "Month"), (True, "Day")):
                if days is self.days:
                    text.append(f"[{name}]", style="bold")
                else:
                    text.append(f" {name} ", style="dim")
                text.append(" ")
        text.append("\n")
        text.append(" › ".join(self.crumbs))
        if self.group is not None:
            text.append(f"   {counts_text(self.group)}", style=color(self, "state-vault"))
        text.append("\n")
        hints: list[tuple[str, str]] = []
        if self.rows:
            hints.append(("explorer_up", "groups"))
        else:
            hints += [("open_message", "open"), ("explorer_up", "up"), ("select", "select")]
        hints += [
            ("search", "search group"),
            ("search_folder", f"search {self.whole}"),
            ("browse_by", "browse by"),
        ]
        if self.mode is Mode.DATE:
            hints.append(("date_detail", "days" if not self.days else "months"))
        hints.append(("explorer", "List"))
        first = True
        for name, what in hints:
            key = self._key(name)
            if key is None:
                continue
            if not first:
                text.append("  ")
            first = False
            text.append(key, style="bold")
            text.append(f" {what}", style="dim")
        return text


#: The most groups of a level one read asks for while reading down to a group, which reads a
#: level's pages until it has that group: each read asks for four times as many as the last, so
#: that a group far down a big level takes a few reads, each short enough for other reads.
_MOST = 10_000


def _level(
    cache: Any,
    source: Listed,
    scope: Scope,
    mode: Mode,
    parent: tuple[str, ...],
    days: bool,
    tz: tzinfo | None,
    after: Group | None,
    limit: int | None,
) -> explorer.Page:
    """Read a page of a level's groups on the data thread:
    :func:`mail_archive.core.explorer.page`."""
    return explorer.page(
        cache, source, scope, mode, parent, after=after, limit=limit, days=days, tz=tz
    )


class ExplorerTree(ScrollView, can_focus=True, inherit_bindings=False):
    """The groups of a folder, as a tree; or of All Inboxes, or of a view's mail (#163).

    Attributes:
        source: What it browses: the folder, All Inboxes or the view's mail; or None.
        scope: Which of its rows, as the List shows them.
        mode: How they are grouped.
        days: Whether date groups go down to days.
        cursor: The line the cursor is on, counting from 0.
        selected: The selected groups, by their paths.
        note: What the tree says while it has no lines, such as while it reads.
        accounts: Each account's name, safe to draw, and color, by its id, for a conversation
            that says its account (:attr:`~mail_archive.core.explorer.Group.account`); a
            retired account's color is None, drawn muted. With one account or none, no line
            says one.
    """

    DEFAULT_CSS = """
    ExplorerTree { overflow-x: hidden; scrollbar-size-vertical: 1; background: transparent; }
    ExplorerTree > .explorer-tree--cursor { background: $accent 22%; }
    ExplorerTree:focus > .explorer-tree--cursor { background: $accent 30%; }
    ExplorerTree > .explorer-tree--selected { background: $secondary 25%; }
    ExplorerTree > .explorer-tree--mark { color: $accent; text-style: bold; }
    ExplorerTree > .explorer-tree--muted { color: $text-muted; }
    """
    COMPONENT_CLASSES = {
        "explorer-tree--cursor",
        "explorer-tree--selected",
        "explorer-tree--mark",
        "explorer-tree--muted",
    }

    class Moved(Message):
        """The cursor is on a group, or on none.

        Attributes:
            group: The group, or None when the tree has none.
        """

        def __init__(self, group: Group | None) -> None:
            """Make the message.

            Args:
                group: The group, or None.
            """
            super().__init__()
            self.group = group

    class Opened(Message):
        """A group of messages was opened, for the app to list them.

        Attributes:
            group: The group.
        """

        def __init__(self, group: Group) -> None:
            """Make the message.

            Args:
                group: The group.
            """
            super().__init__()
            self.group = group

    class SelectionChanged(Message):
        """Groups were selected or deselected.

        Attributes:
            count: How many are selected now.
        """

        def __init__(self, count: int) -> None:
            """Make the message.

            Args:
                count: How many groups are selected.
            """
            super().__init__()
            self.count = count

    def __init__(
        self,
        data: MailData,
        *,
        tz: tzinfo | None = None,
        glyphs: Glyphs = UNICODE,
        **options: Any,
    ) -> None:
        """Make an empty tree.

        Args:
            data: Where levels are read.
            tz: The zone of date groups; None for the local one (D18).
            glyphs: The glyph set.
            **options: Textual's widget options, such as ``id``.
        """
        super().__init__(**options)
        self._data = data
        self._tz = tz
        self.glyphs = glyphs
        self.accounts: dict[str, tuple[str, str | None]] = {}
        self.source: Listed | None = None
        self.scope = Scope.ALL
        self.mode = Mode.DATE
        self.days = False
        self.cursor = 0
        self.selected: set[tuple[str, ...]] = set()
        self.note: str | None = None
        self._levels: dict[tuple[str, ...], list[Group]] = {}
        self._expanded: set[tuple[str, ...]] = set()
        self._lines: list[tuple[int, Group]] = []
        self._loading: set[tuple[str, ...]] = set()
        # The levels with groups after those read, and those whose next groups are being read.
        self._more: set[tuple[str, ...]] = set()
        self._paging: set[tuple[str, ...]] = set()
        # The line of each shown level's last group, by its parent, as _relines() lays them out.
        self._ends: dict[tuple[str, ...], int] = {}
        # Whether End put the cursor on the last line, to go on to the new last line once the
        # rest of the levels there are read, unless the cursor moves first.
        self._ending = False
        # Whether a reload is reading the levels again, whose landing End then goes on from.
        self._reloading = False
        self._generation = 0
        self._announced: Group | None = None
        # The group show() put the cursor on, and whether to open it, until it is shown.
        self._pending: tuple[tuple[str, ...], bool] | None = None
        self._texts: dict[str, Style] = {}  # The text classes' styles worked out, by name.

    # --- What it shows ----------------------------------------------------------------------

    @property
    def lines(self) -> int:
        """How many lines the tree shows."""
        return len(self._lines)

    @property
    def current(self) -> Group | None:
        """The cursor's group, or None when the tree has none."""
        if not self._lines:
            return None
        return self._lines[min(self.cursor, len(self._lines) - 1)][1]

    @property
    def busy(self) -> bool:
        """Whether a level, or more of one, is still being read."""
        return self._pending is not None or bool(self._loading) or bool(self._paging)

    @property
    def chosen(self) -> list[Group]:
        """The selected groups that the tree still has, in its order."""
        found = {group.path: group for groups in self._levels.values() for group in groups}
        return [found[path] for path in sorted(self.selected) if path in found]

    def group_at(self, path: Sequence[str]) -> Group | None:
        """The group of a path, if its level is read."""
        path = tuple(path)
        for group in self._levels.get(path[:-1], ()):
            if group.path == path:
                return group
        return None

    def crumbs(self, path: Sequence[str]) -> list[str]:
        """Name each group down to one, safe to draw, as the bar's breadcrumbs do."""
        names = []
        for depth in range(1, len(path) + 1):
            group = self.group_at(path[:depth])
            names.append(one_line(group.label) if group is not None else "…")
        return names

    def show(
        self,
        source: Listed | None,
        scope: Scope,
        mode: Mode,
        days: bool,
        path: Sequence[str] = (),
        *,
        open_rows: bool = False,
    ) -> None:
        """Read a folder's groups: the top level, and each level down to a group, which the
        cursor then goes to, or to the nearest of its parents still there.

        Args:
            source: The folder, All Inboxes or a view's mail (#163); None for none.
            scope: Which of its rows.
            mode: How to group them.
            days: Whether date groups go down to days.
            path: The group to put the cursor on; empty for the first.
            open_rows: Once the cursor is on that group, open it, if it is a group of
                messages, as when Explorer was left showing its messages.
        """
        self._generation += 1
        self.workers.cancel_group(self, "explorer")
        self.source, self.scope, self.mode, self.days = source, scope, mode, days
        self._levels = {}
        self._expanded = set()
        self._lines = []
        self._loading = set()
        self._more = set()
        self._paging = set()
        self._ends = {}
        self._ending = False
        self._reloading = False
        self.cursor = 0
        if self.selected:
            self.selected.clear()
            self.post_message(self.SelectionChanged(0))
        self._announced = None
        self.note = "Loading…" if source is not None else None
        self._resize()
        self.scroll_to(0, 0, animate=False)
        self.refresh()
        if source is None:
            self._pending = None
            return
        self._pending = (tuple(path), open_rows)
        generation = self._generation
        self.run_worker(
            partial(self._read_down, tuple(path), open_rows, generation),
            group="explorer",
            exit_on_error=False,
        )

    def reload(self, source: Listed | None = None) -> None:
        """Read every level the tree shows again, as after another process wrote, as many
        groups of each as it has, and on to the cursor's group if that has moved further down:
        the cursor stays on its group, or goes to the nearest of its parents still there, and
        the lines shown stay until the new ones are in. A group being opened opens; a show()
        still reading down to its group reads again, and goes there. ``End``, pressed meanwhile
        or still reading the rest, goes on to the last group once the new lines are in, and a
        page asked for meanwhile lands only if the level still ends where it was read after
        (#204).

        Args:
            source: The folder as it is now, such as with a vault folder of its own since its
                first archive, All Inboxes as they are now, or a view's mail as of now; None for
                the one shown.
        """
        if source is not None:
            self.source = source
        if self.source is None:
            return
        self._generation += 1
        self.workers.cancel_group(self, "explorer")
        expanding = {path for path in self._loading if path not in self._levels}
        self._loading = set()
        self._paging = set()
        generation = self._generation
        if self._pending is not None:
            path, open_rows = self._pending
            self.run_worker(
                partial(self._read_down, path, open_rows, generation),
                group="explorer",
                exit_on_error=False,
            )
            return
        self._reloading = True
        current = self.current
        path = current.path if current is not None else ()
        held = {parent: len(groups) for parent, groups in self._levels.items()}
        parents = sorted({*self._levels, *expanding}, key=len)
        self.run_worker(
            partial(self._read_again, parents, expanding, path, held, generation),
            group="explorer",
            exit_on_error=False,
        )

    def _call(
        self, function: Callable[..., Any], parent: tuple[str, ...], generation: int, *args: Any
    ) -> Any:
        """Ask the data thread for one of a level's reads, unless the tree has moved on."""
        source = self.source
        return self._data.call(
            function,
            source,
            self.scope,
            self.mode,
            parent,
            self.days,
            self._tz,
            *args,
            wanted=lambda: generation == self._generation,
        )

    async def _read_level(
        self,
        parent: tuple[str, ...],
        generation: int,
        *,
        through: str | None = None,
        at_least: int = 0,
    ) -> explorer.Page:
        """Read a level's first groups: a page, or as many as asked for, and on through the
        group with a key, if the level has it, a read at a time, each of four times as many
        groups as the last, up to :data:`_MOST`.

        Args:
            parent: The level's parent group.
            generation: The tree's generation the read is for.
            through: The key of a group to read on to; None for none.
            at_least: How many groups to read at least.

        Returns:
            The groups read, and whether the level has more.
        """
        found: list[Group] = []
        after: Group | None = None
        limit = max(explorer.PAGE, at_least)
        while True:
            page = await self._call(_level, parent, generation, after, limit)
            found += page.groups
            reached = through is None or any(group.key == through for group in page.groups)
            if not page.more or reached:
                return explorer.Page(tuple(found), page.more)
            after = page.groups[-1]
            limit = min(limit * 4, _MOST)

    async def _read_down(self, path: tuple[str, ...], open_rows: bool, generation: int) -> None:
        """Read the top level and each level down to a group, then show them."""
        levels: dict[tuple[str, ...], list[Group]] = {}
        more: set[tuple[str, ...]] = set()
        try:
            for depth in range(len(path)):
                parent = path[:depth]
                if parent and not any(g.path == parent for g in levels.get(parent[:-1], ())):
                    break  # That group has gone: the cursor stops at its parent.
                page = await self._read_level(parent, generation, through=path[depth])
                levels[parent] = list(page.groups)
                if page.more:
                    more.add(parent)
            if not path:
                page = await self._read_level((), generation)
                levels[()] = list(page.groups)
                if page.more:
                    more.add(())
        except Exception as error:  # Shown in the tree, never as a traceback.
            if generation == self._generation:
                self._pending = None
                self._fail(error)
            return
        if generation != self._generation:
            return
        self._pending = None
        self._levels = levels
        self._more = more
        self._expanded = {parent for parent in levels if parent}
        self._relines()
        self._place(path)
        self.note = None if self._lines else self._empty()
        self._resize()
        self.refresh()
        self._announce(force=True)
        current = self.current
        if open_rows and current is not None and current.path == path and current.leaf:
            self.post_message(self.Opened(current))
        self._read_ahead()

    async def _read_again(
        self,
        parents: list[tuple[str, ...]],
        expanding: set[tuple[str, ...]],
        path: tuple[str, ...],
        held: dict[tuple[str, ...], int],
        generation: int,
    ) -> None:
        """Read some levels again, as many groups of each as were held, then show them, those
        being opened open too, the cursor on its group, or on the last while ``End`` goes
        there."""
        levels: dict[tuple[str, ...], list[Group]] = {}
        more: set[tuple[str, ...]] = set()
        try:
            for parent in parents or [()]:
                if parent and not any(g.path == parent for g in levels.get(parent[:-1], ())):
                    continue  # That group has gone, and its groups with it.
                on = len(parent) < len(path) and path[: len(parent)] == parent
                page = await self._read_level(
                    parent,
                    generation,
                    through=path[len(parent)] if on else None,
                    at_least=held.get(parent, 0),
                )
                levels[parent] = list(page.groups)
                if page.more:
                    more.add(parent)
        except Exception as error:  # Shown as a notification, never as a traceback.
            if generation == self._generation:
                self._reloading = False
                why = _unreadable(self.source, error)
                self.app.notify(why, severity="error", markup=False)
                if self._ending:  # End goes on from the levels shown.
                    self._end()
            return
        if generation != self._generation:
            return
        self._reloading = False
        self._levels = levels
        self._more = more
        self._expanded = {parent for parent in self._expanded | expanding if parent in levels}
        found = {group.path for groups in levels.values() for group in groups}
        if self.selected - found:
            self.selected &= found
            self.post_message(self.SelectionChanged(len(self.selected)))
        self._relines()
        self._place(path)
        self.note = None if self._lines else self._empty()
        self._resize()
        self.refresh()
        self._announce(force=True)
        if self._ending:  # End, pressed before these levels were in, goes on from them.
            self._end()
        else:
            self._read_ahead()

    async def _read_children(self, path: tuple[str, ...], generation: int) -> None:
        """Read a group's groups, a page of them, then show them below it."""
        try:
            page = await self._read_level(path, generation)
        except Exception as error:  # Shown as a notification, never as a traceback.
            if generation == self._generation:
                self._loading.discard(path)
                why = one_line(f"Can't read this group: {error}")
                self.app.notify(why, severity="error", markup=False)
            return
        if generation != self._generation:
            return
        self._loading.discard(path)
        self._levels[path] = list(page.groups)
        if page.more:
            self._more.add(path)
        self._expanded.add(path)
        current = self.current
        self._relines()
        self._place(current.path if current is not None else path)
        self._resize()
        self.refresh()
        self._read_ahead()

    def _read_ahead(self) -> None:
        """Read the next page of each level shown whose last line is within a screen below the
        view or the cursor, unless one is being read."""
        if self._pending is not None or not self._more:
            return
        height = max(1, self.size.height)
        reach = max(self.cursor, int(self.scroll_offset.y) + height) + height
        for parent in sorted(self._more - self._paging, key=len):
            end = self._ends.get(parent)
            if end is not None and end <= reach:
                self._read_more_of(parent)

    def _read_more_of(self, parent: tuple[str, ...], *, rest: bool = False) -> None:
        """Read the next page of a level, or the rest of it, on the data thread."""
        self._paging.add(parent)
        self.run_worker(
            partial(self._read_more, parent, rest, self._generation),
            group="explorer",
            exit_on_error=False,
        )

    async def _read_more(self, parent: tuple[str, ...], rest: bool, generation: int) -> None:
        """Read a level's next page, or the rest of it, after the groups it has, and show them
        after those, the cursor staying on its group; unless the level no longer ends on the
        group the page was read after, and then read on from its new end (#204)."""
        groups = self._levels.get(parent, [])
        after = groups[-1] if groups else None
        try:
            page = await self._call(
                _level, parent, generation, after, None if rest else explorer.PAGE
            )
        except Exception as error:  # Shown as a notification, never as a traceback.
            if generation == self._generation:
                self._paging.discard(parent)
                self._more.discard(parent)  # Not tried again on each key; a reload tries.
                self._ending = False
                why = _unreadable(self.source, error)
                self.app.notify(why, severity="error", markup=False)
            return
        if generation != self._generation:
            return
        self._paging.discard(parent)
        level = self._levels.get(parent)
        # A reload may have read the level again meanwhile and, after a write, left it ending
        # on another group: the page doesn't follow on from that one, so it is dropped, and
        # the next is read from the level's own end, as for a level just read.
        if level and level[-1] == after:
            self._levels[parent] = [*level, *page.groups]
            if not page.more:
                self._more.discard(parent)
            current = self.current
            self._relines()
            if current is not None and self.current != current:  # Lines came before the cursor.
                self._place(current.path)
            self._resize()
            self.refresh()
        if self._ending:
            self._end()
        else:
            self._read_ahead()

    def _fail(self, error: Exception) -> None:
        """Say in the tree why it can't show groups."""
        self.note = _unreadable(self.source, error)
        self._lines = []
        self._resize()
        self.refresh()
        self._announce(force=True)

    def _relines(self) -> None:
        """Lay the groups out as lines: each level, with the groups of each expanded group below
        it, set in; and note the last line of each level shown, its groups' groups included,
        after which its next page goes."""
        lines: list[tuple[int, Group]] = []
        ends: dict[tuple[str, ...], int] = {}

        def add(parent: tuple[str, ...], depth: int) -> None:
            for group in self._levels.get(parent, []):
                lines.append((depth, group))
                if group.path in self._expanded:
                    add(group.path, depth + 1)
            if self._levels.get(parent):
                ends[parent] = len(lines) - 1

        add((), 0)
        self._lines = lines
        self._ends = ends

    def _place(self, path: Sequence[str]) -> None:
        """Put the cursor on a group's line, or the nearest of its parents', else the first."""
        path = tuple(path)
        index = {group.path: number for number, (_, group) in enumerate(self._lines)}
        for depth in range(len(path), 0, -1):
            if path[:depth] in index:
                self.cursor = index[path[:depth]]
                break
        else:
            self.cursor = 0
        self._scroll_to_cursor()

    def _resize(self) -> None:
        """Make the scrollable height the lines'."""
        self.virtual_size = Size(self.scrollable_content_region.width, max(1, len(self._lines)))

    def on_resize(self) -> None:
        """Keep the width the view's, and the cursor in sight; a taller view may want the next
        page."""
        self._resize()
        self._read_ahead()

    def watch_scroll_y(self, old: float, new: float) -> None:
        """Ask for the next pages that the view scrolls towards."""
        super().watch_scroll_y(old, new)
        self._read_ahead()

    def _scroll_to_cursor(self) -> None:
        """Keep the cursor's line in sight."""
        if self._lines:
            width = max(1, self.scrollable_content_region.width)
            self.scroll_to_region(Region(0, self.cursor, width, 1), animate=False)

    # --- Moving, opening and selecting ---------------------------------------------------------

    def move(self, delta: int) -> None:
        """Move the cursor some lines down, or up for a negative number.

        Args:
            delta: How many lines.
        """
        self.move_to(self.cursor + delta)

    def move_to(self, index: int) -> None:
        """Move the cursor to a line, keeping it in sight.

        Args:
            index: The line, counting from 0; clamped to the tree.
        """
        self._ending = False
        if not self._lines:
            return
        self.cursor = max(0, min(index, len(self._lines) - 1))
        self._scroll_to_cursor()
        self.refresh()
        self._announce()
        self._read_ahead()

    def page(self, pages: int) -> None:
        """Move the cursor a screenful down, or up for a negative number."""
        self.move(pages * max(1, self.size.height))

    def move_to_end(self) -> None:
        """Move the cursor to the last group: to the last line at once, then, as the rest of
        each level that ends there is read, to the new last line, unless it moves first."""
        self.move_to(len(self._lines) - 1)
        self._ending = True
        self._end()

    def _end(self) -> None:
        """Go on to the last line, reading the rest of the outermost level there that has more
        groups; done once none has, and no reload is reading the levels again, whose landing
        goes on from the levels it read."""
        if not self._lines:
            self._ending = False
            return
        self.cursor = len(self._lines) - 1
        self._scroll_to_cursor()
        self.refresh()
        self._announce()
        last = self._lines[-1][1].path
        for depth in range(len(last)):
            parent = last[:depth]
            if parent in self._more:
                if parent not in self._paging:
                    self._read_more_of(parent, rest=True)
                return  # Its rest's landing goes on, as a page being read does once in.
        if not self._reloading:
            self._ending = False

    def open(self) -> bool:
        """Open the cursor's group: a group of messages, for the app to list; else show its
        groups below it, or hide them.

        Returns:
            Whether there was a group.
        """
        group = self.current
        if group is None:
            return False
        if group.leaf:
            self.post_message(self.Opened(group))
        elif group.path in self._expanded:
            self.collapse()
        else:
            self.expand()
        return True

    def expand(self) -> bool:
        """Show the cursor's group's groups below it, reading them first if need be.

        Returns:
            Whether it has groups to show.
        """
        group = self.current
        if group is None or group.leaf:
            return False
        self._ending = False
        path = group.path
        if path in self._expanded or path in self._loading:
            return True
        if path in self._levels:
            self._expanded.add(path)
            self._relines()
            self._place(path)
            self._resize()
            self.refresh()
            self._read_ahead()
            return True
        self._loading.add(path)
        self.run_worker(
            partial(self._read_children, path, self._generation),
            group="explorer",
            exit_on_error=False,
        )
        return True

    def collapse(self) -> bool:
        """Hide the cursor's group's groups; for a group that shows none, go to its parent.

        Returns:
            Whether anything changed.
        """
        group = self.current
        if group is None:
            return False
        if group.path in self._expanded:
            self._fold(group.path)
            return True
        return self.up()

    def up(self) -> bool:
        """Go up a level: to the cursor's group's parent, which then hides its groups.

        Returns:
            Whether there was a level to go up to.
        """
        group = self.current
        if group is None or len(group.path) < 2:
            return False
        self._fold(group.path[:-1])
        return True

    def _fold(self, path: tuple[str, ...]) -> None:
        """Hide a group's groups, and theirs, with the cursor on it."""
        self._ending = False
        self._expanded = {each for each in self._expanded if each[: len(path)] != path}
        self._relines()
        self._place(path)
        self._resize()
        self.refresh()
        self._announce()
        self._read_ahead()

    def go_to(self, path: Sequence[str]) -> None:
        """Put the cursor on a group whose line shows, or the nearest of its parents'."""
        self._ending = False
        self._place(path)
        self.refresh()
        self._announce()
        self._read_ahead()

    def toggle_selection(self) -> None:
        """Select the cursor's group, for actions such as ``e``, or deselect it."""
        group = self.current
        if group is None:
            return
        self.selected ^= {group.path}
        self.refresh()
        self.post_message(self.SelectionChanged(len(self.selected)))

    def deselect_all(self) -> bool:
        """Deselect every group.

        Returns:
            Whether any was selected.
        """
        if not self.selected:
            return False
        self.selected.clear()
        self.refresh()
        self.post_message(self.SelectionChanged(0))
        return True

    def _announce(self, *, force: bool = False) -> None:
        """Say which group the cursor is on, once it has changed, or its counts have."""
        group = self.current
        if force or group != self._announced:
            self._announced = group
            self.post_message(self.Moved(group))

    def on_click(self, event: Click) -> None:
        """Put the cursor on the line clicked; a click on its ``▸`` or ``▾`` opens it."""
        self.focus()
        line = int(self.scroll_offset.y) + event.y
        self.move_to(line)
        if 0 <= line < len(self._lines):
            depth, _ = self._lines[line]
            if 1 + depth * INDENT <= event.x <= 2 + depth * INDENT:
                self.open()

    # --- Drawing ------------------------------------------------------------------------------

    def _style(self, name: str) -> Style:
        """A component class's style, by its name after ``explorer-tree--``."""
        return self.get_component_rich_style(f"explorer-tree--{name}", partial=True)

    def _text(self, name: str) -> Style:
        """A text class's style, ``muted``, in its color worked out against the tree's background
        (#398): once for each change of the styles, such as the theme's, rather than for each
        segment. Textual restyles the component classes for a change of focus without calling
        :meth:`notify_style_update`, so the class may have no ``:focus`` rule."""
        style = self._texts.get(name)
        if style is None:
            style = self._texts[name] = text_style(self, f"explorer-tree--{name}")
        return style

    def notify_style_update(self) -> None:
        """Forget the text classes' styles worked out, as when the theme changes, so that the
        next line drawn works them out again."""
        super().notify_style_update()
        self._texts.clear()

    def _shade(self, name: str) -> tuple[Style, Style]:
        """The style of the cursor's line or a selected one, and of its muted text (#423).

        Each line is drawn on its class's own shade, laid over the tree's background, with the
        muted color worked out against that shade, as ``get_visual_style()`` gives them, and
        as the message list draws its rows (``MessageList._shade()`` says why, and why there
        is no cache of their own).

        Args:
            name: The line's class after ``explorer-tree--``: ``cursor`` or ``selected``.

        Returns:
            The line's style, to add to the tree's, and its muted text's.
        """
        row = f"explorer-tree--{name}"
        return (
            self.get_visual_style(row).rich_style,
            self.get_visual_style(row, "explorer-tree--muted").rich_style,
        )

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
        if not self._lines:
            if line == 0 and self.note:
                text = fit(f" {self.note}", width)
                return Strip([Segment(text, base + self._text("muted"))]).crop_extend(
                    0, width, base
                )
            return Strip.blank(width, base)
        if line >= len(self._lines):
            return Strip.blank(width, base)
        depth, group = self._lines[line]
        chosen = group.path in self.selected
        if line == self.cursor or chosen:
            on, faint = self._shade("cursor" if line == self.cursor else "selected")
            base = base + on
        else:
            faint = self._text("muted")
        if line == self.cursor:
            mark = self.glyphs.cursor
        else:
            mark = self.glyphs.selected if chosen else " "
        fold = OPEN if group.path in self._expanded else CLOSED
        if group.path in self._loading and group.path not in self._expanded:
            fold = "…"
        counts = counts_text(group)
        lead = f"{' ' * (depth * INDENT)}{fold} "
        room = width - 1 - cell_len(lead) - 2 - cell_len(counts)
        owner = self._owner(group)
        tag, tag_style = "", base
        if owner is not None:  # In a column of its own, before the counts.
            name, shade = owner
            longest = max(cell_len(each) for each, _ in self.accounts.values())
            tag = fit(f"  {name}", min(longest + 2, max(0, room // 3)))
            tag_style = base + (Style(color=shade) if shade else faint)
        label = fit(label_of(group), max(0, room - cell_len(tag)))
        used = cell_len(lead) + cell_len(label) + cell_len(tag) + cell_len(counts)
        gap = max(1, width - 1 - used)
        segments = [
            Segment(mark, base + self._style("mark")),
            Segment(lead, base + faint),
            Segment(label, base),
            Segment(tag, tag_style),
            Segment(" " * gap, base),
            Segment(counts, base + faint),
        ]
        return Strip(segments).crop_extend(0, width, base)

    def _owner(self, group: Group) -> tuple[str, str | None] | None:
        """The name, safe to draw, and color of the account a group's line says: a
        conversation's, in what spans accounts (#163), when more than one is listed."""
        if group.account is None or len(self.accounts) < 2:
            return None
        return self.accounts.get(group.account, (one_line(group.account), None))

    def _empty(self) -> str:
        """What the tree says with no groups in its scope."""
        return empty_note(self.source, self.scope) if self.source is not None else ""
