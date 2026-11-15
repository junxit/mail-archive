"""The reader pane: the chosen message's state banner, headers, body, links and attachments
(docs/PLAN.md §6.1).

**What it shows.** At once, the row's banner and headers. Then, once the app has opened the
message (:mod:`mail_archive.core.opening`, on a thread worker), its headers as the message
gives them, its body with quotes and signature folded
(:class:`~mail_archive.tui.widgets.body.MessageBody`), its numbered links and its
attachments; or why it can't be opened, such as that it isn't available offline. The banner
says where the message lives, in D10's words, with a hint of what can be done, such as
``e archive`` while it is server only (#29's action, by its key in effect), and where the copy
shown came from: the vault, the On Demand cache, or the server.

**Keys** are scoped to this pane (D11): ``Enter`` and ``space`` open or close every fold. From
here or from the list, ``1``-``9`` open a link, ``L`` lists them all, ``o`` saves an attachment
and ``V`` shows the source. A link opens only once its full target has been shown and
confirmed (:mod:`~mail_archive.tui.screens.links`); an attachment is written only where the
user confirms, and never over a file (:mod:`~mail_archive.tui.screens.attachments`).

Every string from mail is drawn through ``one_line()`` or ``safe_text()`` as Rich ``Text``,
never as markup (D20).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import tzinfo
from functools import partial
from pathlib import Path
from typing import Any

from rich.style import Style
from rich.text import Text
from textual.containers import VerticalScroll
from textual.widgets import Static

from mail_archive.core.listing import Details, Row
from mail_archive.core.mime import Attachment, Headers, Link, Part, Rendered, link_target
from mail_archive.core.opening import Opened, Origin
from mail_archive.core.state import Place
from mail_archive.tui.keys import KeyTable, display
from mail_archive.tui.screens.attachments import (
    SaveAttachment,
    downloads,
    shown_path,
    suggestions,
)
from mail_archive.tui.screens.attachments import describe as describe_attachment
from mail_archive.tui.screens.links import ConfirmLink, LinkList, open_in_browser
from mail_archive.tui.screens.links import describe as describe_link
from mail_archive.tui.screens.source import SourceScreen, source_lines
from mail_archive.tui.text import NO_SENDER, banner, full_date, mailbox, one_line, subject
from mail_archive.tui.theme import STATE_COLORS, UNICODE, Glyphs, color
from mail_archive.tui.widgets.body import MessageBody

#: Where the copy shown came from, for the banner.
ORIGINS = {
    Origin.VAULT: "opened from your vault",
    Origin.CACHE: "opened from this computer's cache",
    Origin.SERVER: "fetched from the server",
}

#: The hints each place's banner gives, as an action's name and what it does: shown while the
#: key table has keys for the action, as archiving (#29) has, and archive & delete (#15) will.
HINTS: dict[Place, tuple[tuple[str, str], ...]] = {
    Place.SERVER_ONLY: (("archive", "archive"), ("archive_and_delete", "archive & delete")),
    Place.IN_VAULT: (),
    Place.ONLY_COPY: (),
}


@dataclass(frozen=True, slots=True)
class Loaded:
    """A message opened and read.

    Attributes:
        opened: Its bytes, and where they came from.
        rendered: What the reader shows of it.
    """

    opened: Opened
    rendered: Rendered


@dataclass(frozen=True, slots=True)
class Problem:
    """Why a message couldn't be opened.

    Attributes:
        message: Why, in a few words. It can quote a server: untrusted text (D20).
        offline: Whether that is because the server can't be reached, for mail that isn't in
            the vault.
    """

    message: str
    offline: bool = False


class ReaderPane(VerticalScroll):
    """The chosen message.

    Attributes:
        keys: The keys in effect, for the hints.
        row: The message shown, or None.
        loaded: The message, once opened; None until then, or when it couldn't be.
        problem: Why it couldn't be opened, if it couldn't.
    """

    DEFAULT_CSS = """
    ReaderPane { padding: 0 1; }
    ReaderPane > #reader-banner { margin-bottom: 1; }
    ReaderPane > #reader-headers { margin-bottom: 1; }
    ReaderPane > #reader-note { color: $text-muted; }
    ReaderPane > #reader-body { height: auto; }
    ReaderPane > #reader-links { margin-bottom: 1; }
    """

    #: What the pane says while no message is chosen.
    EMPTY = "Select an email to read."

    def __init__(
        self,
        *,
        keys: KeyTable | None = None,
        tz: tzinfo | None = None,
        glyphs: Glyphs = UNICODE,
        **options: Any,
    ) -> None:
        """Make an empty pane.

        Args:
            keys: The keys in effect; the defaults when None.
            tz: The zone dates are shown in; None for the local one.
            glyphs: The glyph set.
            **options: Textual's widget options.
        """
        super().__init__(**options)
        self.keys = keys if keys is not None else KeyTable.from_config({})
        self._tz = tz
        self.glyphs = glyphs
        self.row: Row | None = None
        self.loaded: Loaded | None = None
        self.problem: Problem | None = None
        self._details: Details | None = None
        self._folder: str | None = None

    def compose(self) -> Any:
        """Lay out the banner, the headers, a note, the body, the links and the attachments.

        Yields:
            The parts.
        """
        yield Static(Text(self.EMPTY, style="dim"), id="reader-banner")
        yield Static(Text(), id="reader-headers")
        yield Static(Text(), id="reader-note")
        body = MessageBody((), id="reader-body")
        body.display = False
        yield body
        yield Static(Text(), id="reader-links")
        yield Static(Text(), id="reader-attachments")

    # --- What it shows ----------------------------------------------------------------------

    def show(self, row: Row | None, details: Details | None, folder: str | None = None) -> None:
        """Show a message's banner and headers, or nothing; another message's body goes.

        Args:
            row: The message's row in the list.
            details: Its headers from the cache, once read.
            folder: Where it is, such as ``INBOX · Personal``, already safe to draw.
        """
        new = row is not self.row
        self.row = row
        self._details = details
        self._folder = folder
        if new:
            self.loaded = None
            self.problem = None
            self._draw_body()
        if row is None:
            self.border_title = None
            self.query_one("#reader-banner", Static).update(Text(self.EMPTY, style="dim"))
            self.query_one("#reader-headers", Static).update(Text())
            self._note(Text())
            return
        self._draw_banner()
        self._draw_headers()
        if new:
            self.scroll_home(animate=False)

    def redraw(self) -> None:
        """Draw the banner again, where the pane is scrolled to, as after the theme or the glyph
        set changed: it is the one part drawn with their colors and glyphs, which the rest of
        the pane takes from its styles."""
        self._draw_banner()

    def opening(self, row: Row, *, fetching: bool) -> None:
        """Say that the message is being opened, or fetched from the server.

        Args:
            row: The message.
            fetching: Whether it has to come from the server, or the cache.
        """
        if row is self.row and self.loaded is None and self.problem is None:
            words = "Fetching from the server…" if fetching else "Opening…"
            self._note(Text(words, style="dim italic"))

    def show_body(self, row: Row, result: Loaded | Problem | None) -> None:
        """Show what opening a message gave: its body, links and attachments, or why not.

        Args:
            row: The message.
            result: What opening it gave; None when it was skipped.
        """
        if row is not self.row or result is None:
            return
        if isinstance(result, Problem):
            self.loaded, self.problem = None, result
        else:
            self.loaded, self.problem = result, None
        self._draw_banner()
        self._draw_headers()
        self._draw_body()

    @property
    def links(self) -> tuple[Link, ...]:
        """The open message's links, by number."""
        return self.loaded.rendered.links if self.loaded is not None else ()

    @property
    def attachments(self) -> tuple[Attachment, ...]:
        """The open message's attachments."""
        return self.loaded.rendered.attachments if self.loaded is not None else ()

    def _note(self, text: Text) -> None:
        """Say something above the body, or nothing, which takes no line."""
        note = self.query_one("#reader-note", Static)
        note.update(text)
        note.display = bool(text.plain.strip())

    def _hint(self, name: str) -> str:
        """An action's first key, as the hints show it, or empty when it has none."""
        keys = self.keys.keys_for(name)
        return display(keys[0]) if keys else ""

    def _draw_banner(self) -> None:
        """The state's glyph and words, then the hints and where the copy shown came from."""
        row = self.row
        if row is None:
            return
        state = row.state
        shade = color(self, STATE_COLORS[state.place])
        line = Text()
        line.append(f"{self.glyphs.places[state.place]} ", style=shade + Style(bold=True))
        line.append(banner(state), style=shade)
        if state.backup:
            line.append(f" {self.glyphs.backup}", style=color(self, "state-backup"))
        notes = [
            f"{key} {words}" for name, words in HINTS[state.place] if (key := self._hint(name))
        ]
        if self.loaded is not None:
            notes.append(ORIGINS[self.loaded.opened.origin])
        if notes:
            line.append("\n  " + "   ".join(notes), style="dim")
        self.query_one("#reader-banner", Static).update(line)

    def _draw_headers(self) -> None:
        """The headers: the message's own once opened, else the cache's."""
        row = self.row
        if row is None:
            return
        if self.loaded is not None:
            headers = self.loaded.rendered.headers
            title = subject(headers.subject or (self._details.subject if self._details else None))
            drawn = _parsed_headers(row, headers, self._folder, self._tz)
        else:
            title = subject(self._details.subject if self._details is not None else row.subject)
            drawn = _headers(row, self._details, self._folder, self._tz)
        self.border_title = Text(title)
        self.query_one("#reader-headers", Static).update(drawn)

    def _draw_body(self) -> None:
        """The body, links and attachments of the message opened; or why it couldn't be.

        The body's widgets stay, hidden while no body shows, and the next message's blocks
        reuse them (:meth:`MessageBody.show`): going from message to message makes and
        removes no widget unless the blocks differ in kind, which keeps the UI thread's work
        for each small."""
        body = self.query_one("#reader-body", MessageBody)
        links = self.query_one("#reader-links", Static)
        attachments = self.query_one("#reader-attachments", Static)
        links.update(Text())
        attachments.update(Text())
        if self.problem is not None or self.loaded is None:
            body.display = False
            self._note(_problem_text(self.problem) if self.problem is not None else Text())
            return
        rendered = self.loaded.rendered
        self._note(self._notes(rendered))
        body.show(rendered.blocks)
        body.display = bool(rendered.blocks)
        links.update(self._links_text(rendered.links))
        attachments.update(self._attachments_text(rendered.attachments))

    def _notes(self, rendered: Rendered) -> Text:
        """What the reader says about the body: where it came from, and what is missing."""
        notes = []
        if rendered.shown is Part.HTML:
            notes.append("From its HTML part: images and other remote content aren't loaded.")
        elif rendered.shown is Part.NONE:
            notes.append("This message has no text to show.")
        if rendered.truncated:
            source = self._hint("view_source")
            more = f": {source} shows its source" if source else ""
            notes.append(f"It's too long to show in full{more}.")
        text = Text("\n".join(notes), style="dim")
        if notes:
            text.append("\n")
        return text

    def _links_text(self, links: Sequence[Link]) -> Text:
        """The footnote list of the body's links."""
        if not links:
            return Text()
        text = Text("Links", style="bold")
        keys = self.keys.keys_for("open_link")
        hints = []
        if keys:
            hints.append(f"{self.keys.shown('open_link')} open one")
        if listing := self._hint("list_links"):
            hints.append(f"{listing} lists them")
        if hints:
            text.append("   " + " · ".join(hints), style="dim")
        for link in links:
            text.append("\n")
            text.append_text(describe_link(link))
        return text

    def _attachments_text(self, attachments: Sequence[Attachment]) -> Text:
        """The list of the message's attachments."""
        if not attachments:
            return Text()
        text = Text("Attachments", style="bold")
        if key := self._hint("save_attachment"):
            text.append(f"   {key} saves one", style="dim")
        for attachment in attachments:
            text.append("\n@ ")
            text.append_text(describe_attachment(attachment))
        return text

    # --- What its keys do -------------------------------------------------------------------

    def toggle_folds(self) -> None:
        """Open every fold of the body, or close them all once all are open."""
        body = self.query_one("#reader-body", MessageBody)
        if not body.display or not body.toggle_folds():
            self.app.bell()

    def open_link(self, number: int | None = None) -> None:
        """Open a link, by its number, once its target is confirmed; with no number, list them.

        Args:
            number: The link's number.
        """
        links = self.links
        if not links:
            self.app.notify("This message has no links.", markup=False)
            return
        if number is None:
            self.list_links()
            return
        link = next((each for each in links if each.number == number), None)
        if link is None:
            count = len(links)
            has = f"{count} link{'' if count == 1 else 's'}"
            self.app.notify(f"This message has no link {number}: it has {has}.", markup=False)
            return
        self._confirm(link)

    def list_links(self) -> None:
        """List every link, each to open once its target is confirmed."""
        links = self.links
        if not links:
            self.app.notify("This message has no links.", markup=False)
            return
        self.app.push_screen(LinkList(links), callback=self._chosen)

    def _chosen(self, link: Link | None) -> None:
        if link is not None:
            self._confirm(link)

    def _confirm(self, link: Link) -> None:
        """Show a link's full target, and open it only if the user says so."""
        self.app.push_screen(ConfirmLink(link), callback=partial(self._confirmed, link))

    def _confirmed(self, link: Link, yes: bool | None) -> None:
        target = link_target(link.url)
        if yes and target is not None:
            self.run_worker(
                partial(self._browse, target), thread=True, group="browser", exit_on_error=False
            )

    def _browse(self, target: str) -> None:
        """Hand a confirmed link to the browser, on a thread worker."""
        if not open_in_browser(target):
            self.app.call_from_thread(
                self.app.notify, "The browser didn't take the link.", severity="warning"
            )

    def save_attachment(self) -> None:
        """Ask which attachment to save, and where; nothing is written until the user says."""
        if self.loaded is None:
            self.app.notify("Open a message first: this one isn't open.", markup=False)
            return
        attachments = self.attachments
        if not attachments:
            self.app.notify("This message has no attachments.", markup=False)
            return
        self.run_worker(
            partial(self._prepare_save, self.loaded.opened.raw, attachments),
            thread=True,
            group="attachments",
            exit_on_error=False,
        )

    def _prepare_save(self, raw: bytes, attachments: tuple[Attachment, ...]) -> None:
        """Find where each attachment would go, on a thread worker, then ask."""
        suggested = suggestions(downloads(), attachments)
        self.app.call_from_thread(self._ask_save, raw, attachments, suggested)

    def _ask_save(
        self, raw: bytes, attachments: tuple[Attachment, ...], suggested: dict[int, Path]
    ) -> None:
        if self.loaded is not None and self.loaded.opened.raw is raw:
            dialog = SaveAttachment(raw, attachments, suggested)
            self.app.push_screen(dialog, callback=self._saved)

    def _saved(self, path: Path | None) -> None:
        if path is not None:
            self.app.notify(f"Saved {one_line(shown_path(path))}", markup=False)

    def view_source(self) -> None:
        """Show the message's raw source."""
        if self.loaded is None:
            self.app.notify("Open a message first: this one isn't open.", markup=False)
            return
        loaded = self.loaded
        self.run_worker(
            partial(self._prepare_source, loaded), thread=True, group="source", exit_on_error=False
        )

    def _prepare_source(self, loaded: Loaded) -> None:
        """Make the source safe to draw, on a thread worker, then show it."""
        lines = source_lines(loaded.opened.raw)
        self.app.call_from_thread(
            self.app.push_screen, SourceScreen(lines, loaded.rendered.headers.subject)
        )


def _problem_text(problem: Problem) -> Text:
    """Say why a message couldn't be opened."""
    why = one_line(problem.message).strip()
    if problem.offline:
        return Text(
            f"Not available offline: this message isn't in your vault, and {why}.\n"
            "Archived mail opens without a connection.\n",
            style="bold",
        )
    return Text(f"Can't open this message: {why}.\n", style="bold")


def _headers(row: Row, details: Details | None, folder: str | None, tz: tzinfo | None) -> Text:
    """Lay out a message's headers from the cache: From, To, Cc, Date and Subject; the Date
    header is the sender's own claim (D18), and the time the server received it stands in for a
    missing one."""
    lines: list[tuple[str, str]] = []
    if details is None:
        lines.append(("From", mailbox(row.from_name, row.from_address)))
        lines.append(("Subject", subject(row.subject)))
    else:
        lines.append(("From", mailbox(details.from_name, details.from_address)))
        to = ", ".join(filter(None, (mailbox(name, address) for name, address in details.to)))
        cc = ", ".join(filter(None, (mailbox(name, address) for name, address in details.cc)))
        if to:
            lines.append(("To", to))
        if cc:
            lines.append(("Cc", cc))
        if not to and not cc and details.recipients:
            lines.append(("To, Cc", one_line(details.recipients)))
        if details.date is not None:
            lines.append(("Date", full_date(details.date, tz)))
        elif row.date is not None:
            lines.append(("Received", full_date(row.date, tz)))
        lines.append(("Subject", subject(details.subject)))
    return _lay_out(lines, folder)


def _parsed_headers(row: Row, headers: Headers, folder: str | None, tz: tzinfo | None) -> Text:
    """Lay out the headers the message itself gives: From, To, Cc, Date and Subject (D18)."""
    lines: list[tuple[str, str]] = []
    sender = ", ".join(filter(None, (mailbox(name, address) for name, address in headers.sender)))
    lines.append(("From", sender or NO_SENDER))
    to = ", ".join(filter(None, (mailbox(name, address) for name, address in headers.to)))
    cc = ", ".join(filter(None, (mailbox(name, address) for name, address in headers.cc)))
    if to:
        lines.append(("To", to))
    if cc:
        lines.append(("Cc", cc))
    if headers.date is not None:
        lines.append(("Date", full_date(headers.date, tz)))
    elif row.date is not None:
        lines.append(("Received", full_date(row.date, tz)))
    lines.append(("Subject", subject(headers.subject)))
    return _lay_out(lines, folder)


def _lay_out(lines: list[tuple[str, str]], folder: str | None) -> Text:
    """Lay out headers, a name and a value a line, and where the message is."""
    if folder:
        lines.append(("Folder", folder))
    text = Text()
    for number, (name, value) in enumerate(lines):
        if number:
            text.append("\n")
        text.append(f"{name}: ", style="bold")
        text.append(value)
    return text
