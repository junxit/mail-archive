"""A message's body, with its quotes and signature folded (docs/PLAN.md §6.1).

The reader shows one; the thread view (#10) stacks one per message, and the chat view (#22)
can fold the same way: the folds come from :func:`mail_archive.core.mime.fold`. A fold shows
a line saying what it hides, such as "▸ 12 quoted lines"; a click opens or closes it, and so
does :meth:`MessageBody.toggle_folds`, which the reader's ``Enter`` and ``space`` call for
them all (D11). Each fold is a widget of its own, and so is each run of text between them,
however many paragraphs it holds (#164).

Every line is untrusted (D20): it is drawn through :func:`~mail_archive.core.text.safe_text`,
with its tabs as spaces, as Rich ``Text``, never as markup.
"""

from collections.abc import Sequence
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
    one for each fold (#164).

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
        """Show another message's blocks. The widgets of the blocks before are kept where the
        next has the same kind of block, a run of text or a fold, so that going from message to
        message doesn't make and remove widgets each time.

        Args:
            blocks: Its blocks, from :func:`~mail_archive.core.mime.fold`.
            opened: Whether each of its folds is to be open, in order; those past the end are
                closed.
        """
        self.blocks = tuple(blocks)
        self._opened = tuple(opened)
        shown = _shown(self.blocks)
        children = list(self.children)
        kept = folds = 0
        for child, block in zip(children, shown, strict=False):
            if isinstance(child, FoldView) != (block.fold is not None):
                break
            if isinstance(child, FoldView):
                child.show(block, opened=_is_open(self._opened, folds))
                folds += 1
            elif isinstance(child, Static):
                child.update(body_text(block.text))
            kept += 1
        if len(children) > kept:
            self.remove_children(children[kept:])
        made = []
        for block in shown[kept:]:
            made.append(_block_widget(block, _is_open(self._opened, folds)))
            folds += block.fold is not None
        if made:
            self.mount_all(made)

    @property
    def folds(self) -> list[FoldView]:
        """The folds, in order."""
        return list(self.query(FoldView))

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
