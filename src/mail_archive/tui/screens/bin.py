"""The vault bin's screen (``g b``, #128): what left your vault, the way back, and the way out.

:class:`BinScreen` lists what :func:`~mail_archive.tui.removing.read_bin` read on a thread
worker, newest first, with what ``mail-archive bin list`` shows of each entry: its id, when it
was removed and why, its path in the vault, its sender and subject, its size and when it is
purged; then what the bin holds in all. An entry a crash left mid-move says so, as ``bin list``
says it, and so does one held back when its purge was cut short, whichever bin operation held
it back (#180).

``Enter`` puts the entry under the cursor back, after :class:`ConfirmRestore`; ``p`` purges what
has waited ``bin_retention_days``, and ``P`` the whole bin, each after :class:`ConfirmPurge`,
which counts what goes and says it is gone for good. ``Esc`` and ``q`` close the screen, and
``Esc`` at a confirmation changes nothing. Both confirmations are
:class:`~mail_archive.tui.screens.Confirmation` screens, so ``Enter`` says yes only once what
they show can have been read. Each change runs as a job on a thread worker, under the vault's
lock (D6), and the screen and the list then read again
(:meth:`~mail_archive.tui.app.MailArchiveApp.restore_from_bin`,
:meth:`~mail_archive.tui.app.MailArchiveApp.purge_bin`). While one runs, ``Enter``, ``p`` and
``P`` ask nothing: each says so, with the key that stops it, and the app checks again at a yes,
for a job that started while its question was open
(:meth:`~mail_archive.tui.app.MailArchiveApp.bin_job_running`, #226).

Only ``p`` and ``P`` ask to delete, through :func:`mail_archive.tui.removing.purge`. A restore
deletes no entry's file: every bin operation first settles what a crash left mid-move, and an
entry whose purge that cut short is held back while its file is whole, to go back from here
(:mod:`mail_archive.tui.removing`, #147). ``Enter`` is still refused on an entry left mid-move
*into* the vault bin, or mid-restore, whose row says so: settling that can take the entry out of
the bin, so what putting it back would do isn't what the question would ask. Every delete is
below ``.bin/`` (D9, invariant 5).

Paths, senders and subjects are untrusted text: each goes through :func:`short`, which makes it
safe (D20) and keeps it to one line of bounded width, and is drawn as Rich ``Text``, never as
markup. A file's headers run to 64 KB, so the width, not their length, bounds the layout.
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

from mail_archive.core.bin import (
    CUT_SHORT_WORDS,
    HELD,
    MOVING,
    PURGING,
    REASON_WORDS,
    STATE_WORDS,
)
from mail_archive.tui.removing import BinContents, BinItem
from mail_archive.tui.screens import Confirmation
from mail_archive.tui.text import (
    NO_SENDER,
    NO_SUBJECT,
    count,
    day,
    fit,
    full_date,
    one_line,
    size,
)

if TYPE_CHECKING:
    from mail_archive.tui.app import MailArchiveApp

#: The keys the screen answers to, in the line below the list.
_KEYS = "enter put it back · p purge what is due · P purge the whole bin · esc close"

#: The most cells of a sender or a subject the rows and the questions draw. Those come from a
#: file's headers, which :func:`~mail_archive.core.bin.describe` reads up to 64 KB of, so the
#: layout must be bounded by this rather than by the headers' length (D15).
TEXT_CELLS = 60

#: The most cells of a vault path they draw. A path is longer than a subject is worth, and it
#: names the entry, so it gets more room; its levels are untrusted all the same (D20).
PATH_CELLS = 90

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


def short(text: str | None, width: int, missing: str = "") -> str:
    """Draw one untrusted field of an entry on one line, no wider than a width in cells.

    It is cut by characters first, so that a header of megabytes is never measured, then made
    safe (D20), then cut to the width with an ellipsis, as the list cuts its columns
    (:func:`~mail_archive.tui.text.fit`, which pads too; the padding is dropped). So no
    sender, subject or path can grow the screen's layout, however long it is.

    Args:
        text: The field, or None.
        width: The cells it may take at most.
        missing: What to say when it has none.

    Returns:
        The field, safe to draw and no wider than ``width``; ``missing`` when it is empty.
    """
    kept = (text or "")[: width * 8]  # Cut first: the rest is never measured or drawn.
    shown = one_line(kept).strip()
    return fit(shown, width).rstrip() if shown else missing


def _message(item: BinItem) -> Text:
    """An entry's message, for a confirmation: its subject, then who it is from.

    Args:
        item: The entry, as the screen listed it.

    Returns:
        Its subject and sender, each on one short line, safe to draw (D20).
    """
    text = Text(short(item.subject, TEXT_CELLS, NO_SUBJECT), style="bold")
    who = short(item.sender, TEXT_CELLS)
    if who:
        text.append(f"\nfrom {who}")
    return text


class BinScreen(ModalScreen[None]):
    """The vault bin's entries, newest first; ``Esc`` or ``q`` closes it.

    Attributes:
        contents: What the bin holds, as last read.
        tz: The zone its dates are shown in; None for the local one (D18).
    """

    # As wide as the keys screen, so a vault path shows whole on its own line. The list scrolls
    # within 60% of the terminal's rows, so that down to 24 rows the total and the keys fit
    # below it, and the entry under the cursor never sits past the box's edge. So the box needn't
    # keep a scroll bar's place, and at 80 columns the keys fit on one line (#226).
    DEFAULT_CSS = """
    BinScreen { align: center middle; }
    BinScreen > VerticalScroll {
        width: 100; max-width: 100%; height: auto; max-height: 90%;
        border: round $accent; background: $surface; padding: 0 1;
    }
    BinScreen OptionList {
        height: auto; max-height: 60vh; border: none; background: transparent;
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
        said = STATE_WORDS.get(entry.state)  # Nothing for an entry that simply waits.
        moving = f", {said}" if said is not None else ""
        # One whose purge was cut short says so, whichever bin operation held it back (#180).
        cut_short = f", {CUT_SHORT_WORDS}" if entry.purge_cut_short else ""
        text = Text(str(entry.id), style="bold")
        text.append(f"  {full_date(entry.removed_at, self.tz)}  {REASON_WORDS[entry.reason]}")
        text.append(
            f"\n    {size(entry.size)}, purged after {day(item.purge_after, self.tz)}{moving}"
            f"{cut_short}",
            style="dim",
        )
        text.append("\n    ")
        text.append(short(entry.path, PATH_CELLS))
        text.append("\n    ")
        who = short(item.sender, TEXT_CELLS, NO_SENDER)
        text.append(f"{who}: {short(item.subject, TEXT_CELLS, NO_SUBJECT)}")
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
        """Ask about putting the chosen entry back, unless a vault bin job is running or a crash
        left it mid-move.

        While a restore or a purge runs, it asks nothing and says so: the yes would be refused,
        and that job settles first what a crash left mid-move, so the row may be out of date.

        An entry whose purge a crash cut short goes back from here: settling that holds its
        file back, whole, rather than deleting it (#147). One left mid-move into the bin, or
        mid-restore, doesn't: settling that can take it out of the bin, so what putting it back
        would do isn't what the question asks.

        The entry is looked up by the row's id, not by its place in the list: a read of the bin
        that finished between the key and this can have made the list shorter.
        """
        event.stop()
        if self.mail_app.bin_job_running():  # Said now, rather than after a yes (#226).
            return
        item = next(
            (each for each in self.contents.items if str(each.entry.id) == event.option_id), None
        )
        if item is None:  # Its row is gone, as after a purge: the list has been read again.
            return
        if item.entry.state not in (HELD, PURGING):
            said = STATE_WORDS.get(item.entry.state, STATE_WORDS[MOVING])  # As the row says.
            self.app.notify(
                f"Entry {item.entry.id} was {said}, so it can't be put back from here: "
                f"mail-archive doctor reports it, and the next mail-archive bin command settles "
                f"the move, which can take it out of the bin.",
                severity="warning",
                markup=False,
            )
            return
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
        """Ask before a purge deletes, unless a vault bin job is running or it would delete
        nothing."""
        if self.mail_app.bin_job_running():  # Said now, rather than after a yes (#226).
            return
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
            ConfirmPurge(going, days=contents.days, everything=everything, beyond=contents.more),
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
        text.append(short(entry.path, PATH_CELLS))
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
        beyond: How many entries the screen's list leaves out, which a purge reaches all the
            same: the list keeps the newest, and a purge takes the oldest first.
    """

    DEFAULT_CSS = _BOX_CSS.format(name="ConfirmPurge", border="$error")

    BINDINGS = [
        Binding("escape", "cancel", "Keep them", show=False),
        Binding("q", "cancel", "Keep them", show=False),
        Binding("enter", "purge", "Purge", show=False),
    ]

    def __init__(
        self, going: int, *, days: int, everything: bool, beyond: int = 0, **options: Any
    ) -> None:
        """Make the question.

        Args:
            going: How many entries it would delete; at least one.
            days: How long the bin keeps a file.
            everything: Whether it purges the whole bin.
            beyond: How many entries the list leaves out.
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.going = going
        self.days = days
        self.everything = everything
        self.beyond = beyond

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
        """Which entries go, that the list doesn't show them all, and that nothing puts them
        back."""
        lines = [
            "Every entry goes, however recently it was removed."
            if self.everything
            else f"The entries that have waited {count(self.days, 'day')} go; the rest stay."
        ]
        if self.beyond:
            # The list keeps the newest; a purge takes the oldest first, so most of what goes
            # here is mail the screen never listed.
            lines.append(
                f"It reaches the whole bin, the {self.beyond:,} older entries this screen "
                "doesn't list included; mail-archive bin list shows them all."
            )
        lines.append(
            "Their files are deleted from the vault bin, and nothing puts them back: not this "
            "screen, and not mail-archive bin restore."
        )
        return Text("\n".join(lines))

    def action_purge(self) -> None:
        """Say yes, unless the box has only just been drawn, when Enter was typed, or held,
        before what it says could be read."""
        if self.ready():
            self.dismiss(True)

    def action_cancel(self) -> None:
        """Say no."""
        self.dismiss(False)
