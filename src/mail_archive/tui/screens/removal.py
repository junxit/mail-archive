"""The questions before mail leaves the vault (#33): "Remove from vault", and, for the last copy,
the second confirmation it takes.

Both are :class:`~mail_archive.tui.screens.Confirmation` screens, so ``Enter`` says yes only once
what they show can have been read; ``Esc`` and ``q`` say no. The first, :class:`ConfirmRemoval`,
names the message, says that its file goes to the vault bin and for how long, and what puts it
back, with the key that shows the bin, as the note after the removal does (#181); how many
folders a file that holds several copies holds it for (D2); whether the server keeps a copy; and
that archives of its folders then skip it while the server has it, until the message itself is
archived (#124). The second, :class:`ConfirmLastCopy`, comes only when the message is, or may
be, the last copy anywhere (:attr:`~mail_archive.core.removal.RemovalPlan.asks_twice`), and
names it so.

**Several at once** (#129): for the list's selection, or a conversation's messages, each asks
once for all of them; of a search's conversation, the question says they are those that match
the search, which its row stands for (#289). The first counts the messages and their files,
those passed over as not in the vault, those whose only server copies are in the server's
Trash, those another file keeps, and those that are, or may be, the last copy; the second,
which only those take, counts them by why.

Every string from mail or a server is drawn through ``one_line()`` as Rich ``Text``, never as
markup (D20).
"""

from typing import Any

from rich.text import Text
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import Static

from mail_archive.core.removal import Loss
from mail_archive.tui.removing import Removal, Removals, last_copies, last_copy, of_conversation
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


def _conversation(removal: Removals) -> Static | None:
    """The conversation the messages are of: its subject; None for a selection."""
    row = removal.conversation
    if row is None:
        return None
    return Static(Text(subject(row.subject), style="bold"), classes="removal-message")


def _shows(removal: Removal | Removals) -> str:
    """Name the key that shows the vault bin, as the note after the removal does (#181), to
    begin a clause, such as ``g b shows the vault bin, and``; nothing when ``[keys]`` has left
    the action none."""
    return f"{removal.bin_key} shows the vault bin, and " if removal.bin_key else ""


def _many(removal: Removals) -> list[str]:
    """What happens to several messages removed at once (#129): where their files go, and for
    how long, and what shows and puts them back; what is passed over; what else the files hold;
    what the server keeps, Trash included (#220); what archives then skip; what stays; and
    whether it asks again.

    Args:
        removal: The removal.

    Returns:
        The lines.
    """
    plans = [plan for _, plan in removal.plans]
    total, files, days = len(plans), len(removal.files), count(removal.days, "day")
    whose = "Its" if total == 1 else "Their"
    if total == 1:  # Each file holds the message: restoring one puts it back (D2).
        puts = "puts it back"
    else:
        puts = "puts them back" if files == 1 else "puts each back"
    goes = (
        f"{whose} file goes to the vault bin, where it waits {days} before it is purged"
        if files == 1
        else f"{whose} {files:,} files go to the vault bin, where they wait {days} before they "
        "are purged"
    )
    lines = [f"{goes}; until then, {_shows(removal)}mail-archive bin restore {puts}."]
    if removal.passed_over:
        other = count(removal.passed_over, "other message")
        of = "chosen"
        if removal.conversation is not None:  # Of a search's, its hits alone (#289).
            of = of_conversation(removal.conversation, removal.passed_over)
        isnt, so = ("isn't", "it is") if removal.passed_over == 1 else ("aren't", "they are")
        lines.append(f"{other} {of} {isnt} in your vault, so {so} passed over.")
    folders = removal.folders
    if len(folders) > 1:
        which, leave = ("this file", "it leaves") if files == 1 else ("these files", "they leave")
        lines.append(
            f"Your vault keeps {which} for {len(folders)} folders, {_named(folders)}: {leave} "
            "your vault for all of them."
        )
    in_trash = sum(plan.in_trash for plan in plans)
    if in_trash == total:
        lines.append(
            f"{whose} only server copies are in the server's Trash, which the server empties in "
            "time."
        )
    elif in_trash:
        has = "has its" if in_trash == 1 else "have their"
        lines.append(
            f"{in_trash:,} of them {has} only server copies in the server's Trash, which the "
            "server empties in time."
        )
    elif not removal.asks_twice:
        lines.append("Nothing changes on the server.")
    skipped = sum(plan.loss is not Loss.LAST for plan in plans)  # A server copy to skip.
    if skipped == total:
        them = "it" if total == 1 else "them"
        lines.append(
            f"Archives of {whose.lower()} folders then skip {them}, until you archive "
            f"{'the message itself' if total == 1 else 'the messages themselves'}."
        )
    elif skipped:
        lines.append(
            "Archives of their folders then skip those a server may still have, until you "
            "archive the messages themselves."
        )
    kept = sum(plan.kept for plan in plans)
    if kept and total == 1:
        lines.append("Another file of your vault holds the same bytes, and stays.")
    elif kept:
        lines.append(
            f"For {kept:,} of them, another file of your vault holds the same bytes, and stays."
        )
    twice = [plan for plan in plans if plan.asks_twice]
    if twice:
        last = sum(plan.loss is Loss.LAST for plan in twice)
        maybe = len(twice) - last
        if total == 1:
            said = "It is, or may be, the last copy"
        elif last and maybe:
            said = f"{last:,} of them {_be(last)} the last copy, and {maybe:,} may be"
        elif last:
            said = f"{last:,} of them {_be(last)} the last copy"
        else:
            said = f"{maybe:,} of them may be the last copy"
        lines.append(f"{said}, so you'll be asked again.")
    return lines


def _be(number: int) -> str:
    """The verb for a count: ``is`` for one, else ``are``."""
    return "is" if number == 1 else "are"


class ConfirmRemoval(Confirmation[bool]):
    """The first question: ``Enter`` removes the message, or the messages, from the vault;
    ``Esc`` doesn't.

    Attributes:
        removal: What it asks about.
    """

    DEFAULT_CSS = _CSS.format(name="ConfirmRemoval", border="$accent")

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("q", "cancel", "Cancel", show=False),
        Binding("enter", "remove", "Remove", show=False),
    ]

    def __init__(self, removal: Removal | Removals, **options: Any) -> None:
        """Make the question.

        Args:
            removal: What it asks about: one message, or several (#129).
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.removal = removal

    def compose(self) -> Any:
        """Lay out the question, the message, what happens to it, and the keys.

        Yields:
            The box.
        """
        removal = self.removal
        with Vertical() as box:
            box.border_title = "Remove from vault"
            if isinstance(removal, Removals):
                taken = len(removal.plans)
                of = ""
                if removal.conversation is not None:  # Of a search's, its hits alone (#289).
                    of = f" {of_conversation(removal.conversation, taken)}"
                question = f"Remove {count(taken, 'message')}{of} from your vault?"
                yield Static(Text(question), classes="removal-question")
                conversation = _conversation(removal)
                if conversation is not None:
                    yield conversation
            else:
                question = "Remove this message from your vault?"
                yield Static(Text(question), classes="removal-question")
                yield Static(_message(removal), classes="removal-message")
            yield Static(self._what_happens())
            yield Static(Text("enter remove · esc cancel", style="dim"), classes="removal-keys")

    def _what_happens(self) -> Text:
        """Where its files go, for how long, what shows and puts them back, what else they hold,
        and what the server keeps."""
        if isinstance(self.removal, Removals):
            return Text("\n".join(_many(self.removal)))
        plan, days = self.removal.plan, count(self.removal.days, "day")
        files = len(plan.files)
        lines = [
            (
                f"Its file goes to the vault bin, where it waits {days} before it is purged"
                if files == 1
                else f"Its {files} files go to the vault bin, where they wait {days} before "
                "they are purged"
            )
            + f"; until then, {_shows(self.removal)}mail-archive bin restore puts it back."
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
    keeps it; for several messages, all of them (#129).

    Attributes:
        removal: What it asks about.
    """

    DEFAULT_CSS = _CSS.format(name="ConfirmLastCopy", border="$error")

    BINDINGS = [
        Binding("escape", "cancel", "Keep it", show=False),
        Binding("q", "cancel", "Keep it", show=False),
        Binding("enter", "remove", "Remove it", show=False),
    ]

    def __init__(self, removal: Removal | Removals, **options: Any) -> None:
        """Make the question.

        Args:
            removal: What it asks about, one message or several (#129); a plan of it asks
                twice.
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.removal = removal

    def compose(self) -> Any:
        """Lay out why it may be the last copy, the message, and the question; for several
        messages, which of them are, or may be, and why, and whether to remove them all (#129).

        Yields:
            The box.
        """
        removal = self.removal
        days = count(removal.days, "day")
        message: Static | None
        if isinstance(removal, Removals) and len(removal.plans) > 1:
            headline, reasons = last_copies(removal)
            message = _conversation(removal)
            gone = f"Once the vault bin purges them, {days} from now, they are gone for good."
            question = f"Remove all {len(removal.plans):,} messages?"
            keys = "enter remove them · esc keep them"
        else:
            if isinstance(removal, Removals):  # One message, of a selection or a conversation.
                headline, reasons = last_copies(removal)
                message = _conversation(removal)
            else:
                headline, why = last_copy(removal)
                reasons = [why]
                message = Static(_message(removal), classes="removal-message")
            gone = f"Once the vault bin purges it, {days} from now, it is gone for good."
            question = "Remove the last copy?"
            keys = "enter remove it · esc keep it"
        with Vertical() as box:
            box.border_title = "The last copy"
            yield Static(Text(headline), classes="removal-warning")
            if message is not None:
                yield message
            lines = [one_line(reason) for reason in reasons]
            yield Static(Text("\n".join([*lines, gone])))
            yield Static(Text(question, style="bold"), classes="removal-keys")
            yield Static(Text(keys, style="dim"))

    def action_remove(self) -> None:
        """Say yes, unless the box has only just been drawn, when Enter was typed, or held,
        before what it says could be read."""
        if self.ready():
            self.dismiss(True)

    def action_cancel(self) -> None:
        """Say no."""
        self.dismiss(False)
