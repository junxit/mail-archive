"""A message's body, with its quotes and signature folded (docs/PLAN.md §6.1).

The reader shows one; the thread view (#10) stacks one per message, and the chat view (#22)
can fold the same way: the folds come from :func:`mail_archive.core.mime.fold`. A fold shows
a line saying what it hides, such as "▸ 12 quoted lines"; a click opens or closes it, and so
does :meth:`MessageBody.toggle_folds`, which the reader's ``Enter`` and ``space`` call for
them all (D11).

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

    def __init__(self, block: Block, **options: Any) -> None:
        """Make a fold, closed.

        Args:
            block: The fold, from :func:`~mail_archive.core.mime.fold`.
            **options: Textual's widget options.
        """
        super().__init__(**options)
        self.block = block
        self.opened = False
        self.update(self._content())

    def toggle(self, opened: bool | None = None) -> None:
        """Open or close the fold.

        Args:
            opened: Whether it is to be open; None to switch.
        """
        self.opened = not self.opened if opened is None else opened
        self.update(self._content())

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
    """A message's body: its text, and its folds between.

    Attributes:
        blocks: What it shows.
    """

    DEFAULT_CSS = """
    MessageBody { height: auto; }
    MessageBody > Static { margin-bottom: 1; }
    """

    def __init__(self, blocks: Sequence[Block], **options: Any) -> None:
        """Lay out a body.

        Args:
            blocks: Its blocks, from :func:`~mail_archive.core.mime.fold`.
            **options: Textual's widget options.
        """
        super().__init__(**options)
        self.blocks = tuple(blocks)

    def compose(self) -> Any:
        """Lay out each block: text as it is, a fold closed.

        Yields:
            A widget per block.
        """
        for block in self.blocks:
            if block.fold is None:
                yield Static(body_text(block.text), classes="text")
            else:
                yield FoldView(block)

    @property
    def folds(self) -> list[FoldView]:
        """The folds, in order."""
        return list(self.query(FoldView))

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
