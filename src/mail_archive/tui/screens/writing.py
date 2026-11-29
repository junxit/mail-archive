"""The questions before mail changes on the server (#9): the folder picker (``m``) and the
confirmation of a plain delete (``#``).

:class:`ChooseFolder` lists the account's folders that can hold mail, the one the message is in
left out, and narrows the list as you type. ``Enter`` picks the highlighted folder, ``Esc``
picks none.

:class:`ConfirmDelete` is a :class:`~mail_archive.tui.screens.Confirmation`, so ``Enter`` says
yes only once what it shows can have been read. It names the message, says which Trash folder
it goes to, and says whether the vault has a copy: a plain delete needs none, and the
confirmation has to say so (D9, invariant 1,
:data:`~mail_archive.core.writes.NOT_IN_VAULT`).

Every string from mail or a server is drawn through ``one_line()`` as Rich ``Text``, never as
markup (D20).
"""

from collections.abc import Sequence
from typing import Any

from rich.text import Text
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from mail_archive.core.listing import Folder, Row
from mail_archive.core.writes import MoveFolder
from mail_archive.tui.screens import Confirmation
from mail_archive.tui.text import mailbox, one_line, subject
from mail_archive.tui.writing import as_target

_CSS = """
{name} {{ align: center middle; }}
{name} > {box} {{
    width: 80; max-width: 100%; height: auto; max-height: 90%;
    border: round {border}; background: $surface; padding: 0 1;
}}
{name} .write-question {{ text-style: bold; margin-bottom: 1; }}
{name} .write-message {{ margin-bottom: 1; }}
{name} .write-warning {{ color: $error; text-style: bold; margin-bottom: 1; }}
{name} .write-keys {{ margin-top: 1; }}
"""


def _message(row: Row) -> Text:
    """The message: its subject, then who it is from.

    Args:
        row: The message, as the list showed it.

    Returns:
        The lines, as Rich text.
    """
    text = Text(subject(row.subject), style="bold")
    who = mailbox(row.from_name, row.from_address)
    if who:
        text.append(f"\nfrom {who}")
    return text


def choosable(folders: Sequence[Folder], *, here: str | None) -> list[Folder]:
    """The folders a move can go to: those that hold mail, without the one it is in.

    Args:
        folders: The account's folders, as the sidebar lists them.
        here: The folder the message is in, which a move can't go to.

    Returns:
        Them, in the sidebar's order.
    """
    return [folder for folder in folders if folder.source is not None and folder.name != here]


class ChooseFolder(Confirmation[MoveFolder | None]):
    """Pick the folder a move goes to, narrowing the list as you type.

    Attributes:
        folders: The folders to choose from, at least one.
        shown: Those the typed text narrows the list to.
    """

    DEFAULT_CSS = _CSS.format(name="ChooseFolder", box="VerticalScroll", border="$accent")

    BINDINGS = [
        Binding("escape", "close", "Cancel", show=False),
        Binding("down", "step(1)", "Next", show=False),
        Binding("up", "step(-1)", "Previous", show=False),
    ]

    def __init__(self, row: Row, folders: Sequence[Folder], **options: Any) -> None:
        """Make the picker.

        Args:
            row: The message to move.
            folders: The folders to choose from, at least one.
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.row = row
        self.folders = tuple(folders)
        self.shown = tuple(folders)

    def compose(self) -> Any:
        """Lay out the message, the filter, the folders, and the keys.

        Yields:
            The box.
        """
        with VerticalScroll() as box:
            box.border_title = "Move to"
            yield Static(_message(self.row), classes="write-message")
            yield Input(placeholder="Type to narrow the list", id="move-filter")
            yield OptionList(*self._options(), id="move-folders")
            yield Static(Text("enter move · esc cancel", style="dim"), classes="write-keys")

    def _options(self) -> list[Option]:
        """The folders as the list shows them: the name, with its SPECIAL-USE where it has one.

        Returns:
            One option per folder shown.
        """
        options = []
        for folder in self.shown:
            text = Text(one_line(folder.name))
            if folder.special_use:
                text.append(f" · {one_line(folder.special_use)}", style="dim")
            options.append(Option(text))
        return options

    def on_mount(self) -> None:
        """Focus the filter, with the first folder highlighted, so Enter picks it."""
        self.query_one(OptionList).highlighted = 0 if self.shown else None
        self.query_one(Input).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        """Narrow the list to the folders whose names hold the text typed, ignoring case."""
        event.stop()
        wanted = event.value.strip().casefold()
        self.shown = tuple(folder for folder in self.folders if wanted in folder.name.casefold())
        folders = self.query_one(OptionList)
        folders.clear_options()
        folders.add_options(self._options())
        folders.highlighted = 0 if self.shown else None
        self.ask_again()  # The list changed under the cursor.

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Move to the highlighted folder, unless Enter came before the list could be read."""
        event.stop()
        self._choose()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Move to the folder clicked or chosen with Enter in the list."""
        event.stop()
        self._choose(event.option_index)

    def action_step(self, delta: int) -> None:
        """Move the highlight down or up, so the arrows work while the filter has the focus.

        Args:
            delta: 1 for the next folder, -1 for the one before.
        """
        folders = self.query_one(OptionList)
        if not self.shown:
            return
        at = 0 if folders.highlighted is None else folders.highlighted + delta
        folders.highlighted = max(0, min(len(self.shown) - 1, at))

    def _choose(self, index: int | None = None) -> None:
        """Pick a folder, or the highlighted one, once the list can have been read.

        Args:
            index: The folder's place in :attr:`shown`, or None for the highlighted one.
        """
        if index is None:
            index = self.query_one(OptionList).highlighted
        if index is None or not 0 <= index < len(self.shown):
            self.app.bell()
            return
        if self.ready():
            self.dismiss(as_target(self.shown[index]))

    def action_close(self) -> None:
        """Close the picker, moving nothing."""
        self.dismiss(None)


class ConfirmDelete(Confirmation[bool]):
    """The question before a plain delete: ``Enter`` deletes, ``Esc`` keeps it.

    Attributes:
        row: The message.
        trash: The Trash folder it goes to.
        warning: What it says about the vault (D9).
    """

    DEFAULT_CSS = _CSS.format(name="ConfirmDelete", box="Vertical", border="$error")

    BINDINGS = [
        Binding("escape", "cancel", "Keep it", show=False),
        Binding("q", "cancel", "Keep it", show=False),
        Binding("enter", "delete", "Delete", show=False),
    ]

    def __init__(self, row: Row, trash: MoveFolder, warning: str, **options: Any) -> None:
        """Make the question.

        Args:
            row: The message to delete.
            trash: The Trash folder it goes to.
            warning: What to say about the vault, from
                :func:`~mail_archive.core.writes.delete_warning`.
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.row = row
        self.trash = trash
        self.warning = warning

    def compose(self) -> Any:
        """Lay out the question, the message, what happens to it, and the keys.

        Yields:
            The box.
        """
        with Vertical() as box:
            box.border_title = "Delete"
            yield Static(Text("Delete this message?"), classes="write-question")
            yield Static(_message(self.row), classes="write-message")
            yield Static(Text(one_line(self.warning)), classes="write-warning")
            yield Static(self._what_happens())
            yield Static(Text("enter delete · esc keep it", style="dim"), classes="write-keys")

    def _what_happens(self) -> Text:
        """Where it goes, what is written down, and that it isn't expunged.

        Returns:
            The lines, as Rich text.
        """
        return Text(
            "\n".join(
                (
                    f"It moves to {one_line(self.trash.name)}, which the server empties in its "
                    "own time; nothing is expunged.",
                    "The delete is written down in your vault's deleted-mail bin, with the UID "
                    "it got in Trash, and u undoes it.",
                )
            )
        )

    def action_delete(self) -> None:
        """Say yes, unless the box has only just been drawn, when Enter was typed, or held,
        before what it says could be read."""
        if self.ready():
            self.dismiss(True)

    def action_cancel(self) -> None:
        """Say no."""
        self.dismiss(False)
