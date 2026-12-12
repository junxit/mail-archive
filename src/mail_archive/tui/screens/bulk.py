"""Bulk operations (#15, docs/PLAN.md §6.3): ``B``'s two steps, and the review ``D`` opens.

:class:`BulkScreen`, the first step, picks a folder's mail by INTERNALDATE in the local time
zone (D18): a year, with how many messages it holds; a preset
(:class:`~mail_archive.core.bulk.Preset`); or a custom range of days, both included. It picks
what to do too: Archive, Delete or Archive & delete (:data:`~mail_archive.tui.clearing.ACTIONS`,
which #16 adds "Archive, back up & delete" to). Its count of the messages picked is the engine's
own selection's (:func:`~mail_archive.core.jobs.selection_counts`), read on the app's data
thread. ``Enter`` asks the app for the review; ``Esc`` closes it.

:class:`ReviewScreen`, the second step, shows the engine's dry run
(:class:`~mail_archive.tui.clearing.Review`): how many messages, their size on the server, how
many the vault holds, how many become only copy, where server copies go, and how each copy is
checked. A delete action starts only once ``DELETE`` is typed, and says first how many of the
messages the vault doesn't hold, which Delete keeps no copy of (D9, invariant 1). ``Esc`` goes
back a step, before anything is sent. It is a :class:`~mail_archive.tui.screens.Confirmation`,
so a key typed ahead, before what it shows could be read, starts nothing.

Every string from mail or a server, a folder's name or a server's refusal, is drawn through
``one_line()`` as Rich ``Text``, never as markup (D20). Nothing here reads the disk or the
network: the app does, on its threads (D6).
"""

import threading
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, tzinfo
from typing import Any

from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Checkbox, Input, Static

from mail_archive.core.bulk import DateRange, Preset, custom_range, preset_range, year_range
from mail_archive.core.jobs import EXPUNGE, HASH, REFETCH
from mail_archive.core.state import Place
from mail_archive.tui.clearing import ACTIONS, DELETES, Action, Review
from mail_archive.tui.screens import Confirmation
from mail_archive.tui.text import count, one_line, size
from mail_archive.tui.theme import Glyphs
from mail_archive.tui.work import later

_CSS = """
{name} {{ align: center middle; }}
{name} > Vertical {{
    width: 80; max-width: 100%; height: auto; max-height: 100%;
    border: round {border}; background: $surface; padding: 0 1;
}}
{name} .bulk-row {{ height: auto; }}
{name} .bulk-label {{ width: 10; color: $text-muted; }}
{name} .bulk-word {{ width: auto; padding: 0 1 0 0; }}
{name} Input {{ width: 14; height: 1; border: none; padding: 0 1; background: $boost; }}
{name} Input:focus {{ border: none; background: $accent 30%; }}
{name} .bulk-foot {{ height: 1; margin-top: 1; }}
{name} .bulk-count {{ width: 1fr; }}
{name} .bulk-keys {{ width: auto; color: $text-muted; }}
{name} .bulk-warning {{ color: $error; text-style: bold; }}
{name} Checkbox {{ border: none; padding: 0; height: 1; background: $surface; }}
{name} Checkbox:focus {{ background: $accent 30%; }}
"""


class Choices(Widget, can_focus=True):
    """A row of choices, one of them picked, wrapped to the width: ``left`` and ``right`` move
    the pick, ``home`` and ``end`` go to the first and the last, ``space`` picks the one the row
    is on, and a click picks one. The focus alone picks nothing.

    The pick shows in brackets while the row's pick counts (:attr:`shown`), so moving it never
    shifts the others.

    Attributes:
        items: What each choice says, safe to draw.
        picked: The index of the choice picked.
        shown: Whether the pick is shown, as when the row's pick is the one that counts.
    """

    DEFAULT_CSS = """
    Choices { height: auto; width: 1fr; }
    Choices:focus { background: $accent 15%; }
    """

    BINDINGS = [
        Binding("left", "step(-1)", show=False),
        Binding("right", "step(1)", show=False),
        Binding("home", "go(0)", show=False),
        Binding("end", "go(-1)", show=False),
        Binding("space", "choose", show=False),
    ]

    class Moved(Message):
        """A choice was picked in the row: its pick counts now.

        Attributes:
            choices: The row.
        """

        def __init__(self, choices: Choices) -> None:
            """Make the message.

            Args:
                choices: The row.
            """
            super().__init__()
            self.choices = choices

    def __init__(self, items: Sequence[str], *, picked: int = 0, id: str | None = None) -> None:  # noqa: A002 - Textual's own name
        """Make the row.

        Args:
            items: What each choice says, safe to draw.
            picked: The one picked to begin with.
            id: The widget's id.
        """
        super().__init__(id=id)
        self.items = list(items)
        self.picked = picked
        self.shown = False

    def _layout(self, width: int) -> list[list[tuple[int, int]]]:
        """Lay the choices out in lines of a width: each line's choices, by index and column."""
        lines: list[list[tuple[int, int]]] = [[]]
        column = 0
        for index, item in enumerate(self.items):
            cells = len(item) + 2
            if lines[-1] and column + 1 + cells > max(width, 1):
                lines.append([])
                column = 0
            if lines[-1]:
                column += 1
            lines[-1].append((index, column))
            column += cells
        return lines

    def get_content_height(self, container: Any, viewport: Any, width: int) -> int:
        """As many lines as the choices take at the width."""
        return len(self._layout(width))

    def render(self) -> Text:
        """The choices, the pick in brackets while it counts.

        Returns:
            The lines.
        """
        text = Text()
        for number, line in enumerate(self._layout(self.size.width)):
            if number:
                text.append("\n")
            column = 0
            for index, start in line:
                text.append(" " * (start - column))
                item = self.items[index]
                if index == self.picked and self.shown:
                    text.append(f"[{item}]", style="bold reverse" if self.has_focus else "bold")
                elif index == self.picked and self.has_focus:  # Where the row is, not picked.
                    text.append(f" {item} ", style="reverse")
                else:
                    text.append(f" {item} ")
                column = start + len(item) + 2
        return text

    def action_step(self, delta: int) -> None:
        """Move the pick by some choices, not past either end."""
        self.pick(min(max(self.picked + delta, 0), len(self.items) - 1))

    def action_go(self, index: int) -> None:
        """Pick the first choice, or with -1 the last."""
        self.pick(index % len(self.items) if self.items else 0)

    def pick(self, index: int) -> None:
        """Pick a choice, and say so.

        Args:
            index: Its index.
        """
        self.picked = index
        self.refresh()
        self.post_message(self.Moved(self))

    def action_choose(self) -> None:
        """Pick the choice the row is on, as the first's, which no key moves to, needs."""
        self.pick(self.picked)

    def on_focus(self) -> None:
        """Draw the choice the row is on; the focus alone picks nothing, so passing through a
        row on the way to another, with ``tab``, changes no dates."""
        self.refresh()

    def on_blur(self) -> None:
        """Draw the pick without the focus's look."""
        self.refresh()

    def on_click(self, event: events.Click) -> None:
        """Pick the choice clicked, if one was."""
        lines = self._layout(self.size.width)
        if not 0 <= event.y < len(lines):
            return
        for index, start in lines[event.y]:
            if start <= event.x < start + len(self.items[index]) + 2:
                self.pick(index)
                return


@dataclass(frozen=True, slots=True)
class BulkChoice:
    """What the first step picked.

    Attributes:
        picked: The dates.
        action: What to do with the mail.
    """

    picked: DateRange
    action: Action


class BulkScreen(ModalScreen[None]):
    """Bulk operations' first step: the dates, then what to do (``B``).

    Attributes:
        label: Where the mail is, safe to draw, such as ``INBOX · Work``.
    """

    DEFAULT_CSS = _CSS.format(name="BulkScreen", border="$accent")

    BINDINGS = [
        Binding("escape", "close", "Cancel", show=False),
        Binding("enter", "next", "Next", show=False),
    ]

    def __init__(
        self,
        label: str,
        years: Sequence[tuple[int, int]],
        today: date,
        tz: tzinfo | None,
        *,
        counter: Callable[[DateRange], Awaitable[int]],
        review: Callable[[BulkChoice, threading.Event], bool],
        **options: Any,
    ) -> None:
        """Make the first step.

        Args:
            label: Where the mail is, safe to draw.
            years: The years of the folder's mail, newest first, each with how many messages.
            today: What day it is in the time zone, which the presets count from.
            tz: The time zone; None for the local one (D18).
            counter: Counts the messages a range picks, on the app's data thread.
            review: Asks the app for the review of what is picked, with an event that cancels it;
                says whether one is on its way.
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.label = label
        self._years = list(years)
        self._today = today
        self._tz = tz
        self._counter = counter
        self._review = review
        self._picked: DateRange | None = None
        self._why: str | None = None
        self._counted: int | None = None
        # The review on its way, by the event that cancels it; None while the step takes picks.
        self._reviewing: threading.Event | None = None
        self._focus_before: Widget | None = None

    def compose(self) -> Any:
        """Lay out the rows: years, presets, a custom range, the actions; then the count.

        Yields:
            The box.
        """
        with Vertical() as box:
            # As Text, never markup: the label names a folder (D20).
            box.border_title = Text(f"Bulk operations · {one_line(self.label)}")
            with Horizontal(classes="bulk-row"):
                yield Static(Text("By year"), classes="bulk-label")
                if self._years:
                    labels = [f"{year} ({number:,})" for year, number in self._years]
                    yield Choices(labels, id="bulk-years")
                else:
                    yield Static(Text("no mail with a date", style="dim"))
            with Horizontal(classes="bulk-row"):
                yield Static(Text("Presets"), classes="bulk-label")
                yield Choices([preset.value for preset in Preset], id="bulk-presets")
            with Horizontal(classes="bulk-row"):
                yield Static(Text("Custom"), classes="bulk-label")
                yield Static(Text("from"), classes="bulk-word")
                yield Input(placeholder="YYYY-MM-DD", max_length=10, id="bulk-from")
                yield Static(Text(" to"), classes="bulk-word")
                yield Input(placeholder="YYYY-MM-DD", max_length=10, id="bulk-to")
            with Horizontal(classes="bulk-row"):
                yield Static(Text("Then"), classes="bulk-label")
                yield Choices([action.value for action in ACTIONS], id="bulk-actions")
            with Horizontal(classes="bulk-foot"):
                yield Static(classes="bulk-count", id="bulk-count")
                yield Static(Text("esc cancel · enter next"), classes="bulk-keys")

    def on_mount(self) -> None:
        """Pick the newest year, else All, and show the actions' pick."""
        actions = self.query_one("#bulk-actions", Choices)
        actions.shown = True
        if self._years:
            first = self.query_one("#bulk-years", Choices)
            first.pick(0)
        else:
            first = self.query_one("#bulk-presets", Choices)
            first.pick(list(Preset).index(Preset.ALL))
        first.focus()

    def on_choices_moved(self, message: Choices.Moved) -> None:
        """A year or a preset picked counts now; the actions' pick changes no dates."""
        choices = message.choices
        if choices.id == "bulk-actions":
            return
        self._show_picks(choices)
        if choices.id == "bulk-years":
            year, _ = self._years[choices.picked]
            self._pick(year_range(year, self._tz))
        else:
            preset = list(Preset)[choices.picked]
            self._pick(preset_range(preset, self._today, self._tz))

    def _show_picks(self, counting: Choices | None) -> None:
        """Show the pick of the row whose dates count, and no other's but the actions'."""
        for each in self.query(Choices):
            if each.id != "bulk-actions":
                each.shown = each is counting
                each.refresh()

    def on_input_changed(self, message: Input.Changed) -> None:
        """The custom range counts once a day is typed: from one, to the other, or both."""
        del message
        self._show_picks(None)
        first = self.query_one("#bulk-from", Input).value.strip()
        last = self.query_one("#bulk-to", Input).value.strip()
        if not first and not last:
            self._pick(None, "Type a day, or pick a year or a preset.")
            return
        try:
            days = [date.fromisoformat(value) if value else None for value in (first, last)]
            self._pick(custom_range(days[0], days[1], self._tz))
        except ValueError as error:
            why = str(error) if "before the first" in str(error) else "a day is YYYY-MM-DD"
            self._pick(None, f"Custom range: {why}.")

    def on_input_submitted(self, message: Input.Submitted) -> None:
        """``Enter`` in a custom day goes on, as anywhere else."""
        del message
        self.action_next()

    def _pick(self, picked: DateRange | None, why: str | None = None) -> None:
        """Count what the dates pick, on the app's data thread, or say why there are none."""
        self._picked, self._why, self._counted = picked, why, None
        self._show_count()
        if picked is not None:
            self.run_worker(
                later(self._count, picked), group="bulk-count", exclusive=True, exit_on_error=False
            )

    async def _count(self, picked: DateRange) -> None:
        """Count the messages a range picks, and show it, unless the pick moved meanwhile."""
        try:
            number = await self._counter(picked)
        except Exception as error:  # Shown on the screen, never as a traceback.
            if picked is self._picked:
                self._why = one_line(f"Can't count the mail: {error}")
                self._picked = None
                self._show_count()
            return
        if picked is self._picked:
            self._counted = number
            self._show_count()

    def _show_count(self) -> None:
        """Say how many messages the dates pick, or why none are; or, while their review is on
        its way, that it is."""
        line = self.query_one("#bulk-count", Static)
        if self._reviewing is not None and self._picked is not None:
            line.update(Text(f"Reviewing… {self._picked.words}", style="bold"))
        elif self._picked is None:
            line.update(Text(self._why or "", style="bold"))
        elif self._counted is None:
            line.update(Text(f"Counting… {self._picked.words}", style="dim"))
        else:
            line.update(Text(f"{count(self._counted, 'email')} selected: {self._picked.words}"))

    @property
    def choice(self) -> BulkChoice | None:
        """What is picked now: the dates and the action; None when no dates are."""
        if self._picked is None:
            return None
        action = ACTIONS[self.query_one("#bulk-actions", Choices).picked]
        return BulkChoice(self._picked, action)

    def action_next(self) -> None:
        """Ask for the review of what is picked, and wait for it with the step inert, saying
        "Reviewing…": no pick changes, and ``Enter`` does nothing, until the review shows, so it
        is of what the step shows (#15's review). With nothing picked, or a review on its way,
        ring the bell."""
        choice = self.choice
        if choice is None or self._reviewing is not None:
            self.app.bell()
            return
        cancel = threading.Event()
        self._reviewing = cancel
        self._focus_before = self.app.focused
        self._inert(True)
        self._show_count()
        if not self._review(choice, cancel):  # The app has another review on its way.
            self._taking_picks()
            self.app.bell()

    def action_close(self) -> None:
        """Close, with nothing done. A review on its way is cancelled: its login isn't sent, if
        it hasn't been, and it never shows."""
        if self._reviewing is not None:
            self._reviewing.set()
        self.dismiss(None)

    def on_screen_resume(self) -> None:
        """Back from the review, the step takes picks again."""
        if self._reviewing is not None:
            self._taking_picks()

    def _taking_picks(self) -> None:
        """Take picks again, with the focus where it was."""
        self._reviewing = None
        self._inert(False)
        self._show_count()
        if self._focus_before is not None and self._focus_before.is_attached:
            self._focus_before.focus()
        self._focus_before = None

    def _inert(self, inert: bool) -> None:
        """Make the rows take no keys, or take them again."""
        for widget in self.query("Choices, Input"):
            widget.disabled = inert


@dataclass(frozen=True, slots=True)
class Started:
    """What the review was told to start with.

    Attributes:
        verify: How archive & delete checks each copy: HASH, or REFETCH as well.
    """

    verify: str = HASH


#: What the review says to type before a delete action starts.
CONFIRM_WORD = "DELETE"


class ReviewScreen(Confirmation[Started | None]):
    """Bulk operations' second step, and ``D``'s: the dry run, then ``DELETE`` typed to start a
    delete action, or ``Enter`` to start Archive; ``Esc`` goes back.

    Attributes:
        review: The dry run.
    """

    DEFAULT_CSS = _CSS.format(name="ReviewScreen", border="$error")

    BINDINGS = [
        Binding("escape", "back", "Back", show=False),
        Binding("enter", "start", "Start", show=False),
    ]

    def __init__(self, review: Review, glyphs: Glyphs, **options: Any) -> None:
        """Make the review.

        Args:
            review: The dry run.
            glyphs: The glyph set, whose marks of the states the counts show.
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.review = review
        self._glyphs = glyphs
        self._started = False  # Whether it has been answered: started, or sent back.

    @property
    def _asks_to_type(self) -> bool:
        """Whether it starts once DELETE is typed: a delete action that can start."""
        return self.review.action in DELETES and self.review.startable

    def compose(self) -> Any:
        """Lay out the counts, where server copies go, the checks, and how to start.

        Yields:
            The box.
        """
        review = self.review
        title = [review.action.value, review.words, review.request.label]
        with Vertical() as box:
            # As Text, never markup: the label names a folder (D20).
            box.border_title = Text(one_line(" · ".join(part for part in title if part)))
            for line, classes in self._lines():
                yield Static(line, classes=classes)
            if review.action is Action.ARCHIVE_DELETE and review.startable:
                with Horizontal(classes="bulk-row"):
                    yield Static(Text("Verify"), classes="bulk-label")
                    yield Static(Text("always re-read from disk · "), classes="bulk-word")
                    yield Checkbox("re-fetch from the server", id="review-refetch")
            with Horizontal(classes="bulk-foot"):
                if self._asks_to_type:
                    yield Static(Text(f"Type {CONFIRM_WORD} to start:"), classes="bulk-word")
                    yield Input(max_length=len(CONFIRM_WORD) + 4, id="review-confirm")
                yield Static(classes="bulk-count", id="review-said")
                keys = "esc back" if self._asks_to_type or not review.startable else None
                yield Static(Text(keys or "enter start · esc back"), classes="bulk-keys")

    def _lines(self) -> list[tuple[Text, str]]:
        """What the review says, line by line, each with its class.

        Returns:
            The lines.
        """
        review = self.review
        if review.problem is not None:
            return [(Text(one_line(review.problem)), "bulk-warning")]
        places = self._glyphs.places
        vault, server = places[Place.IN_VAULT], places[Place.SERVER_ONLY]
        only = places[Place.ONLY_COPY]
        said: list[tuple[str, str]] = []
        if review.plain is not None:
            plain = review.plain
            said.append(
                (f"{count(plain.messages, 'email')} · {size(plain.size)} on the server", "")
            )
            if plain.in_vault:
                # Mail in Trash is still on the server: only copy once Trash is emptied, unless
                # the account expunges (D9, invariant 3; D10).
                then = (
                    f"as {only} only copy at once"
                    if review.server_delete == EXPUNGE
                    else f"with server copy in Trash; {only} only copy once Trash is emptied"
                )
                said.append(
                    (f"  {vault} {plain.in_vault:,} in your vault: each stays there, {then}", "")
                )
            if plain.not_in_vault:
                said.append(
                    (
                        f"  {server} {plain.not_in_vault:,} not in your vault: Delete keeps no "
                        "copy of them",
                        "bulk-warning",
                    )
                )
        elif review.plan is not None:
            plan = review.plan
            said.append(
                (f"{count(plan.pending, 'email')} · {size(plan.pending_bytes)} on the server", "")
            )
            archive = review.action is Action.ARCHIVE
            checked = "" if archive else ": each checked against the server first"
            archived = "will be archived" + ("" if archive else " and verified first")
            if plan.in_vault:
                said.append((f"  {vault} {plan.in_vault:,} already in your vault{checked}", ""))
            if plan.server_only:
                said.append((f"  {server} {plan.server_only:,} {archived}", ""))
            if plan.removed:
                stay = "are left out" if archive else "stay on the server"
                said.append((f"  {plan.removed:,} you removed from your vault {stay}", ""))
        lines = [(Text(words), classes) for words, classes in said]
        if lines:
            lines[0][0].stylize("bold")
        return lines + [(Text(words), classes) for words, classes in self._what_happens()]

    def _what_happens(self) -> list[tuple[str, str]]:
        """What happens to the mail once started, or why nothing can be."""
        review = self.review
        places = self._glyphs.places
        vault, only = places[Place.IN_VAULT], places[Place.ONLY_COPY]
        if review.messages == 0:
            if review.action is Action.ARCHIVE and review.plan is not None and review.plan.in_vault:
                return [("Nothing to archive: your vault holds all of it already.", "bulk-warning")]
            verb = review.action.value.lower()
            return [(f"Nothing to {verb}: the last sync found no such mail here.", "bulk-warning")]
        if review.action is Action.ARCHIVE:
            return [("Nothing leaves the server.", "")]
        said: list[tuple[str, str]] = []
        if review.action is Action.ARCHIVE_DELETE:
            if review.server_delete == EXPUNGE:
                said.append((f"Then {only} only copy at once: {review.messages:,}", ""))
            else:
                said.append(
                    (
                        f"Then {vault} with server copy in Trash; {only} only copy once Trash is "
                        f"emptied: {review.messages:,}",
                        "",
                    )
                )
        said.append((self._where(), ""))
        if review.refused is not None:
            said.append(
                (
                    f"Deleting is disabled here: {one_line(review.refused)}. Archive still "
                    "saves the mail to your vault.",
                    "bulk-warning",
                )
            )
        elif review.action is Action.DELETE:
            said.append(("Each is written down in your vault's deleted-mail bin.", ""))
        else:
            said.append(
                (
                    "A message whose server copy changed since it was archived fails the check, "
                    "and stays on the server.",
                    "",
                )
            )
        return said

    def _where(self) -> str:
        """Say where the server's copies go."""
        review = self.review
        if review.server_delete == EXPUNGE:
            return "Server copies are expunged: gone from the server for good."
        where = one_line(review.trash or "Trash")
        words = f"Server copies go to {where}, still on the server until it is emptied."
        if review.overridden:
            words += " On Gmail, deleting moves mail to Trash, whatever server_delete says."
        return words

    def on_mount(self) -> None:
        """Put the focus where the start is typed."""
        if self._asks_to_type:
            self.query_one("#review-confirm", Input).focus()

    def on_input_submitted(self, message: Input.Submitted) -> None:
        """``Enter`` after the word starts it."""
        del message
        self.action_start()

    def action_start(self) -> None:
        """Start, once DELETE is typed for a delete action, and what the review shows can have
        been read; else ring the bell and say why not. Only once: a second ``Enter`` in the same
        read, after the first has started it, does nothing, rather than dismiss another screen."""
        if self._started or not self.is_active:
            return
        review = self.review
        if not review.startable:
            self.app.bell()
            return
        if self._asks_to_type:
            typed = self.query_one("#review-confirm", Input).value.strip()
            if typed != CONFIRM_WORD:
                self.app.bell()
                said = self.query_one("#review-said", Static)
                said.update(Text(f" Type {CONFIRM_WORD}, in capitals.", style="bold"))
                return
        if not self.ready():
            return
        verify = HASH
        refetch = self.query("#review-refetch")
        if review.action is Action.ARCHIVE_DELETE and refetch:
            verify = REFETCH if self.query_one("#review-refetch", Checkbox).value else HASH
        self._started = True
        self.dismiss(Started(verify))

    def action_back(self) -> None:
        """Go back a step, with nothing sent; not once started."""
        if self._started or not self.is_active:
            return
        self._started = True
        self.dismiss(None)
