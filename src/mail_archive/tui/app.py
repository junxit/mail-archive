"""The Textual app: accounts and folders, the message list, and the reader (docs/PLAN.md §6.1).

**Layout.** The header (``DEMO`` in a demo run), then three panes side by side: the sidebar
(:mod:`~mail_archive.tui.widgets.sidebar`), the list with its header
(:mod:`~mail_archive.tui.widgets.message_list`, :mod:`~mail_archive.tui.widgets.list_header`),
and the reader (:mod:`~mail_archive.tui.widgets.reader`), then the status bar
(:mod:`~mail_archive.tui.widgets.status_bar`).

**Data.** Nothing here reads the disk on the UI thread (D6):
:class:`~mail_archive.tui.data.MailData` reads the header cache and the vault on a thread
worker of its own, through :mod:`mail_archive.core.listing`, and the widgets await what they
ask of it.

**Keys.** Every key is the key table's (:mod:`~mail_archive.tui.keys`), with the config's
``[keys]`` applied (D11): the app binds each action's keys itself, and calls the focused pane,
so an override applies everywhere. Textual has no chords, so the app has a small chord
handler: after a chord's first key, the status bar shows it, and the next key within
:data:`~mail_archive.tui.keys.CHORD_TIMEOUT` seconds picks the action. ``?`` shows the keys in
effect, and the command palette (``ctrl+p``) every action.

**Signals.** SIGTERM and SIGHUP, which closing a terminal window sends, ask the app to exit, so
Textual restores the terminal first. Once the app has stopped, the signals' own handlers come
back, such as the demo's, which removes its directory (#5), and the run then ends by the
signal: :attr:`MailArchiveApp.signalled` tells the command line which. A second SIGTERM ends
the run at once; a second SIGHUP, which zsh sends as its window closes, is ignored.

**Seams for what follows.** #29 runs archiving, search and sync through
:attr:`MailArchiveApp.data`, with its own work on thread workers, and shows progress with
:meth:`~mail_archive.tui.widgets.status_bar.StatusBar.set_progress`; its search box fills the
list. #30 adds themes and glyph sets beside :data:`~mail_archive.tui.theme.DARK` and
:data:`~mail_archive.tui.theme.UNICODE`, and screens beside the keys screen. #8 fills the
reader below its headers, with keys of its own.
"""

import asyncio
import signal
from collections.abc import Callable
from datetime import UTC, datetime, tzinfo
from typing import Any, ClassVar

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingsMap, BindingType
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import Header

from mail_archive.backends import Backends
from mail_archive.config import Account, Config
from mail_archive.core import listing
from mail_archive.core.listing import Folder, Row, Scope
from mail_archive.tui.commands import ActionCommands
from mail_archive.tui.data import DataUnavailable, MailData
from mail_archive.tui.keys import BY_NAME, CHORD_TIMEOUT, KeyTable, display
from mail_archive.tui.screens.help import HelpScreen
from mail_archive.tui.text import one_line
from mail_archive.tui.theme import DARK, UNICODE, variable_defaults
from mail_archive.tui.widgets.list_header import ListHeader
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.sidebar import AccountFolders, ScopeSwitch, Sidebar
from mail_archive.tui.widgets.status_bar import StatusBar

#: The signals the app takes while it runs: SIGTERM, and SIGHUP, which closing a terminal sends.
SIGNALS = (signal.SIGTERM, signal.SIGHUP)

#: The panes, left to right, as ``h``, ``l`` and ``tab`` move between them.
PANES = ("sidebar", "messages", "reader")

#: The folder each "go to" action finds in the account: its INBOX, or the SPECIAL-USE one.
_ROLES = {"inbox": None, "sent": "\\Sent", "drafts": "\\Drafts"}


class MainScreen(Screen[None], inherit_bindings=False):
    """The main screen. It binds no keys of its own, not even Textual's tab and shift+tab, so
    the key table's are the only ones."""

    AUTO_FOCUS = "MessageList"


class MailArchiveApp(App[None]):
    """The mail-archive terminal app.

    Attributes:
        backends: What the app works on: the run's config file, app data dir and vault, its
            passwords and its sessions, which with ``--demo`` are the demo mailbox's. The app
            reaches them only through this.
        config: The run's config, read before the app starts.
        keys: The keys in effect.
        data: The header cache and the vault, read on a thread of their own.
        glyphs: The glyph set.
        scope: Which of a folder's rows the list shows.
        folder: The folder the list shows, or None.
        signalled: The signal that ended the app, SIGTERM or SIGHUP, or None.
        chord_timeout: How long a chord's second key may take, in seconds.
    """

    TITLE = "mail-archive"
    CSS = """
    #panes { height: 1fr; }
    #sidebar-pane, #list-pane, #reader {
        height: 1fr; border: round $panel; border-title-color: $text-muted;
    }
    #sidebar-pane { width: 30; }
    #list-pane, #reader { width: 1fr; }
    #sidebar-pane:focus-within, #list-pane:focus-within, #reader:focus {
        border: round $accent; border-title-color: $text;
    }
    #sidebar { height: 1fr; }
    #messages { height: 1fr; }
    """
    COMMANDS: ClassVar[set[Any]] = {ActionCommands}
    BINDINGS: ClassVar[list[BindingType]] = []

    def __init__(
        self,
        backends: Backends,
        config: Config,
        *,
        now: Callable[[], datetime] | None = None,
        tz: tzinfo | None = None,
    ) -> None:
        """Create the app.

        Args:
            backends: What the app works on, from the command line.
            config: The run's config.
            now: The clock; the real one when None. Tests fix it.
            tz: The zone dates are shown in; None for the local one (D18).
        """
        super().__init__()
        self.backends = backends
        self.config = config
        self.keys = KeyTable.from_config(config.keys)
        self.data = MailData(backends.data_dir, config.vault, check_mounts=backends.check_mounts)
        self.glyphs = UNICODE
        self.scope = Scope.ALL
        self.folder: Folder | None = None
        self.signalled: int | None = None
        self.chord_timeout = CHORD_TIMEOUT
        self._now = now if now is not None else (lambda: datetime.now(UTC))
        self._tz = tz
        self._accounts: list[AccountFolders] = []
        self._chord: str | None = None
        self._chord_timer: Timer | None = None
        self._taken: dict[int, Any] = {}
        # Every key is the key table's, Textual's own command palette key included.
        self._bindings = BindingsMap(self._key_bindings())
        self.register_theme(DARK)
        self.theme = DARK.name
        if backends.demo:
            self.sub_title = "DEMO"

    def _key_bindings(self) -> list[Binding]:
        """Bind every key of the key table: each action's own, and each chord's first key."""
        bindings = [
            Binding(
                key,
                name,
                BY_NAME[name].description,
                show=False,
                priority=BY_NAME[name].priority,
                id=name,
            )
            for key, name in self.keys.singles
        ]
        bindings += [
            Binding(first, f"chord({first!r})", "The first key of a chord", show=False)
            for first in self.keys.chords
        ]
        bindings.append(Binding("ctrl+c", "help_quit", show=False, system=True))
        return bindings

    def get_default_screen(self) -> Screen[Any]:
        """The main screen, which binds nothing of its own."""
        return MainScreen(id="_default")

    def get_theme_variable_defaults(self) -> dict[str, str]:
        """The semantic colors, for a theme that doesn't set them."""
        return {**super().get_theme_variable_defaults(), **variable_defaults()}

    def compose(self) -> ComposeResult:
        """Lay out the header, the three panes and the status bar.

        Yields:
            The app's widgets, top to bottom.
        """
        yield Header()
        with Horizontal(id="panes"):
            with Vertical(id="sidebar-pane"):
                yield Sidebar(id="sidebar")
                yield ScopeSwitch(id="scope")
            with Vertical(id="list-pane"):
                yield ListHeader(now=self._now, tz=self._tz, glyphs=self.glyphs, id="list-header")
                yield MessageList(
                    self.data, now=self._now, tz=self._tz, glyphs=self.glyphs, id="messages"
                )
            yield ReaderPane(tz=self._tz, glyphs=self.glyphs, id="reader")
        yield StatusBar(glyphs=self.glyphs, id="status")

    def on_mount(self) -> None:
        """Start reading the mail, and say what the config couldn't apply."""
        self.query_one("#sidebar-pane").border_title = "Accounts"
        self.query_one(StatusBar).set_hints(self._hints())
        for warning in (*self.config.warnings, *self.keys.warnings):
            self.notify(one_line(warning), severity="warning", markup=False, timeout=10)
        self.run_worker(
            self.data.serve, thread=True, name="mail-data", group="data", exit_on_error=False
        )
        self.run_worker(self._start(), name="start", group="start", exit_on_error=False)

    def on_unmount(self) -> None:
        """Stop the data thread, so that nothing waits on it as the app ends."""
        self.data.stop()

    def _hints(self) -> list[tuple[str, str]]:
        """The status bar's key hints, with the keys in effect."""
        hints = []
        for name, what in (("scope", "scope"), ("help", "keys"), ("quit", "quit")):
            keys = self.keys.keys_for(name)
            if keys:
                hints.append((display(keys[0]), what))
        return hints

    # --- Opening folders ----------------------------------------------------------------

    async def _start(self) -> None:
        """Read the accounts' folders, fill the sidebar, and open the first INBOX."""
        messages = self.query_one(MessageList)
        messages.show(None, self.scope, note="Loading…")
        try:
            await self.data.ready()
            entries = []
            for account in self.config.accounts:
                folders = await self.data.call(listing.account_folders, account.id)
                entries.append(AccountFolders(account, folders))
        except DataUnavailable as error:
            self._unavailable(f"Can't read the mail: {error}")
            return
        except Exception as error:  # Shown in the app, never as a traceback.
            self._unavailable(f"Can't read the mail: {error}")
            return
        self._accounts = entries
        self.query_one(Sidebar).fill(entries)
        first = self._first_folder()
        if first is not None:
            self.open_folder(first)
        elif not entries:
            messages.show(None, self.scope, note="No accounts yet: run mail-archive account add.")
        else:
            messages.show(None, self.scope, note="Not synced yet: run mail-archive sync.")

    def _unavailable(self, why: str) -> None:
        """Say in the list, and in a notification, why the mail can't be shown."""
        shown = one_line(why)
        self.query_one(MessageList).show(None, self.scope, note=shown)
        self.notify(shown, severity="error", markup=False, timeout=15)

    def _first_folder(self) -> Folder | None:
        """The first account's INBOX, else the first folder with mail of any account."""
        for entry in self._accounts:
            for folder in entry.folders:
                if folder.is_inbox and folder.source is not None:
                    return folder
        for entry in self._accounts:
            for folder in entry.folders:
                if folder.source is not None:
                    return folder
        return None

    def _account(self, account_id: str) -> Account | None:
        """An account of the config, by its id."""
        return next((a for a in self.config.accounts if a.id == account_id), None)

    def open_folder(self, folder: Folder) -> None:
        """Show a folder in the list, and its counts in the header.

        Args:
            folder: The folder.
        """
        self.folder = folder
        account = self._account(folder.account)
        name = one_line(folder.path[-1] if folder.path else folder.name)
        owner = one_line(account.name) if account is not None else folder.account
        self.query_one("#list-pane").border_title = Text(f"{name} · {owner}")
        self.query_one(Sidebar).show_folder(folder)
        self.query_one(MessageList).show(folder.source, self.scope)
        self.query_one(ListHeader).show(None)
        self.run_worker(
            self._read_header(folder), group="header", exclusive=True, exit_on_error=False
        )

    async def _read_header(self, folder: Folder) -> None:
        """Read a folder's counts for the list's header."""
        if folder.source is None:
            return
        try:
            header = await self.data.call(
                listing.header, folder.source, wanted=lambda: self.folder is folder
            )
        except Exception as error:  # Shown as a notification, never as a traceback.
            self.notify(
                one_line(f"Can't count this folder: {error}"), severity="error", markup=False
            )
            return
        if self.folder is folder:
            self.query_one(ListHeader).show(header)

    def set_scope(self, scope: Scope) -> None:
        """Show the open folder's rows in another scope.

        Args:
            scope: The scope.
        """
        self.scope = scope
        self.query_one(ScopeSwitch).scope = scope
        if self.folder is not None:
            self.query_one(MessageList).show(self.folder.source, scope)

    def _folder_label(self) -> str | None:
        """Where the open folder is, for the reader, such as ``INBOX · Personal``."""
        if self.folder is None:
            return None
        account = self._account(self.folder.account)
        owner = one_line(account.name) if account is not None else self.folder.account
        return f"{one_line(self.folder.name)} · {owner}"

    # --- What the panes say ---------------------------------------------------------------

    def on_sidebar_opened(self, event: Sidebar.Opened) -> None:
        """Open the folder the sidebar's cursor landed on."""
        if event.folder is not self.folder:
            self.open_folder(event.folder)

    def on_scope_switch_changed(self, event: ScopeSwitch.Changed) -> None:
        """Show the scope that was clicked."""
        self.set_scope(event.scope)

    def on_message_list_highlighted(self, event: MessageList.Highlighted) -> None:
        """Show the cursor's message in the reader: its banner at once, its headers once read."""
        reader = self.query_one(ReaderPane)
        reader.show(event.row, None, self._folder_label())
        if event.row is not None:
            self.run_worker(
                self._read_details(event.row), group="reader", exclusive=True, exit_on_error=False
            )

    async def _read_details(self, row: Row) -> None:
        """Read a message's headers for the reader."""
        reader = self.query_one(ReaderPane)
        try:
            details = await self.data.call(
                listing.details, row.kind, row.id, wanted=lambda: reader.row is row
            )
        except Exception as error:  # Shown as a notification, never as a traceback.
            self.notify(
                one_line(f"Can't read this message: {error}"), severity="error", markup=False
            )
            return
        if reader.row is row:
            reader.show(row, details, self._folder_label())

    def on_message_list_selection_changed(self, event: MessageList.SelectionChanged) -> None:
        """Show how many messages are selected."""
        self.query_one(StatusBar).set_selected(event.count)

    # --- Actions: every key of the key table ------------------------------------------------

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Keep each action to the panes it works in: selecting, to the list (D11).

        Returns:
            Whether the action can run now.
        """
        if action == "select":
            return self.focused is self.query_one(MessageList)
        return True

    def _step(self, delta: int) -> None:
        """Move to the next or previous item in the focused pane: a folder in the sidebar, else
        a message."""
        sidebar = self.query_one(Sidebar)
        if self.focused is sidebar:
            if delta > 0:
                sidebar.action_cursor_down()
            else:
                sidebar.action_cursor_up()
        else:
            self.query_one(MessageList).move(delta)

    def action_next_message(self) -> None:
        """Move to the next message, or the next folder in the sidebar."""
        self._step(1)

    def action_previous_message(self) -> None:
        """Move to the previous message, or the previous folder in the sidebar."""
        self._step(-1)

    def action_page_down(self) -> None:
        """Move the list's cursor a screenful down."""
        self.query_one(MessageList).page(1)

    def action_page_up(self) -> None:
        """Move the list's cursor a screenful up."""
        self.query_one(MessageList).page(-1)

    def action_first_message(self) -> None:
        """Move the list's cursor to the first message."""
        self.query_one(MessageList).move_to(0)

    def action_last_message(self) -> None:
        """Move the list's cursor to the last message."""
        messages = self.query_one(MessageList)
        messages.move_to(messages.rows - 1)

    def action_select(self) -> None:
        """Select or deselect the cursor's message."""
        self.query_one(MessageList).toggle_selection()

    def action_clear(self) -> None:
        """Clear the selection."""
        self.query_one(MessageList).deselect_all()

    def _go(self, role: str) -> None:
        """Open the current account's INBOX, Sent or Drafts."""
        account_id = self.folder.account if self.folder is not None else None
        if account_id is None and self._accounts:
            account_id = self._accounts[0].account.id
        entry = next((e for e in self._accounts if e.account.id == account_id), None)
        if entry is None:
            return
        use = _ROLES[role]
        found = next(
            (
                folder
                for folder in entry.folders
                if folder.source is not None
                and (folder.is_inbox if use is None else folder.special_use == use)
            ),
            None,
        )
        if found is None:
            name = one_line(entry.account.name) or entry.account.id
            self.notify(f"{name} has no {role.title()} folder.", markup=False)
            return
        self.open_folder(found)

    def action_go_to_inbox(self) -> None:
        """Open the account's INBOX."""
        self._go("inbox")

    def action_go_to_sent(self) -> None:
        """Open the account's Sent folder."""
        self._go("sent")

    def action_go_to_drafts(self) -> None:
        """Open the account's Drafts folder."""
        self._go("drafts")

    def action_scope(self) -> None:
        """Step the scope: All, Server, Vault, then All again."""
        self.set_scope(self.query_one(ScopeSwitch).next_scope())

    def _pane(self) -> int:
        """Which pane has the focus, by its place in :data:`PANES`; the list if none."""
        focused = self.focused
        node: Widget | None = focused
        while node is not None:
            if node.id in PANES:
                return PANES.index(node.id)
            parent = node.parent
            node = parent if isinstance(parent, Widget) else None
        return PANES.index("messages")

    def _focus_pane(self, index: int) -> None:
        """Focus a pane, by its place in :data:`PANES`."""
        self.query_one(f"#{PANES[index]}").focus()

    def action_next_pane(self) -> None:
        """Focus the next pane, round to the first."""
        self._focus_pane((self._pane() + 1) % len(PANES))

    def action_previous_pane(self) -> None:
        """Focus the previous pane, round to the last."""
        self._focus_pane((self._pane() - 1) % len(PANES))

    def action_left_pane(self) -> None:
        """Focus the pane to the left."""
        self._focus_pane(max(0, self._pane() - 1))

    def action_right_pane(self) -> None:
        """Focus the pane to the right."""
        self._focus_pane(min(len(PANES) - 1, self._pane() + 1))

    def action_help(self) -> None:
        """Show the keys in effect."""
        self.push_screen(HelpScreen(self.keys))

    # --- Chords ---------------------------------------------------------------------------

    def action_chord(self, first: str) -> None:
        """Start a chord: show its first key, and wait for the second.

        Args:
            first: The first key, as Textual names it.
        """
        self._chord = first
        self.query_one(StatusBar).set_pending(display((first,)))
        if self._chord_timer is not None:
            self._chord_timer.stop()
        self._chord_timer = self.set_timer(self.chord_timeout, self._chord_expired)

    @property
    def pending_chord(self) -> str | None:
        """A chord's first key, while its second is awaited."""
        return self._chord

    def _chord_expired(self) -> None:
        """Give up on a chord whose second key didn't come in time."""
        self._end_chord()

    def _end_chord(self) -> str | None:
        """Stop waiting for a chord's second key.

        Returns:
            The chord's first key, or None if none was pending.
        """
        first, self._chord = self._chord, None
        if self._chord_timer is not None:
            self._chord_timer.stop()
            self._chord_timer = None
        if first is not None:
            self.query_one(StatusBar).set_pending(None)
        return first

    async def on_event(self, event: events.Event) -> None:
        """Take the key after a chord's first, before any pane or binding does.

        Args:
            event: The event.
        """
        if isinstance(event, events.Key) and not event.is_forwarded and self._chord is not None:
            first = self._end_chord()
            name = self.keys.chords.get(first or "", {}).get(event.key)
            event.stop()
            if name is not None and self.check_action(name, ()):
                await self.run_action(name)
            else:
                self.bell()
            return
        await super().on_event(event)

    # --- Signals --------------------------------------------------------------------------

    async def run_async(self, **options: Any) -> None:
        """Run the app, with SIGTERM and SIGHUP asking it to exit, and their handlers given
        back once it has stopped.

        Args:
            **options: As for ``App.run_async``.
        """
        self._take_signals()
        try:
            return await super().run_async(**options)
        finally:
            self._give_back_signals()

    def _take_signals(self) -> None:
        """Have SIGTERM and SIGHUP ask the app to exit, keeping their handlers to give back.

        A signal that is ignored, as under ``nohup``, stays so.
        """
        loop = asyncio.get_running_loop()
        for signum in SIGNALS:
            previous = signal.getsignal(signum)
            if previous is signal.SIG_IGN:
                continue
            try:
                loop.add_signal_handler(signum, self._on_signal, signum)
            except ValueError, RuntimeError, NotImplementedError:  # Not the main thread.
                continue
            self._taken[signum] = signal.SIG_DFL if previous is None else previous

    def _give_back_signals(self) -> None:
        """Put back the handlers the app took, holding the signals while they change hands."""
        if not self._taken:
            return
        loop = asyncio.get_running_loop()
        held = signal.pthread_sigmask(signal.SIG_BLOCK, set(self._taken))
        try:
            for signum, previous in self._taken.items():
                loop.remove_signal_handler(signum)  # Which puts the default back for a moment.
                signal.signal(signum, previous)
        finally:
            self._taken.clear()
            signal.pthread_sigmask(signal.SIG_SETMASK, held)

    def _on_signal(self, signum: int) -> None:
        """Exit on the first SIGTERM or SIGHUP; end at once on a second SIGTERM.

        Args:
            signum: The signal.
        """
        if self.signalled is None:
            self.signalled = signum
            self.exit()
        elif signum == signal.SIGTERM:  # As it would without the app.
            signal.signal(signum, signal.SIG_DFL)
            signal.raise_signal(signum)
        # A repeated SIGHUP, which zsh sends as its window closes, is ignored.

    # --- For tests and benchmarks -----------------------------------------------------------

    @property
    def settled(self) -> bool:
        """Whether the app has drawn all it was asked to: nothing is read or waiting to be."""
        if not self.data.idle or self.query_one(MessageList).busy:
            return False
        return not any(worker.is_running for worker in self.workers if worker.name != "mail-data")
