"""A message's body, with its quotes and signature folded (docs/PLAN.md §6.1).

The reader shows one; the thread view (#10) stacks one per message, and the chat view (#22)
can fold the same way: the folds come from :func:`mail_archive.core.mime.fold`. A fold shows
a line saying what it hides, such as "▸ 12 quoted lines"; a click opens or closes it, and so
does :meth:`MessageBody.toggle_folds`, which the reader's ``Enter`` and ``space`` call for
them all (D11). Each fold is a widget of its own, and so is each run of text between them,
however many paragraphs it holds (#164). The next message's body is shown in the same widgets,
by kind: a run of text in a run of text's widget and a fold in a fold's, wherever each comes in
it, so that only a body with more of a kind makes widgets, and one with fewer removes them (#315).

Every line is untrusted (D20): it is drawn through :func:`~mail_archive.core.text.safe_text`,
with its tabs as spaces, as Rich ``Text``, never as markup.
"""

from collections.abc import Sequence
from itertools import pairwise
from typing import Any

from rich.text import Text
from textual.containers import Vertical
from textual.events import Click
from textual.widgets import Static

from mail_archive.core.mime import Block, Fold
from mail_archive.core.text import safe_text

#: What a fold shows before what it hides, closed and open.
CLOSED = "▸"
OPEN = "▾"


def body_text(text: str) -> Text:
    """Make body text from mail safe to draw: :func:`safe_text`, with tabs as spaces, since a
    tab written to a terminal moves its cursor.

    Args:
        text: The text. Untrusted.

    Returns:
        It, as Rich ``Text``.
    """
    return Text(safe_text(text).expandtabs(8))


def _block_widget(block: Block, opened: bool = False) -> Static:
    """The widget that shows a block: its text, or a fold, closed unless it is to be open."""
    if block.fold is None:
        return Static(body_text(block.text), classes="text")
    return FoldView(block, opened=opened)


def _shown(blocks: Sequence[Block]) -> list[Block]:
    """The blocks a body shows a widget each for: each fold, and each run of text as one block,
    a blank line between its parts, as the space below a widget of each showed them (#164).
    :func:`~mail_archive.core.mime.fold` already makes one block of each run of text, except
    where a fold between two came to nothing, as a quote of blank lines does."""
    shown: list[Block] = []
    for block in blocks:
        if block.fold is None and shown and shown[-1].fold is None:
            shown[-1] = Block((*shown[-1].lines, "", *block.lines))
        else:
            shown.append(block)
    return shown


def _is_open(opened: Sequence[bool], number: int) -> bool:
    """Whether the fold of a number, counted from 0, is to be open: those past the end are not."""
    return number < len(opened) and opened[number]


def fold_label(block: Block) -> str:
    """Say what a fold hides, such as ``12 quoted lines`` or ``signature``."""
    if block.fold is Fold.SIGNATURE:
        return "signature"
    count = len(block.lines)
    return f"{count:,} quoted line{'' if count == 1 else 's'}"


class FoldView(Static):
    """One fold: what it hides, or, once opened, its lines too. A click opens or closes it.

    Attributes:
        block: The fold.
        opened: Whether its lines show.
    """

    DEFAULT_CSS = """
    FoldView { color: $text-muted; }
    """

    def __init__(self, block: Block, *, opened: bool = False, **options: Any) -> None:
        """Make a fold, closed unless it is to be open.

        Args:
            block: The fold, from :func:`~mail_archive.core.mime.fold`.
            opened: Whether its lines show.
            **options: Textual's widget options.
        """
        super().__init__(**options)
        self.block = block
        self.opened = opened
        self.update(self._content())

    def toggle(self, opened: bool | None = None) -> None:
        """Open or close the fold.

        Args:
            opened: Whether it is to be open; None to switch.
        """
        self.opened = not self.opened if opened is None else opened
        self.update(self._content())

    def show(self, block: Block, *, opened: bool = False) -> None:
        """Show another fold, closed unless it is to be open, as the body's next message has
        one where this is.

        Args:
            block: The fold.
            opened: Whether its lines show.
        """
        self.block = block
        self.toggle(opened)

    def _content(self) -> Text:
        """The fold's line, then its lines when it is open."""
        text = Text(f"{OPEN if self.opened else CLOSED} {fold_label(self.block)}", style="dim")
        if self.opened:
            text.append("\n")
            text.append_text(body_text(self.block.text))
        return text

    def on_click(self, event: Click) -> None:
        """Open or close the fold that was clicked."""
        event.stop()
        self.toggle()


class MessageBody(Vertical):
    """A message's body: its text, and its folds between; a widget for each run of text, and
    one for each fold (#164), which the next message's body takes by kind (#315).

    Attributes:
        blocks: What it shows.
    """

    DEFAULT_CSS = """
    MessageBody { height: auto; }
    MessageBody > Static { margin-bottom: 1; }
    """

    def __init__(
        self, blocks: Sequence[Block], *, opened: Sequence[bool] = (), **options: Any
    ) -> None:
        """Lay out a body.

        Args:
            blocks: Its blocks, from :func:`~mail_archive.core.mime.fold`.
            opened: Whether each of its folds is to be open, in order; those past the end are
                closed.
            **options: Textual's widget options.
        """
        super().__init__(**options)
        self.blocks = tuple(blocks)
        self._opened = tuple(opened)

    def compose(self) -> Any:
        """Lay out each run of text as it is, and each fold, closed unless it is to be open.

        Yields:
            A widget for each.
        """
        folds = 0
        for block in _shown(self.blocks):
            yield _block_widget(block, _is_open(self._opened, folds))
            folds += block.fold is not None

    def show(self, blocks: Sequence[Block], *, opened: Sequence[bool] = ()) -> None:
        """Show another message's blocks in the widgets of the blocks before, by kind: a run of
        text in a run of text's widget, and a fold in a fold's, wherever each comes in the
        message, each widget put where the message has its block (#315). Only the widgets of a
        kind the message has fewer of are removed, and only those of a kind it has more of are
        made, so that going from message to message, as from a reply quoted below its text to
        one quoted above it, makes and removes none where the two have as many of each kind.

        Args:
            blocks: Its blocks, from :func:`~mail_archive.core.mime.fold`.
            opened: Whether each of its folds is to be open, in order; those past the end are
                closed.
        """
        self.blocks = tuple(blocks)
        self._opened = tuple(opened)
        parts = self._parts()
        texts = iter([each for each in parts if not isinstance(each, FoldView)])
        folds = iter([each for each in parts if isinstance(each, FoldView)])
        order: list[Static] = []
        made: list[Static] = []
        number = 0  # The folds so far.
        for block in _shown(self.blocks):
            folded = block.fold is not None
            is_open = folded and _is_open(self._opened, number)
            number += folded
            widget = next(folds if folded else texts, None)
            if widget is None:
                widget = _block_widget(block, is_open)
                made.append(widget)
            elif isinstance(widget, FoldView):
                widget.show(block, opened=is_open)
            else:
                widget.update(body_text(block.text))
            order.append(widget)
        over = [*texts, *folds]  # Of a kind the message has fewer of.
        if over:
            self.remove_children(over)
        if made:
            self.mount_all(made)
        # Each widget after the one before it, moved only where it comes earlier, so that a body
        # whose kinds come in the last one's order moves none. A widget made but not mounted,
        # as while the body itself is being removed, is left out.
        children = self.children
        placed = [each for each in order if each in children]
        for before, widget in pairwise(placed):
            if children.index(widget) < children.index(before):
                self.move_child(widget, after=before)

    def _parts(self) -> list[Static]:
        """Its widgets, in order, a run of text's or a fold's each: not those being removed,
        which are no longer displayed, though they stay among its children until they are gone,
        and the next message's blocks shown before then could take them."""
        return [each for each in self.children if isinstance(each, Static) and each.display]

    @property
    def folds(self) -> list[FoldView]:
        """The folds, in order: not those being removed."""
        return [each for each in self._parts() if isinstance(each, FoldView)]

    @property
    def opened(self) -> tuple[bool, ...]:
        """Whether each fold is open, in order."""
        return tuple(fold.opened for fold in self.folds)

    def toggle_folds(self) -> bool:
        """Open every fold, or close them all once all are open.

        Returns:
            Whether there was a fold to toggle.
        """
        folds = self.folds
        opening = not all(fold.opened for fold in folds)
        for fold in folds:
            fold.toggle(opening)
        return bool(folds)
