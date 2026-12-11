"""Exporting (``X``, #17): an MBOX file or ``.eml`` files, then where, ``~/Downloads`` by default.

Nothing is written until the user confirms a path with ``Enter``, which the dialog, a
:class:`~mail_archive.tui.screens.Confirmation`, ignores until the path has been drawn, then for
:data:`~mail_archive.tui.screens.CONFIRM_DELAY`, so a key typed ahead or held never exports to a
path unseen. The export never replaces a file (:mod:`mail_archive.core.exchange`): an MBOX path
that is taken is refused, and a taken ``.eml`` name gets a number. The path typed must be a full
one, ``~/`` included, without ``..`` in it. The dialog reads nothing from the disk; the export
runs as a job on a thread worker (D6).

What it names, a folder's or a view's name, comes from a server or the vault: it is drawn
through :func:`~mail_archive.tui.text.one_line` as Rich ``Text`` (D20), and the file name it
suggests is made safe by :func:`~mail_archive.core.exchange.file_stem`.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rich.text import Text
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.widgets import Input, RadioButton, RadioSet, Static

from mail_archive.core.exchange import Format, file_stem
from mail_archive.tui.screens import Confirmation
from mail_archive.tui.screens.attachments import shown_path
from mail_archive.tui.text import one_line

#: What a file is called when what is exported has no name that can make one.
DEFAULT_NAME = "export"


@dataclass(frozen=True, slots=True)
class ExportChoice:
    """What the dialog was told.

    Attributes:
        written_as: An MBOX file or ``.eml`` files.
        destination: The new MBOX file, or the directory for the ``.eml`` files.
    """

    written_as: Format
    destination: Path


def checked_path(typed: str) -> Path | str:
    """Read a path typed in the dialog, without the disk.

    Args:
        typed: What was typed.

    Returns:
        The path, or why it can't be used, for the user.
    """
    text = typed.strip()
    if not text:
        return "Give a path to export to."
    if "\0" in text:
        return "Give a path without a NUL in it."
    try:
        path = Path(text).expanduser()
    except RuntimeError:  # "~name" for a user that isn't there.
        home = text.split("/", 1)[0]
        return f"{home} names no home directory here; write ~/ for yours."
    if not path.is_absolute():
        return "Give a full path, such as ~/Downloads/inbox.mbox."
    if ".." in path.parts:
        return "Give the path without .. in it."
    return path


class ExportScreen(Confirmation[ExportChoice | None]):
    """Choose an MBOX file or ``.eml`` files, then the path to export to.

    Attributes:
        label: What is exported, such as ``INBOX · Work`` or ``3 chosen messages``.
        directory: Where the suggested path is: ``~/Downloads``, else the home directory.
        stem: The suggested file's name, less ``.mbox``.
    """

    DEFAULT_CSS = """
    ExportScreen { align: center middle; }
    ExportScreen > VerticalScroll {
        width: 100; max-width: 100%; height: auto; max-height: 90%;
        border: round $accent; background: $surface; padding: 0 1;
    }
    ExportScreen RadioSet { width: 1fr; background: transparent; }
    ExportScreen #export-error { color: $error; }
    """

    BINDINGS = [
        Binding("escape", "close", "Cancel", show=False),
        # Within the dialog: the app's own tab steps between its panes.
        Binding("tab", "focus_next", "Next", show=False),
        Binding("shift+tab", "focus_previous", "Previous", show=False),
    ]

    def __init__(self, label: str, name: str, directory: Path, **options: Any) -> None:
        """Make the dialog.

        Args:
            label: What is exported, as the notes call it.
            name: The folder's or the view's name, which names the file it suggests.
            directory: Where the suggested path is.
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.label = label
        self.directory = directory
        self.stem = file_stem(name) or DEFAULT_NAME

    def compose(self) -> Any:
        """Lay out what is exported, the choice of format, the path, and the keys.

        Yields:
            The box.
        """
        with VerticalScroll() as box:
            box.border_title = "Export from your vault"
            yield Static(Text(one_line(self.label)), id="export-what")
            yield Static(Text("As:", style="bold"))
            with RadioSet(id="export-as"):
                yield RadioButton(
                    "one MBOX file, for Thunderbird or Apple Mail", True, id="as-mbox"
                )
                yield RadioButton(".eml files, one a message, by day and subject", id="as-eml")
            yield Static(Text("To:", style="bold"))
            yield Input(self.suggested(Format.MBOX), id="export-path")
            yield Static(Text(), id="export-error")
            yield Static(
                Text(
                    "enter export · tab the format · esc cancel · never over a file; mail that "
                    "isn't in your vault is left out",
                    style="dim",
                )
            )

    def on_mount(self) -> None:
        """Focus the path."""
        self.query_one(Input).focus()

    def suggested(self, written_as: Format) -> str:
        """The path suggested for a format: a file ending ``.mbox``, or a directory.

        Args:
            written_as: The format.

        Returns:
            The path, with ``~`` for the home directory.
        """
        name = f"{self.stem}.mbox" if written_as is Format.MBOX else self.stem
        return shown_path(self.directory / name)

    def written_as(self) -> Format:
        """The format chosen."""
        pressed = self.query_one(RadioSet).pressed_button
        return Format.EML if pressed is not None and pressed.id == "as-eml" else Format.MBOX

    def on_radio_set_changed(self, event: RadioSet.Changed) -> None:
        """Suggest the path for the format chosen."""
        event.stop()
        self.query_one(Input).value = self.suggested(self.written_as())
        self.ask_again()  # Its path, read first.

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Export to the path given; unless Enter came, typed ahead or held, before the path
        could be read."""
        event.stop()
        if not self.ready():
            return
        destination = checked_path(event.value)
        if isinstance(destination, str):
            self.query_one("#export-error", Static).update(Text(one_line(destination)))
            return
        self.dismiss(ExportChoice(self.written_as(), destination))

    def action_close(self) -> None:
        """Close the dialog, exporting nothing."""
        self.dismiss(None)
