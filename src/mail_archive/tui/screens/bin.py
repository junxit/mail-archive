"""The vault bin's screen (``g b``, #128): what left your vault, the way back, and the way out.

:class:`BinScreen` lists what :func:`~mail_archive.tui.removing.read_bin` read on a thread
worker, newest first, with what ``mail-archive bin list`` shows of each entry: its id, when it
was removed and why, its path in the vault, its sender and subject, its size and when it is
purged; then what the bin holds in all. An entry a crash left mid-move says so, as ``bin list``
says it.

``Enter`` puts the entry under the cursor back, after :class:`ConfirmRestore`; ``p`` purges what
has waited ``bin_retention_days``, and ``P`` the whole bin, each after :class:`ConfirmPurge`,
which counts what goes and says it is gone for good. ``Esc`` and ``q`` close the screen, and
``Esc`` at a confirmation changes nothing. Both confirmations are
:class:`~mail_archive.tui.screens.Confirmation` screens, so ``Enter`` says yes only once what
they show can have been read. Each change runs as a job on a thread worker, under the vault's
lock (D6), and the screen and the list then read again
(:meth:`~mail_archive.tui.app.MailArchiveApp.restore_from_bin`,
:meth:`~mail_archive.tui.app.MailArchiveApp.purge_bin`).

Nothing here deletes: only the purge does, through
:func:`mail_archive.core.bin.purge`, below ``.bin/`` (D9, invariant 5).

Paths, senders and subjects are untrusted text: each goes through
:func:`~mail_archive.tui.text.one_line` and is drawn as Rich ``Text``, never as markup (D20).
"""

from datetime import tzinfo
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from rich.text import Text
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from mail_archive.core.bin import HELD, REASON_WORDS
from mail_archive.tui.removing import BinContents, BinItem
from mail_archive.tui.screens import Confirmation
from mail_archive.tui.text import NO_SENDER, count, day, full_date, one_line, size, subject

if TYPE_CHECKING:
    from mail_archive.tui.app import MailArchiveApp

#: The keys the screen answers to, in the line below the list.
_KEYS = "enter put it back · p purge what is due · P purge the whole bin · esc close"

_BOX_CSS = """
{name} {{ align: center middle; }}
{name} > Vertical {{
    width: 80; max-width: 100%; height: auto; max-height: 90%;
    border: round {border}; background: $surface; padding: 0 1;
}}
{name} .bin-question {{ text-style: bold; margin-bottom: 1; }}
{name} .bin-warning {{ color: $error; text-style: bold; margin-bottom: 1; }}
{name} .bin-message {{ margin-bottom: 1; }}
{name} .bin-keys {{ margin-top: 1; }}
"""


def _entries(number: int) -> str:
    """Say how many of the bin's entries there are, such as ``1 entry`` or ``3 entries``.

    Args:
        number: How many.

    Returns:
        The words.
    """
    return f"{number:,} entry" if number == 1 else f"{number:,} entries"


def _message(item: BinItem) -> Text:
    """An entry's message, for a confirmation: its subject, then who it is from.

    Args:
        item: The entry, as the screen listed it.

    Returns:
        Its subject and sender, safe to draw (D20).
    """
    text = Text(subject(item.subject), style="bold")
    who = one_line(item.sender).strip()
    if who:
        text.append(f"\nfrom {who}")
    return text


class BinScreen(ModalScreen[None]):
    """The vault bin's entries, newest first; ``Esc`` or ``q`` closes it.

    Attributes:
        contents: What the bin holds, as last read.
        tz: The zone its dates are shown in; None for the local one (D18).
    """

    # As wide as the keys screen, so a vault path shows whole on its own line.
    DEFAULT_CSS = """
    BinScreen { align: center middle; }
    BinScreen > VerticalScroll {
        width: 100; max-width: 100%; height: auto; max-height: 90%;
        border: round $accent; background: $surface; padding: 0 1;
        scrollbar-gutter: stable;
    }
    BinScreen OptionList {
        height: auto; max-height: 28; border: none; background: transparent;
    }
    BinScreen #bin-total { margin-top: 1; }
    BinScreen #bin-keys { margin-top: 1; }
    """

    BINDINGS = [
        Binding("escape", "close", "Close", show=False),
        Binding("q", "close", "Close", show=False),
        Binding("p", "purge", "Purge what is due", show=False),
        Binding("P", "purge_everything", "Purge the whole bin", show=False),
    ]

    def __init__(self, contents: BinContents, *, tz: tzinfo | None = None, **options: Any) -> None:
        """Make the screen.

        Args:
            contents: What the bin holds, read on a thread worker.
            tz: The zone to show its dates in; None for the local one.
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.contents = contents
        self.tz = tz

    @property
    def mail_app(self) -> MailArchiveApp:
        """The app, which runs the bin's jobs."""
        return cast("MailArchiveApp", self.app)

    def compose(self) -> Any:
        """Lay out the entries, what the bin holds in all, and the keys.

        Yields:
            The scrolling box.
        """
        with VerticalScroll() as scroll:
            scroll.border_title = "The vault bin"
            # markup=False, though every prompt is a Text already: nothing a path, a sender or a
            # subject holds is ever read as markup (D20).
            yield OptionList(*self._options(), markup=False, id="bin-entries")
            yield Static(self._total(), id="bin-total")
            yield Static(Text(_KEYS, style="dim"), id="bin-keys")

    def on_mount(self) -> None:
        """Start on the newest entry."""
        listed = self.query_one(OptionList)
        if self.contents.items:
            listed.highlighted = 0
        listed.focus()

    def show(self, contents: BinContents) -> None:
        """Show what the bin holds now, read again after a restore or a purge.

        The cursor stays where it was, or moves to the last entry when the bin has grown
        shorter.

        Args:
            contents: What it holds.
        """
        self.contents = contents
        listed = self.query_one(OptionList)
        where = listed.highlighted or 0
        listed.clear_options()
        listed.add_options(self._options())
        if contents.items:
            listed.highlighted = min(where, len(contents.items) - 1)
        self.query_one("#bin-total", Static).update(self._total())

    def _options(self) -> list[Option]:
        """Each entry as a row of the list."""
        return [Option(self._entry(item), id=str(item.entry.id)) for item in self.contents.items]

    def _entry(self, item: BinItem) -> Text:
        """One entry, as ``bin list`` writes it: its id, when it left the vault and why; its
        size and purge date; its path; then its sender and subject, all safe to draw (D20)."""
        entry = item.entry
        moving = "" if entry.state == HELD else ", being moved when mail-archive stopped"
        text = Text(str(entry.id), style="bold")
        text.append(f"  {full_date(entry.removed_at, self.tz)}  {REASON_WORDS[entry.reason]}")
        text.append(
            f"\n    {size(entry.size)}, purged after {day(item.purge_after, self.tz)}{moving}",
            style="dim",
        )
        text.append("\n    ")
        text.append(one_line(entry.path))
        text.append("\n    ")
        text.append(f"{one_line(item.sender).strip() or NO_SENDER}: {subject(item.subject)}")
        return text

    def _total(self) -> Text:
        """What the bin holds in all, and how many entries the list leaves out."""
        contents = self.contents
        if not contents.entries:
            return Text(f"The vault bin, {one_line(str(contents.where))}, is empty.")
        said = (
            f"{_entries(contents.entries).capitalize()}, {size(contents.bytes)}, kept for "
            f"{count(contents.days, 'day')} each."
        )
        if contents.more:
            said += (
                f" The {len(contents.items):,} newest show; mail-archive bin list shows them all."
            )
        return Text(said)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Ask about putting the chosen entry back."""
        event.stop()
        item = self.contents.items[event.option_index]
        self.app.push_screen(ConfirmRestore(item), callback=partial(self._restore_said, item))

    def _restore_said(self, item: BinItem, yes: bool | None) -> None:
        """Put the entry back, once said yes to."""
        if yes:
            self.mail_app.restore_from_bin(item)

    def action_purge(self) -> None:
        """Ask about purging what has waited ``bin_retention_days``."""
        self._ask_purge(everything=False)

    def action_purge_everything(self) -> None:
        """Ask about purging every entry, however recently it came in."""
        self._ask_purge(everything=True)

    def _ask_purge(self, *, everything: bool) -> None:
        """Ask before a purge deletes, unless it would delete nothing."""
        contents = self.contents
        going = contents.everything if everything else contents.due
        if not going:
            if not contents.entries:
                held = "is empty"
            elif everything:  # Every entry came in later than now, as after the clock was set.
                held = "holds nothing a purge can take"
            else:
                held = f"holds nothing that has waited {count(contents.days, 'day')}"
            self.app.notify(f"Nothing to purge: the vault bin {held}.", markup=False)
            return
        self.app.push_screen(
            ConfirmPurge(going, days=contents.days, everything=everything),
            callback=partial(self._purge_said, everything),
        )

    def _purge_said(self, everything: bool, yes: bool | None) -> None:
        """Purge, once said yes to."""
        if yes:
            self.mail_app.purge_bin(everything=everything)

    def action_close(self) -> None:
        """Close the screen."""
        self.dismiss(None)


class ConfirmRestore(Confirmation[bool]):
    """Before an entry goes back: ``Enter`` puts it back, ``Esc`` leaves it in the bin.

    Attributes:
        item: The entry it asks about.
    """

    DEFAULT_CSS = _BOX_CSS.format(name="ConfirmRestore", border="$accent")

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("q", "cancel", "Cancel", show=False),
        Binding("enter", "restore", "Put it back", show=False),
    ]

    def __init__(self, item: BinItem, **options: Any) -> None:
        """Make the question.

        Args:
            item: The entry it asks about.
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.item = item

    def compose(self) -> Any:
        """Lay out the question, the message, where it goes, and the keys.

        Yields:
            The box.
        """
        with Vertical() as box:
            box.border_title = "Put it back"
            yield Static(Text("Put this message back in your vault?"), classes="bin-question")
            yield Static(_message(self.item), classes="bin-message")
            yield Static(self._what_happens())
            yield Static(Text("enter put it back · esc cancel", style="dim"), classes="bin-keys")

    def _what_happens(self) -> Text:
        """Where the file goes, and what goes with it."""
        entry = self.item.entry
        text = Text(f"Entry {entry.id} leaves the vault bin, and its file goes back, byte for ")
        text.append("byte, with its record, to:\n    ")
        text.append(one_line(entry.path))
        text.append("\nNothing changes on the server.")
        return text

    def action_restore(self) -> None:
        """Say yes, unless the box has only just been drawn, when Enter was typed, or held,
        before what it says could be read."""
        if self.ready():
            self.dismiss(True)

    def action_cancel(self) -> None:
        """Say no."""
        self.dismiss(False)


class ConfirmPurge(Confirmation[bool]):
    """Before a purge deletes: ``Enter`` purges, ``Esc`` keeps the bin as it is.

    Attributes:
        going: How many entries the purge would delete.
        days: ``bin_retention_days``, how long the bin keeps a file.
        everything: Whether it purges the whole bin, rather than what is due.
    """

    DEFAULT_CSS = _BOX_CSS.format(name="ConfirmPurge", border="$error")

    BINDINGS = [
        Binding("escape", "cancel", "Keep them", show=False),
        Binding("q", "cancel", "Keep them", show=False),
        Binding("enter", "purge", "Purge", show=False),
    ]

    def __init__(self, going: int, *, days: int, everything: bool, **options: Any) -> None:
        """Make the question.

        Args:
            going: How many entries it would delete; at least one.
            days: How long the bin keeps a file.
            everything: Whether it purges the whole bin.
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.going = going
        self.days = days
        self.everything = everything

    def compose(self) -> Any:
        """Lay out what goes, that it is gone for good, and the keys.

        Yields:
            The box.
        """
        with Vertical() as box:
            box.border_title = "Purge the vault bin"
            yield Static(self._headline(), classes="bin-warning")
            yield Static(self._what_happens())
            asks = "Purge it?" if self.going == 1 else "Purge them?"
            yield Static(Text(asks, style="bold"), classes="bin-keys")
            yield Static(Text("enter purge · esc keep them", style="dim"))

    def _headline(self) -> Text:
        """How many entries go."""
        which = "the whole vault bin" if self.everything else "what is due"
        return Text(f"Purging {which} deletes {_entries(self.going)} for good.")

    def _what_happens(self) -> Text:
        """Which entries go, and that nothing puts them back."""
        going = (
            "Every entry goes, however recently it was removed."
            if self.everything
            else f"The entries that have waited {count(self.days, 'day')} go; the rest stay."
        )
        return Text(
            f"{going}\nTheir files are deleted from the vault bin, and nothing puts them back: "
            "not this screen, and not mail-archive bin restore."
        )

    def action_purge(self) -> None:
        """Say yes, unless the box has only just been drawn, when Enter was typed, or held,
        before what it says could be read."""
        if self.ready():
            self.dismiss(True)

    def action_cancel(self) -> None:
        """Say no."""
        self.dismiss(False)
