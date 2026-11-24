"""The questions before mail leaves the vault (#33): "Remove from vault", and, for the last copy,
the second confirmation it takes.

Both are :class:`~mail_archive.tui.screens.Confirmation` screens, so ``Enter`` says yes only once
what they show can have been read; ``Esc`` and ``q`` say no. The first, :class:`ConfirmRemoval`,
names the message, says that its file goes to the vault bin and for how long, how many folders a
file that holds several copies holds it for (D2), whether the server keeps a copy, and that
archives of its folders then skip it while the server has it, until the message itself is
archived (#124). The second, :class:`ConfirmLastCopy`, comes only when the message is, or may
be, the last copy anywhere (:attr:`~mail_archive.core.removal.RemovalPlan.asks_twice`), and
names it so.

Every string from mail or a server is drawn through ``one_line()`` as Rich ``Text``, never as
markup (D20).
"""

from typing import Any

from rich.text import Text
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import Static

from mail_archive.core.removal import Loss
from mail_archive.tui.removing import Removal, last_copy
from mail_archive.tui.screens import Confirmation
from mail_archive.tui.text import count, mailbox, one_line, subject

#: How many folders a confirmation names before it says how many more.
_FOLDERS_NAMED = 5

_CSS = """
{name} {{ align: center middle; }}
{name} > Vertical {{
    width: 80; max-width: 100%; height: auto; max-height: 90%;
    border: round {border}; background: $surface; padding: 0 1;
}}
{name} .removal-question {{ text-style: bold; margin-bottom: 1; }}
{name} .removal-message {{ margin-bottom: 1; }}
{name} .removal-warning {{ color: $error; text-style: bold; margin-bottom: 1; }}
{name} .removal-keys {{ margin-top: 1; }}
"""


def _message(removal: Removal) -> Text:
    """The message: its subject, then who it is from."""
    row = removal.row
    text = Text(subject(row.subject), style="bold")
    who = mailbox(row.from_name, row.from_address)
    if who:
        text.append(f"\nfrom {who}")
    return text


def _named(folders: tuple[str, ...]) -> str:
    """Name some folders, such as ``INBOX, Receipts and Archive/2024``."""
    shown = [one_line(folder) for folder in folders[:_FOLDERS_NAMED]]
    if len(folders) > _FOLDERS_NAMED:
        shown.append(f"{len(folders) - _FOLDERS_NAMED:,} more")
    return shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + f" and {shown[-1]}"


class ConfirmRemoval(Confirmation[bool]):
    """The first question: ``Enter`` removes the message from the vault, ``Esc`` doesn't.

    Attributes:
        removal: What it asks about.
    """

    DEFAULT_CSS = _CSS.format(name="ConfirmRemoval", border="$accent")

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("q", "cancel", "Cancel", show=False),
        Binding("enter", "remove", "Remove", show=False),
    ]

    def __init__(self, removal: Removal, **options: Any) -> None:
        """Make the question.

        Args:
            removal: What it asks about.
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.removal = removal

    def compose(self) -> Any:
        """Lay out the question, the message, what happens to it, and the keys.

        Yields:
            The box.
        """
        with Vertical() as box:
            box.border_title = "Remove from vault"
            yield Static(Text("Remove this message from your vault?"), classes="removal-question")
            yield Static(_message(self.removal), classes="removal-message")
            yield Static(self._what_happens())
            yield Static(Text("enter remove · esc cancel", style="dim"), classes="removal-keys")

    def _what_happens(self) -> Text:
        """Where its files go, for how long, what else they hold, and what the server keeps."""
        plan, days = self.removal.plan, count(self.removal.days, "day")
        files = len(plan.files)
        lines = [
            (
                f"Its file goes to the vault bin, where it waits {days} before it is purged"
                if files == 1
                else f"Its {files} files go to the vault bin, where they wait {days} before "
                "they are purged"
            )
            + "; until then, mail-archive bin restore puts it back."
        ]
        if len(plan.folders) > 1:
            which = "this file" if files == 1 else "these files"
            lines.append(
                f"Your vault keeps {which} for {len(plan.folders)} folders, "
                f"{_named(plan.folders)}: it leaves your vault for all of them."
            )
        if plan.in_trash:
            lines.append(
                "Its only server copies are in the server's Trash, which the server empties "
                "in time."
            )
        elif not plan.asks_twice:
            lines.append("Nothing changes on the server.")
        if plan.loss is not Loss.LAST:  # A server copy to skip, as far as the last sync knows.
            lines.append(
                "Archives of its folders then skip it, until you archive the message itself."
            )
        if plan.kept:
            lines.append("Another file of your vault holds the same bytes, and stays.")
        if plan.asks_twice:
            lines.append("It is, or may be, the last copy, so you'll be asked again.")
        return Text("\n".join(lines))

    def action_remove(self) -> None:
        """Say yes, unless the box has only just been drawn, when Enter was typed, or held,
        before what it says could be read."""
        if self.ready():
            self.dismiss(True)

    def action_cancel(self) -> None:
        """Say no."""
        self.dismiss(False)


class ConfirmLastCopy(Confirmation[bool]):
    """The second question, for the last copy: ``Enter`` removes it all the same, ``Esc``
    keeps it.

    Attributes:
        removal: What it asks about.
    """

    DEFAULT_CSS = _CSS.format(name="ConfirmLastCopy", border="$error")

    BINDINGS = [
        Binding("escape", "cancel", "Keep it", show=False),
        Binding("q", "cancel", "Keep it", show=False),
        Binding("enter", "remove", "Remove it", show=False),
    ]

    def __init__(self, removal: Removal, **options: Any) -> None:
        """Make the question.

        Args:
            removal: What it asks about; its plan asks twice.
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.removal = removal

    def compose(self) -> Any:
        """Lay out why it may be the last copy, the message, and the question.

        Yields:
            The box.
        """
        headline, why = last_copy(self.removal)
        days = count(self.removal.days, "day")
        with Vertical() as box:
            box.border_title = "The last copy"
            yield Static(Text(headline), classes="removal-warning")
            yield Static(_message(self.removal), classes="removal-message")
            yield Static(
                Text(
                    f"{one_line(why)}\nOnce the vault bin purges it, {days} from now, it is gone "
                    "for good."
                )
            )
            yield Static(Text("Remove the last copy?", style="bold"), classes="removal-keys")
            yield Static(Text("enter remove it · esc keep it", style="dim"))

    def action_remove(self) -> None:
        """Say yes, unless the box has only just been drawn, when Enter was typed, or held,
        before what it says could be read."""
        if self.ready():
            self.dismiss(True)

    def action_cancel(self) -> None:
        """Say no."""
        self.dismiss(False)
