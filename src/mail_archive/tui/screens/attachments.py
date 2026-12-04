"""Saving an attachment (``o``): choose which, then where, ``~/Downloads`` by default.

Nothing is written until the user confirms a path with ``Enter``, which the dialog, a
:class:`~mail_archive.tui.screens.Confirmation`, ignores until the path has been drawn, then
for :data:`~mail_archive.tui.screens.CONFIRM_DELAY`, so a key typed ahead or held never saves
to a path unseen. The file is new, never one
written over (:func:`~mail_archive.core.mime.save_attachment`), and the name the mail gives is
used only when it is a plain file name, so a name such as ``../../x`` can't reach another
directory. The path typed must be a full one, ``~/`` included, without ``..`` in it. Writing
runs on a thread worker (D6).

Every string from mail is drawn through :func:`~mail_archive.tui.text.one_line` as Rich
``Text`` (D20); the Input shows its value as plain text.
"""

from collections.abc import Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any

from rich.text import Text
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option
from textual.worker import WorkerCancelled, WorkerFailed

from mail_archive.core.mime import (
    Attachment,
    AttachmentError,
    attachment_data,
    free_path,
    save_attachment,
)
from mail_archive.tui.screens import Confirmation
from mail_archive.tui.text import one_line

#: Where attachments go unless the user says otherwise.
DOWNLOADS = "Downloads"


def size_text(size: int | None) -> str:
    """Show a size in bytes as people read it: ``15 B``, ``8.2 KB``, ``10.5 MB``."""
    if size is None:
        return ""
    if size < 1000:
        return f"{size} B"
    value = float(size)
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1000
        if value < 1000 or unit == "TB":
            return f"{value:.1f} {unit}"
    return f"{size} B"  # pragma: no cover


def describe(attachment: Attachment) -> Text:
    """An attachment as the reader and the dialog list it: its name, type, size, and whether it
    is inline, with its ``cid:``, or attached."""
    text = Text()
    name = one_line(attachment.name).strip() if attachment.name else ""
    if attachment.content_type == "message/rfc822" and not name:
        text.append("(attached message)")
    else:
        text.append(name or attachment.file_name)
    details = [one_line(attachment.content_type).strip()]  # The mail says it: untrusted.
    if attachment.size is not None:
        details.append(size_text(attachment.size))
    if attachment.inline:
        inline = "inline"
        if attachment.content_id:
            inline += f" (cid:{one_line(attachment.content_id).strip()})"
        details.append(inline)
    else:
        details.append("attached")
    text.append(" · " + " · ".join(details), style="dim")
    if attachment.name and " ".join(name.split()) != attachment.file_name:
        text.append(f"\n    saved as {attachment.file_name}: its own name isn't a plain file name")
    return text


def shown_path(path: Path) -> str:
    """Write a path with ``~`` for the home directory, as the user would type it."""
    home = Path.home()
    try:
        return "~/" + path.relative_to(home).as_posix()
    except ValueError:
        return str(path)


def suggestions(directory: Path, attachments: Sequence[Attachment]) -> dict[int, Path]:
    """Suggest where to save each attachment: its name in the directory, or one free there.

    It reads the disk, so it runs on a thread worker.

    Args:
        directory: Where to suggest.
        attachments: The attachments.

    Returns:
        A path per attachment, by its number.
    """
    return {a.number: free_path(directory, a.file_name) for a in attachments}


def downloads() -> Path:
    """The directory attachments go to by default: ``~/Downloads``, else the home directory.
    It reads the disk, so it runs on a thread worker."""
    chosen = Path.home() / DOWNLOADS
    return chosen if chosen.is_dir() else Path.home()


class SaveAttachment(Confirmation[Path | None]):
    """Choose an attachment, if there are several, then the path to save it to.

    Attributes:
        raw: The message's bytes, which the attachment is read from.
        attachments: The message's attachments.
        chosen: The one to save: the only one, or the one highlighted in the list.
        saved: Where it was saved, once it was.
    """

    DEFAULT_CSS = """
    SaveAttachment { align: center middle; }
    SaveAttachment > VerticalScroll {
        width: 100; max-width: 100%; height: auto; max-height: 90%;
        border: round $accent; background: $surface; padding: 0 1;
    }
    SaveAttachment OptionList { height: auto; max-height: 16; border: none; }
    SaveAttachment #save-error { color: $error; }
    """

    BINDINGS = [Binding("escape", "close", "Cancel", show=False)]

    def __init__(
        self,
        raw: bytes,
        attachments: Sequence[Attachment],
        suggested: Mapping[int, Path],
        **options: Any,
    ) -> None:
        """Make the dialog.

        Args:
            raw: The message's bytes.
            attachments: Its attachments, at least one.
            suggested: Where to save each, by number, from :func:`suggestions`.
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.raw = raw
        self.attachments = tuple(attachments)
        self.suggested = dict(suggested)
        self.chosen: Attachment | None = self.attachments[0] if len(attachments) == 1 else None
        self.saved: Path | None = None

    def compose(self) -> Any:
        """Lay out the attachments to choose from, the path, and the keys.

        Yields:
            The box.
        """
        with VerticalScroll() as box:
            box.border_title = "Save an attachment"
            if self.chosen is None:
                yield Static(Text("Which one?", style="bold"))
                yield OptionList(
                    *(Option(describe(a), id=str(a.number)) for a in self.attachments),
                    id="save-which",
                )
            else:
                yield Static(describe(self.chosen), id="save-chosen")
            yield Static(Text("Save it to:", style="bold"))
            first = self.chosen if self.chosen is not None else self.attachments[0]
            yield Input(shown_path(self.suggested[first.number]), id="save-path")
            yield Static(Text(), id="save-error")
            yield Static(Text("enter save · esc cancel · never over a file", style="dim"))

    def on_mount(self) -> None:
        """Focus the list of attachments, on the first, or the path when there is one."""
        if self.chosen is None:
            which = self.query_one(OptionList)
            which.highlighted = 0
            which.focus()
        else:
            self.query_one(Input).focus()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        """Take the highlighted attachment as the one to save, and show where it would go: what
        is saved is always the attachment whose path shows."""
        self.chosen = self.attachments[event.option_index]
        self.query_one(Input).value = shown_path(self.suggested[self.chosen.number])
        self.ask_again()  # Its path, read first.

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Take the chosen attachment, and go on to the path."""
        event.stop()
        self.chosen = self.attachments[event.option_index]
        path = self.query_one(Input)
        path.value = shown_path(self.suggested[self.chosen.number])
        path.focus()
        self.ask_again()  # Its path, read first.

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        """Save the chosen attachment to the path given, on a thread worker; unless Enter came,
        typed ahead or held, before the path could be read."""
        event.stop()
        if not self.ready():
            return
        if self.chosen is None:
            self._error("Choose an attachment first.")
            return
        worker = self.run_worker(
            partial(self._write, self.chosen, event.value),
            thread=True,
            group="save-attachment",
            exit_on_error=False,
        )
        try:
            result = await worker.wait()
        except WorkerCancelled:  # The run is ending: nothing to say it in; the save goes on.
            return
        except WorkerFailed as failed:  # A bug: said in the dialog, never a crash.
            result = f"Can't save it: {str(failed.error) or type(failed.error).__name__}."
        if isinstance(result, Path):
            self.saved = result
            self.dismiss(result)
        else:
            self._error(result)

    def _write(self, attachment: Attachment, typed: str) -> Path | str:
        """Save an attachment to a path typed: into a directory it names, with its own name.

        Returns:
            Where it was saved, or why it wasn't, for the user.
        """
        text = typed.strip()
        if not text:
            return "Give a path to save it to."
        try:
            path = Path(text).expanduser()
        except RuntimeError:  # "~name" for a user that isn't there, as "~Downloads" is.
            home = text.split("/", 1)[0]
            return f"Can't save it: {home} names no home directory here; write ~/ for yours."
        if not path.is_absolute():
            return "Give a full path, such as ~/Downloads/" + attachment.file_name + "."
        if ".." in path.parts:
            return "Give the path without .. in it."
        try:
            if path.is_dir():
                path = free_path(path, attachment.file_name)
            data = attachment_data(self.raw, attachment)
            return save_attachment(data, path.parent, path.name)
        except AttachmentError as error:
            return f"Can't save it: {error}."
        except OSError as error:
            return f"Can't save it: {error.strerror or error}."
        except ValueError as error:  # Such as a NUL in the path, pasted.
            return f"Can't save it: {error}."

    def _error(self, message: str) -> None:
        """Say what went wrong, keeping the dialog open."""
        self.query_one("#save-error", Static).update(Text(one_line(message)))

    def action_close(self) -> None:
        """Close the dialog, saving nothing."""
        self.dismiss(None)
