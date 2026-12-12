"""The Textual app: accounts and folders, the message list, and the reader (docs/PLAN.md §6.1).

**Layout.** The header (``DEMO`` in a demo run), then three panes side by side: the sidebar
(:mod:`~mail_archive.tui.widgets.sidebar`), the list with its header
(:mod:`~mail_archive.tui.widgets.message_list`, :mod:`~mail_archive.tui.widgets.list_header`),
and the reader (:mod:`~mail_archive.tui.widgets.reader`), then the status bar
(:mod:`~mail_archive.tui.widgets.status_bar`).

**Data.** Nothing here reads the disk on the UI thread (D6):
:class:`~mail_archive.tui.data.MailData` reads the header cache and the vault on a thread
worker of its own, through :mod:`mail_archive.core.listing`, and the widgets await what they
ask of it. It keeps the scope switch too, in ``cache.db``'s ``ui_state`` table
(:mod:`mail_archive.core.ui_state`, D19), so the app opens in the scope it was left in: All
when none was kept, or it can't be read, which isn't said.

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
the run at once; a second SIGHUP, which zsh sends as its window closes, is ignored. A terminal
that goes away without a SIGHUP, as one the TUI isn't in the session of, ends the run as the
first SIGHUP does, by SIGHUP too, even where SIGHUP is ignored, as a run can't go on without
its terminal: :mod:`~mail_archive.tui.hangup` watches for that (#93).

**Actions (#29).** ``e`` archives (:mod:`~mail_archive.tui.archiving`) and ``ctrl+r`` syncs
(:mod:`~mail_archive.tui.syncing`), each as a job (:mod:`~mail_archive.tui.work`) on a thread
worker: the status bar shows its progress and the cancel key, and notifications say what it
did, or why it couldn't. ``/`` opens the search box; a search runs on the data thread, and
its results fill the list in place of the folder until ``Esc``, gathered into conversations as
``mail-archive search`` prints them (#289). A search's conversation's row stands for its hits
alone: ``x`` selects, ``e`` archives and ``R`` removes only those, while its thread view shows
the whole conversation, at its newest hit, each hit's card saying it matches; a message of it
that doesn't match is shown, but nothing selects or archives it, and its account is its row's,
for the keys that act on the reader's message.

**Indexing at the start (#94).** Once the first folder is open, the app indexes the vault files
not indexed yet, as ``mail-archive search`` does before it searches, as a job of its own
(:func:`~mail_archive.tui.archiving.index`), so the list answers while it runs. A vault copy
takes its sender and subject from its indexed body when the header cache has no row for it, as
after ``rebuild-index`` or with a new ``cache.db``: each batch shows at the next look for
changes. With nothing to index, it reads no vault file, and the screen isn't read again.

**The vault bin (#33, #128).** ``R`` removes the reader's message from the vault, to the vault
bin, once confirmed, and twice for the last copy (:mod:`~mail_archive.tui.removing`); out of the
reader, the list's selection, and on a conversation every message of it, after one question for
all of them (#129); and the app purges the bin once it has started, for a few seconds at most,
on a thread worker. ``g b`` shows what the bin holds (:mod:`~mail_archive.tui.screens.bin`),
read on a thread worker: ``Enter`` there puts the entry under the cursor back, and ``p`` and
``P`` purge what is due or the whole bin, each after a confirmation and as a job under the
vault's lock, after which the screen and the list read again.

**Refresh.** Every :data:`POLL_SECONDS`, the data thread looks at ``PRAGMA data_version``
(:meth:`~mail_archive.tui.data.MailData.changed`); when another connection has written, as
another process's sync or one of the app's own jobs, :meth:`MailArchiveApp.refresh_mail`
reads again what the screen shows: the sidebar's counts, the folder's header, and the rows in
view, the cursor staying on its message; or the search, run again; and the conversation the
reader shows, whose messages the rows in view don't say (#165). A job's end refreshes too.

**Opening mail.** The reader shows the cursor's message: the app finds where it is on the data
thread (:func:`~mail_archive.core.opening.locate`), then reads it on a thread worker, from its
vault file, the On Demand cache, or the server through :attr:`MailArchiveApp.foreground`, a
connection per account apart from sync's (D6), and indexes it for search on the data thread.
That connection logs in through :attr:`MailArchiveApp.logins`, as the syncs do, so never with a
password the account's server refused before (#125). Once a login of the account works, as
``ctrl+r``'s does, or a sync's with a changed password, what the reader shows as refused opens
again by itself, from the row it has: a message, or a conversation's messages that the refusal
kept from opening, and nothing else (#155). So does what the account's password kept from
opening, as it couldn't be had, once a login of the account works, whoever makes it, or
``ctrl+r``'s sync ends, unless the last read of the password failed (#266).
A conversation's row (#10) opens the thread view: its messages are read on the data thread,
then opened the same way, one after another, the current one first; ``right`` and ``left``
show and hide them in the list, and ``j`` and ``k`` step through them in the reader. What
starts that opening again, as a refresh's read of the conversation does, takes over the read of
the message in hand, which is fetched and opened once (#270).

**The read mark (D21, #318, #386).** An unread message the reader comes to is marked read on
the server once, by a quiet write job (:func:`~mail_archive.tui.writing.flags`). One that finds
the vault's lock held, as a sync's step after its sweep or an archive holds it, says nothing and
waits: its job ends, so no other write waits for it. One waits for each message,
:attr:`MailArchiveApp.mark_most` at most, and the app makes them again one at a time, the
oldest first, while each is still wanted, once the vault is free: as a job of its own ends, or
as a look at the vault every :attr:`MailArchiveApp.mark_seconds` finds it free. ``U`` on a
message whose mark waits, shown read, takes it back, its job sending nothing while the header
cache has the message unread; ``u`` takes back the newest; ``s``, ``m`` and ``#`` on a message
drop its mark; and with no job of the app's own running, each waits
:attr:`MailArchiveApp.mark_wait` seconds at most, for a lock another command keeps.

**Live updates (#13).** :mod:`~mail_archive.tui.live` watches each account's INBOX with IDLE,
on a thread of its own per account, refreshing as new mail is synced, and syncs every account
every ``sync_minutes``, with :meth:`MailArchiveApp.start_sync`, the job ``ctrl+r`` starts too.
The run waits for the watchers' threads to end as it ends: for as long as they take after
``q``, and a few seconds at most after a signal, or the terminal going away.

**Retired accounts (#92).** After the config file's accounts, the sidebar lists each retired
one whose mail the vault holds (D7), marked retired, with the folders the vault holds its mail
from (:func:`~mail_archive.core.listing.retired_folders`). Its mail opens from the vault alone:
nothing logs in to its server, syncs it, watches it or archives it, since all of those take the
config file's accounts. A search and the indexing's threading read its vault copies alone, by
the ids :meth:`MailArchiveApp._retired` gives them (#116), so a hit of its that has no copy
never shows, and its folders list conversations as the other accounts' do.

**All Inboxes, views and the last folder (#12).** All Inboxes (``g a``) lists every account's
INBOX as one, each row marked in its account's color. A saved view, under Views in the
sidebar, runs as a search does; ``N`` and ``E`` save, edit and delete views in a form
(:mod:`~mail_archive.tui.screens.view`). The app opens where it was left, kept in
``ui_state``: in All Inboxes, or a view, by its id, whose search runs on the data thread as
the screen paints (#132); else in the folder it was left in, which is also what a view gone
since opens. An account's row in the sidebar opens that account's last folder, kept there too.

**Explorer (#11).** ``v`` shows the open folder in Explorer
(:mod:`~mail_archive.tui.widgets.explorer`) in the list's place, with the reader hidden: a tree
of its groups, by date, sender or conversation (``b``), each with its counts. ``enter`` on a
group of messages lists them in the tree's place, the folder kept to the group, as the List's
rows, with the reader beside them; ``backspace`` goes back up. ``x`` selects groups and ``e``
archives them through the List's archive, ``/`` searches inside a group, and ``S`` the whole
folder. Whether a folder shows Explorer, its mode and its place are kept in ``ui_state``
(D19), so each folder opens as it was left. All Inboxes and the saved view shown are browsed
the same way (#163), through the same reads, each with a place of its own: a view stays
shown in Explorer, so ``Esc`` gives back what it was opened over, as from its list.

**Narrow terminals (#30).** Below :data:`NARROW` columns, the reader takes the list's place:
``Enter`` opens the cursor's message, and ``Esc`` goes back to the list; the sidebar hides,
and ``\\`` shows it beside the one that shows. ``\\`` hides and shows it at any width, and
``tab``, ``h`` and ``l`` move to the list or the reader as they would on a wide screen.

**Settings (#30).** ``,`` opens the settings screen (:mod:`~mail_archive.tui.screens.settings`):
the files the app uses, the theme and the glyph set, which apply at once and are saved in
the config file by a job (:mod:`~mail_archive.tui.configuring`), and the accounts, with the
add-account screen (:mod:`~mail_archive.tui.screens.add_account`), whose connection test and
add run as jobs too.

**Garbage collection (#115).** A full collection walks every object the collector tracks, and
its pause falls on the UI thread, in whatever callback is running. Once the panes are laid out,
before any mail is read, the app collects the young generations, which hold the start's
garbage, then freezes what is left (:func:`gc.freeze`): the modules, the stylesheet and the
widgets, which live as long as the app does, so that no later collection walks them; it
unfreezes them as it ends. Nothing read from the mail is frozen, since it can become garbage,
which a frozen collector would never free.

**Seams for what follows.** #9's server writes run as jobs, with
:meth:`MailArchiveApp.start_job`, and refresh through the same path. Each is handed
:attr:`MailArchiveApp.logins`, which it logs in through with the writable opener that only
:mod:`~mail_archive.tui.writing` names, so not with a password the account's server refused
(#238). The add-account screen's
Look up (#34) is a job of the same kind as its test and add, whose progress and result go to
the screen that asked.
"""

import asyncio
import dataclasses
import gc
import logging
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from functools import partial, wraps
from pathlib import Path
from typing import Any, ClassVar

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingsMap, BindingType
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.message import Message
from textual.screen import Screen
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import Header, Input
from textual.worker import WorkerCancelled, WorkerFailed

from mail_archive.backends import Backends
from mail_archive.config import Account, Config
from mail_archive.core import bulk, explorer, listing, ui_state, views
from mail_archive.core.body_cache import BODIES_DIR, BodyCache
from mail_archive.core.bulk import DateRange
from mail_archive.core.db import read_transaction
from mail_archive.core.explorer import Group, Mode, Position
from mail_archive.core.imap import ImapSession
from mail_archive.core.jobs import BATCH_SIZE, selection_counts
from mail_archive.core.listing import (
    SERVER,
    VAULT,
    Folder,
    Found,
    Listed,
    Matching,
    Row,
    Scope,
    Source,
)
from mail_archive.core.logins import Refusal
from mail_archive.core.mime import render
from mail_archive.core.opening import (
    Foreground,
    Skipped,
    Unavailable,
    Where,
    index_opened,
    locate,
    open_message,
)
from mail_archive.core.removal import plan_removal, plan_removals
from mail_archive.core.search import Query, QueryError, parse_query
from mail_archive.core.state import Place
from mail_archive.core.vault import MAILDIR, RetiredAccount
from mail_archive.core.views import View
from mail_archive.core.writes import MoveFolder, Undoable, UndoStack, delete_warning
from mail_archive.tui import (
    archiving,
    clearing,
    configuring,
    exporting,
    removing,
    syncing,
    writing,
)
from mail_archive.tui.archiving import ArchiveRequest, IndexFailed
from mail_archive.tui.clearing import Action, Review, Unfinished
from mail_archive.tui.commands import ActionCommands
from mail_archive.tui.configuring import AccountAdded, LoginTested, ServersFound
from mail_archive.tui.data import DataUnavailable, MailData
from mail_archive.tui.hangup import HangupWatch
from mail_archive.tui.keys import BY_NAME, CHORD_TIMEOUT, KeyTable, display
from mail_archive.tui.live import NO_PASSWORD, LiveChanged, LiveUpdates, Logins, LoginWorked
from mail_archive.tui.screens.add_account import AddAccountScreen
from mail_archive.tui.screens.attachments import downloads
from mail_archive.tui.screens.bin import BinScreen
from mail_archive.tui.screens.bulk import BulkChoice, BulkScreen, ReviewScreen, Started
from mail_archive.tui.screens.export import ExportChoice, ExportScreen
from mail_archive.tui.screens.help import HelpScreen
from mail_archive.tui.screens.recovery import CANCEL, RecoveryBanner
from mail_archive.tui.screens.removal import ConfirmLastCopy, ConfirmRemoval
from mail_archive.tui.screens.settings import SettingsScreen
from mail_archive.tui.screens.view import ViewSaved, ViewScreen
from mail_archive.tui.screens.writing import ChooseFolder, ConfirmDelete, choosable
from mail_archive.tui.text import NARROW, count, one_line, subject
from mail_archive.tui.theme import GLYPH_SETS, THEMES, color, variable_defaults
from mail_archive.tui.widgets.explorer import ExplorerBar, ExplorerTree
from mail_archive.tui.widgets.list_header import ListHeader
from mail_archive.tui.widgets.message_list import MAX_PAGES, PAGE_ROWS, MessageList
from mail_archive.tui.widgets.reader import Loaded, Problem, ReaderPane, Reading
from mail_archive.tui.widgets.search_box import SearchBox
from mail_archive.tui.widgets.sidebar import (
    ALL_INBOXES,
    AccountFolders,
    AllInboxes,
    ScopeSwitch,
    Sidebar,
    all_inboxes,
)
from mail_archive.tui.widgets.status_bar import StatusBar
from mail_archive.tui.work import Job, JobEnded, JobNote, JobProgress, Reporter, later, run_body

logger = logging.getLogger(__name__)

#: The signals the app takes while it runs: SIGTERM, and SIGHUP, which closing a terminal sends.
SIGNALS = (signal.SIGTERM, signal.SIGHUP)

#: The reader's actions that work from the list too, on the message the reader shows (D11).
_MESSAGE_ACTIONS = frozenset(
    {
        "open_link",
        "list_links",
        "save_attachment",
        "view_source",
        "remove_from_vault",
        "mark_read",
        "star",
        "move",
        "delete",
    }
)

#: The panes, left to right, as ``h``, ``l`` and ``tab`` move between them.
PANES = ("sidebar", "messages", "reader")

#: The folder each "go to" action finds in the account: its INBOX, or the SPECIAL-USE one.
_ROLES = {"inbox": None, "sent": "\\Sent", "drafts": "\\Drafts"}

#: How often the app looks for writes by other connections, in seconds (docs/PLAN.md §5.7).
POLL_SECONDS = 2.0

#: The most messages a search shows: the newest, as many as the list keeps at once.
SEARCH_LIMIT = MAX_PAGES * PAGE_ROWS

#: How long a notification stays, in seconds, by its severity.
_TIMEOUTS = {"information": 6.0, "warning": 10.0, "error": 15.0}

#: The kinds of job whose end changes no mail, so the screen's mail isn't read again after.
_NOT_MAIL = frozenset({"look", "account"})

#: What ``u`` says as it takes back the newest read mark that waits for the vault, naming its
#: message, as the reader may show another; nothing is sent (#386).
_TOOK_BACK = "Took back the read mark that hadn't reached the server yet: {}."

#: What ``x`` and ``e`` say on a message of a search's conversation that doesn't match, which
#: they never take (#289).
_UNMATCHED_SELECT = "This message doesn't match the search, so it can't be selected."
_UNMATCHED_ARCHIVE = "Nothing to archive: this message doesn't match the search."


@dataclass(slots=True)
class _Search:
    """A search the list shows.

    Attributes:
        text: The query as typed.
        query: The query, read.
        cursor: Where the folder's cursor was, to put it back after.
        found: What it found, once read.
        view: The saved view it runs (#12), or None for a search typed.
        inside: The folder it searches, All Inboxes, or a view's mail, or an Explorer group of
            any of them (#11, #163), with what to call it, safe to draw; None for all the mail.
        back: The view a search typed inside it was made from (#163), which ``Esc`` gives back,
            as it was left, in Explorer or the List; None for any other search.
    """

    text: str
    query: Query
    cursor: int
    found: Found | None = None
    view: View | None = None
    inside: tuple[Listed, str] | None = None
    back: View | None = None


@dataclass(frozen=True, slots=True)
class _Changing:
    """A flag change of the user's that runs now and sets no ``\\Seen``, as ``s`` does: a read
    mark of its message that it keeps from starting goes under its step on the undo stack, once
    made, so that ``u`` takes the user's change back first (#407).

    Attributes:
        job: Its job.
        key: Its message's row, as ``(kind, id)``.
        last: The undo stack's newest step as it started, which its own goes on top of.
    """

    job: Job
    key: tuple[int, int]
    last: Undoable | None


@dataclass(slots=True)
class _Mark:
    """The read mark that opening a message sets (D21), as the app makes it: at once; once a
    write that kept it from starting has ended (#407); or once the vault is free, when another
    job or command held its lock (#386).

    Attributes:
        change: What it sets: ``\\Seen``, on the message as the list showed it; once it waits,
            with where the message is on the server (:attr:`writing.Change.at`).
        order: How many read marks the run had set as this one was, so the oldest that wait
            are made first, and ``u`` takes back the newest.
        idle: When it began to wait with no job of the app's own running, as
            :func:`time.monotonic` tells it; None until it waits.
        under: For one owed while a change of the user's to its message ran, as ``s`` pressed
            as it opened, that change, whose step it goes under on the undo stack (#407).
    """

    change: writing.Change
    order: int = 0
    idle: float | None = None
    under: _Changing | None = None

    @property
    def key(self) -> tuple[int, int]:
        """The row it was opened from, as ``(kind, id)``: one of its message's rows, as the
        message's vault row in the Vault scope and its server row in the others are two."""
        return (self.change.row.kind, self.change.row.id)


def _opened(mark: _Mark) -> int:
    """Order read marks as their messages were opened, the oldest first (#386)."""
    return mark.order


def _seen_changed_by(step: Undoable) -> frozenset[tuple[int, int]]:
    """The messages whose ``\\Seen`` undoing a write changes, by their rows, as ``(kind, id)``:
    a header cache row's, and a vault copy's, as the list names them (#407).

    Args:
        step: The write, as the undo stack holds it.

    Returns:
        The rows.
    """
    keys: set[tuple[int, int]] = set()
    for reversal in step.reversals:
        if "\\Seen" not in reversal.add_flags | reversal.remove_flags:
            continue
        if reversal.cache_row is not None:
            keys.add((SERVER, reversal.cache_row))
        if reversal.vault_row is not None:
            keys.add((VAULT, reversal.vault_row))
    return frozenset(keys)


@dataclass(slots=True)
class _Marking:
    """The read mark's job that runs now.

    Attributes:
        job: The job.
        mark: The read mark it makes.
        waits: Whether the vault's lock turned it away, so that it waits now (#386).
    """

    job: Job
    mark: _Mark
    waits: bool = False


class MainScreen(Screen[None], inherit_bindings=False):
    """The main screen. It binds no keys of its own, not even Textual's tab and shift+tab, so
    the key table's are the only ones."""

    AUTO_FOCUS = "MessageList"


def _needs_panes[M: Message](
    handler: Callable[[MailArchiveApp, M], None],
) -> Callable[[MailArchiveApp, M], None]:
    """Run one of the app's handlers of its panes' news only while the panes are mounted (#179):
    from the app's mount until its run begins to end. News that comes at another time is
    dropped, as there is nothing to show it in.

    None comes before the mount: Textual mounts every pane before the app takes its first
    message, and the list announces a row only once it has read one, which is after it. But as
    a run under a Pilot ends, Textual takes the main screen's widgets down while the app still
    takes what it has queued, so the list's news of a row can come once the reader has gone. A
    run of its own stops taking messages first.

    Args:
        handler: The handler, which queries the panes.

    Returns:
        The handler, run only while the panes are mounted.
    """

    @wraps(handler)
    def kept(app: MailArchiveApp, message: M) -> None:
        if app._panes_mounted:
            handler(app, message)

    return kept


class MailArchiveApp(App[None]):
    """The mail-archive terminal app.

    Attributes:
        backends: What the app works on: the run's config file, app data dir and vault, its
            passwords and its sessions, which with ``--demo`` are the demo mailbox's. The app
            reaches them only through this.
        config: The run's config, read before the app starts.
        keys: The keys in effect.
        data: The header cache and the vault, read on a thread of their own.
        logins: How the app logs in to its accounts' servers, the reader's connections, the
            watchers and the syncs alike, the archive and the writes too, so that a password a
            server refused isn't tried again on its own (#112, #125, #151, #238). The app's,
            made first, since a run without live updates opens mail and syncs too.
        foreground: The foreground IMAP connections, which fetch the mail the reader opens.
        bodies: The On Demand cache, ``bodies/`` in the app data dir, which keeps that mail.
        glyphs: The glyph set.
        narrow: Whether the terminal is narrower than :data:`NARROW` columns.
        reading: Whether the reader shows in the list's place, as when narrow.
        sidebar_shown: Whether the sidebar shows: when wide, until ``\\`` hides it; when
            narrow, once ``\\`` shows it.
        scope: Which of a folder's rows the list shows: at start, the one it was left in, from
            ``cache.db``'s ``ui_state`` (D19), else All.
        folder: The folder the list shows, or All Inboxes (#12), or None; during a search or a
            saved view, the one it gives back.
        signalled: The signal that ended the app, SIGTERM or SIGHUP, or None; SIGHUP too when
            the terminal went away without one.
        chord_timeout: How long a chord's second key may take, in seconds.
        poll_seconds: How often to look for writes by other connections, in seconds.
        sync_seconds: How often to sync every account, in seconds, from ``sync_minutes``.
        archive_batch_size: The most messages one fetch of an archive asks for.
        mark_seconds: How often to look at the vault for a read mark that waits for its lock
            while no job of the app's own runs, in seconds (#386).
        mark_wait: How long such a read mark waits, in seconds, before it is left to the next
            opening of its message, or ``U`` (#386).
        mark_most: How many read marks may wait at once, one for each message (#386).
        jobs: The jobs running, by kind.
        live: The live updates (#13), or None when the app runs without them.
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
    #panes.-no-sidebar > #sidebar-pane { display: none; }
    #panes.-narrow > #reader { display: none; }
    #panes.-narrow.-reading > #reader { display: block; }
    #panes.-narrow.-reading > #list-pane { display: none; }
    #panes.-tree > #reader { display: none; }
    #explorer { height: 1fr; }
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
        live: bool = True,
        index: bool = True,
    ) -> None:
        """Create the app.

        Args:
            backends: What the app works on, from the command line.
            config: The run's config.
            now: The clock; the real one when None. Tests fix it.
            tz: The zone dates are shown in; None for the local one (D18).
            live: Watch for new mail and sync now and then, without a key (#13). Tests that
                need a still mailbox turn it off.
            index: Index the vault files not indexed yet once the first folder is open (#94).
                Tests that count indexing's reads, or need the bodies as the demo left them,
                turn it off.
        """
        super().__init__()
        self.backends = backends
        self.config = config
        self.keys = KeyTable.from_config(config.keys)
        self.data = MailData(backends.data_dir, config.vault, check_mounts=backends.check_mounts)
        self.logins = Logins(self)  # Before the foreground and the live updates, which use it.
        self.foreground = Foreground(self._open_session, no_password=NO_PASSWORD)
        # For each account, how many times news has come that may end what the reader shows as
        # kept from opening: a login of it that worked, or ctrl+r's sync's end. An open on its
        # way as news came looks again once the reader is given it (#266).
        self._news: dict[str, int] = {}
        # The read mark that opening a message sets (D21) is made once each time the reader
        # comes to a message, not each time it shows it (#318). The message the reader came to
        # last, as (kind, id), if it was unread then, until the first opening of it that opens
        # it makes its read mark, or U says how it reads; the same message read again, as the
        # list's row of it after U, shows without one.
        self._unmarked: tuple[int, int] | None = None
        # Whether the reader came to the row it shows, rather than the row slid under the
        # cursor as the list was read again (#404): a conversation's then marks none of its
        # messages read until the reader comes to a row.
        self._came = True
        # The thread view's message last shown, unread, as (kind, id) and what it opened to,
        # until the opening that showed it makes its read mark, if it is the current one, or U
        # says how it reads: the next opening makes it, if a read of the conversation again cut
        # that one short first, as while the message is indexed for search (#318).
        self._unmarked_in_thread: tuple[tuple[int, int], Loaded] | None = None
        # The read marks that found the vault's lock held, as a sync's step after its sweep, or
        # an archive, holds it, each waiting to be made once the vault is free, while it is still
        # wanted, one for each message, by where it is on the server, which all its rows share
        # (#386); how many read marks the run has set, which orders them; the read mark's job
        # that runs now; the timer of the next look at the vault for those that wait; whether a
        # look is under way, one at a time, as a slow drive can hold up its thread; and whether
        # something asked for another meanwhile.
        self._waiting: dict[writing.CopyAt, _Mark] = {}
        # The read mark the reader's message owes while a write runs, which kept it from
        # starting, to be made once that write ends, while it is still wanted: one at a time,
        # the reader's message's (#407). With it, the flag change of the user's that runs now
        # and sets no \Seen, which a read mark it keeps from starting goes under on the undo
        # stack; the step u is undoing now, which may change the message's \Seen; and U's
        # take-back of an owed mark, whose job reads the cache once that write ends.
        self._owed: _Mark | None = None
        self._changing: _Changing | None = None
        self._undoing: tuple[Job, Undoable] | None = None
        self._taking_back: writing.Change | None = None
        self._marks = 0
        self._marking: _Marking | None = None
        self._mark_timer: Timer | None = None
        self._looking = False
        self._look_again = False
        self.mark_seconds = writing.MARK_TRY_SECONDS
        self.mark_wait = writing.MARK_WAIT_SECONDS
        self.mark_most = writing.MARK_MOST
        self.bodies = BodyCache(backends.data_dir / BODIES_DIR, limit=config.body_cache_bytes)
        self.glyphs = GLYPH_SETS[config.glyphs]
        self.narrow = False
        self.reading = False
        self.sidebar_shown = True
        self.scope = Scope.ALL
        self.folder: Folder | AllInboxes | None = None
        self.signalled: int | None = None
        self.chord_timeout = CHORD_TIMEOUT
        self.poll_seconds = POLL_SECONDS
        self.sync_seconds = config.sync_minutes * 60.0
        self.archive_batch_size = BATCH_SIZE
        self.jobs: dict[str, Job] = {}
        # What u can reverse, in memory: undo across restarts is out of scope (#9).
        self.undo_stack = UndoStack()
        self.live = LiveUpdates(self) if live else None
        # The vault bin's purge at startup (#33): not one of the jobs, as it neither shows nor
        # changes the mail on the screen; its notes come as theirs do.
        self._purge = Job("purge", "Purging the vault bin")
        # Whether a bulk action's dry run is on its way to its review (#15), one at a time.
        self._reviewing = False
        self._search: _Search | None = None
        self._scope_picked = False  # Whether z or a click has picked a scope since the start.
        self._index_at_start = index
        self._indexed = False
        # Whether the last indexing failed, which then doesn't count as run, and the next other
        # job's end tries again too; and what its failure said, which a try that fails the
        # same way doesn't say again (#131).
        self._index_failed = False
        self._index_said: str | None = None
        self._polling = False
        self._poll_error: str | None = None
        self._now = now if now is not None else (lambda: datetime.now(UTC))
        self._tz = tz
        self._accounts: list[AccountFolders] = []
        self._views: list[View] = []
        self._last_folders: dict[str, str] = {}  # Each account's last folder (#12, D19).
        # Where the app is left when that isn't a folder, as ui_state keeps it (#132):
        # ui_state.ALL_INBOXES, or a view's id, with ui_state.ALL_INBOXES when it was opened
        # over them (#225); None for the last folder.
        self._left: ui_state.Left | None = None
        # Explorer (#11): where it was left in each folder (D19), and in All Inboxes and each
        # view (#163); the group whose messages the list shows in the tree's place; and what
        # the search box searches inside, with the view it is inside of, if any.
        self._positions: dict[tuple[str, str], Position] = {}
        self._place_positions: dict[ui_state.ExplorerPlace, Position] = {}
        self._group: Group | None = None
        self._search_in: tuple[Listed, str] | None = None
        self._search_back: View | None = None
        self._archiving_groups = False
        self._chord: str | None = None
        self._chord_timer: Timer | None = None
        self._taken: dict[int, Any] = {}
        self._unsaved_look: dict[str, str] = {}
        self._mounted = False
        self._frozen = False  # Whether the garbage collector skips what the app started with.
        # Every key is the key table's, Textual's own command palette key included.
        self._bindings = BindingsMap(self._key_bindings())
        for theme in THEMES.values():
            self.register_theme(theme)
        self.theme = THEMES[config.theme].name
        if backends.demo:
            self.sub_title = "DEMO"

    def _key_bindings(self) -> list[Binding]:
        """Bind every key of the key table: each action's own, and each chord's first key."""
        bindings = [
            Binding(
                key,
                f"open_link({self.keys.link_number(key)})" if name == "open_link" else name,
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
            newest_first = self.config.thread_order == "newest"
            with Vertical(id="list-pane"):
                yield SearchBox(id="search")
                yield ExplorerBar(keys=self.keys, id="explorer-bar")
                yield ListHeader(now=self._now, tz=self._tz, glyphs=self.glyphs, id="list-header")
                yield ExplorerTree(self.data, tz=self._tz, glyphs=self.glyphs, id="explorer")
                yield MessageList(
                    self.data,
                    now=self._now,
                    tz=self._tz,
                    glyphs=self.glyphs,
                    newest_first=newest_first,
                    id="messages",
                )
            yield ReaderPane(
                keys=self.keys,
                tz=self._tz,
                glyphs=self.glyphs,
                newest_first=newest_first,
                id="reader",
            )
        yield StatusBar(glyphs=self.glyphs, id="status")

    def on_mount(self) -> None:
        """Lay the panes out for the terminal, set aside from the garbage collector what lives
        as long as the app does, start reading the mail, and say what the config couldn't
        apply."""
        self.query_one("#sidebar-pane").border_title = "Accounts"
        self.query_one(StatusBar).set_hints(self._hints())
        # A new theme's colors are set only once the handler that picked it has returned, as
        # Textual refreshes the CSS, which then publishes this signal.
        self.theme_changed_signal.subscribe(self, lambda _: self._redraw_look(), immediate=True)
        self._mounted = True
        self._fit(self.size.width)
        self._arrange_list()
        self._freeze()
        for warning in (*self.config.warnings, *self.keys.warnings):
            self.notify(one_line(warning), severity="warning", markup=False, timeout=10)
        self.run_worker(
            self.data.serve, thread=True, name="mail-data", group="data", exit_on_error=False
        )
        self.run_worker(self._start, name="start", group="start", exit_on_error=False)

    def on_unmount(self) -> None:
        """Stop the jobs, at their next step, and the data thread, so that nothing keeps the
        app waiting as it ends; log out of the foreground connections on a thread of their
        own, which a slow server can't hold up; and give back to the garbage collector what
        :meth:`_freeze` set aside, which the app no longer holds."""
        for job in self.jobs.values():
            job.stop()
        self._purge.stop()
        if self.live is not None:
            self.live.stop()
        self.data.stop()
        threading.Thread(
            target=self.foreground.close, name="foreground-logout", daemon=True
        ).start()
        if self._frozen:
            self._frozen = False
            gc.unfreeze()

    @property
    def _panes_mounted(self) -> bool:
        """Whether the panes are mounted: from the mount, which lays them out, until the run
        begins to end, when Textual takes them down (#179)."""
        return self._mounted and self.is_running

    def _freeze(self) -> None:
        """Collect the garbage, then freeze what is left, so that no later collection walks it
        (#115). Each full collection walks every object it tracks, and its pause falls on the
        UI thread: what is left now is what lives as long as the app does, the modules, the
        stylesheet and the widgets laid out, whose walk was about half of a full collection's
        time with a long conversation open. Nothing read from the mail is frozen, since it can
        become garbage, which the collector would then never free: the mail is read after
        this.

        The collection is of the young generations: they hold the start's garbage, all but a
        couple of objects of it, and walking them takes a tenth of a full collection's time,
        on the way to the first screen."""
        gc.collect(1)
        gc.freeze()
        self._frozen = True

    def _open_session(self, account_id: str) -> ImapSession:
        """Open a read-only session on an account's server, for the foreground connection, on
        its thread worker: through :attr:`logins`, so not with a password the server refused
        before (#125).

        Raises:
            LookupError: If the config no longer lists the account.
            LoginRefused: If the server refuses the login, now or before, as said then.
        """
        account = self._account(account_id)
        if account is None:
            raise LookupError(f"the config doesn't list the account {account_id!r}")
        return self.logins.log_in(account)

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
        """Read the accounts' folders, the saved views, and the scope and place the app was
        left in, fill the sidebar, and open that place in that scope: All Inboxes, or a view,
        whose search runs as the sidebar's cursor runs it (#132), with what it was opened over
        under it (#225); else the last folder, else the first INBOX. Then index what isn't
        indexed yet (#94)."""
        messages = self.query_one(MessageList)
        messages.show(None, self.scope, note="Loading…")
        try:
            await self.data.ready()
            entries = await self._read_accounts()
            found_views = await self.data.call(views.views)
        except DataUnavailable as error:
            self._unavailable(f"Can't read the mail: {error}")
            return
        except Exception as error:  # Shown in the app, never as a traceback.
            self._unavailable(f"Can't read the mail: {error}")
            return
        saved = await self._saved_scope()
        if not self._scope_picked:  # Else the one picked while the mail was read stands.
            self.scope = saved
            self.query_one(ScopeSwitch).scope = saved
        left = await self._left_in()
        await self._read_positions()
        self._accounts, self._views = entries, found_views
        messages.account_colors = self._colors()
        self.query_one(Sidebar).fill(entries, found_views)
        self.set_interval(self.poll_seconds, self._poll, name="poll")
        if self.live is not None and self.config.accounts:
            self.live.start()
        first = self._folder_of(left) if left is not None else None
        first = first if first is not None else self._first_folder()
        # A view gone since, or All Inboxes with no INBOX, opens the last folder, saying
        # nothing (D19); a view whose query this release can't read says so, as in the sidebar.
        place, over = self._left if isinstance(self._left, tuple) else (self._left, None)
        view = next((each for each in found_views if each.id == place), None)
        inboxes = all_inboxes(entries) if place == ui_state.ALL_INBOXES else None
        under = all_inboxes(entries) if over is not None else None  # Opened over them (#225).
        self.folder = under if under is not None else first  # Under a view, what Esc gives back.
        if view is None or not self.open_view(view, keep=False):
            if inboxes is not None:
                self.open_folder(inboxes, keep=False)
            elif first is not None:
                self.open_folder(first, keep=False)
            else:
                self._show_no_folder()
        if self._index_at_start:
            self._start_index()
        self.run_worker(
            partial(
                removing.purge_at_start, Reporter(self, self._purge), self.backends, self.config
            ),
            thread=True,
            name="bin-purge",
            group="bin-purge",
            description=self._purge.words,
            exit_on_error=False,
        )
        self.run_worker(
            self._look_for_unfinished,
            thread=True,
            name="unfinished",
            group="unfinished",
            exit_on_error=False,
        )

    async def _left_in(self) -> str | None:
        """Read where the app was left, on the data thread (D6): each account's last folder,
        kept for the account rows, and the account last used; and All Inboxes or a view, when
        it was left in either (#132), as :attr:`_left`.

        Returns:
            That account's id, or None when none was kept, or it can't be read: losing it is
            harmless (D19), so that isn't said.
        """
        try:
            self._left = await self.data.call(ui_state.left_in)
        except Exception as error:
            logger.warning("where the app was left couldn't be read: %s", type(error).__name__)
        try:
            account, self._last_folders = await self.data.call(ui_state.last_folders)
        except Exception as error:
            logger.warning("the last folders couldn't be read: %s", type(error).__name__)
            return None
        return account

    async def _read_positions(self) -> None:
        """Read where Explorer was left in each folder (#11), and in All Inboxes and each view
        (#163), on the data thread (D6). Losing it is harmless (D19): with none, or one that
        can't be read, they open in the List, and that isn't said."""
        try:
            positions = await self.data.call(ui_state.explorer_positions)
            places = await self.data.call(ui_state.explorer_places)
        except Exception as error:
            logger.warning("Explorer's places couldn't be read: %s", type(error).__name__)
            return
        self._positions = {**positions, **self._positions}  # One kept meanwhile stands.
        self._place_positions = {**places, **self._place_positions}

    def _folder_of(self, account_id: str) -> Folder | None:
        """An account's last folder, if it still holds mail; else its INBOX, or its first
        folder with mail; None for an account the sidebar doesn't list."""
        entry = next((e for e in self._accounts if e.id == account_id), None)
        if entry is None:
            return None
        name = self._last_folders.get(account_id)
        held = [folder for folder in entry.folders if folder.source is not None]
        return next(
            (folder for folder in held if folder.name == name),
            entry.inbox if entry.inbox is not None else next(iter(held), None),
        )

    def _colors(self) -> dict[str, str]:
        """Each account's color, by its id, as the config file gives it; a retired account
        has none, and is drawn muted."""
        return {account.id: account.color for account in self.config.accounts}

    async def _read_accounts(self) -> list[AccountFolders]:
        """Read the sidebar's accounts on the data thread: the config file's, each with its
        folders, then each retired one whose mail the vault holds (D7), with the folders it
        holds mail from, but for an id the file lists again, which is listed once, as the
        file's.

        Returns:
            The accounts, in the sidebar's order.
        """
        accounts = self.config.accounts
        entries = [
            AccountFolders(account, await self.data.call(listing.account_folders, account.id))
            for account in accounts
        ]
        listed = {account.id for account in accounts}
        for retired, folders in await self.data.call(listing.retired_folders):
            if retired.account not in listed:
                entries.append(AccountFolders(retired, folders))
        return entries

    def _retired(self) -> frozenset[str]:
        """The sidebar's retired accounts, by id: the vault's retired ids less any the config
        file lists (D7), as :meth:`_read_accounts` reads them. A search and the threading of
        archived mail read them so (#116)."""
        return frozenset(entry.id for entry in self._accounts if entry.retired)

    def _me(self) -> frozenset[str]:
        """Who a search or a view takes as me: the config file's accounts' addresses, and each
        of the sidebar's retired accounts' that ``vault.db`` recorded (:meth:`Config.me`,
        #223), as :meth:`_retired` reads them."""
        accounts = [entry.account for entry in self._accounts]
        return self.config.me(each for each in accounts if isinstance(each, RetiredAccount))

    def _no_folder(self) -> str:
        """What the list says while no account has a folder: how to add one, or to sync."""
        if not self.config.accounts:
            return f"No accounts yet: {self._how_to_add()}."
        keys = self.keys.keys_for("sync")
        if keys:
            return f"Not synced yet: press {display(keys[0])}, or run mail-archive sync."
        return "Not synced yet: run mail-archive sync."

    def _show_no_folder(self) -> None:
        """Show the list as the start shows it while no account has a folder: what it says
        then, with no title above it and no counts in its header; at ``Esc`` from a view or a
        search, nothing of either (#225)."""
        self.query_one(MessageList).show(None, self.scope, note=self._no_folder())
        self.query_one(ListHeader).show(None)
        self.query_one("#list-pane").border_title = None

    def _how_to_add(self) -> str:
        """Say how to add an account, with the settings key in effect."""
        keys = self.keys.keys_for("settings")
        if keys:
            return f"press {display(keys[0])} for the settings, and add one there"
        return "run mail-archive account add"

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

    def open_folder(
        self,
        folder: Folder | AllInboxes,
        *,
        cursor: int = 0,
        keep: bool = True,
        follow: bool = True,
    ) -> None:
        """Show a folder, or All Inboxes, in the list, and its counts in the header, ending any
        search or view.

        Args:
            folder: The folder, or All Inboxes.
            cursor: The row to put the cursor on, once the folder is counted.
            keep: Keep a folder as its account's last, or All Inboxes, as where the app is
                left, for the next launch (D19); not when the app opens one on its own.
            follow: Move the sidebar's cursor onto it; not when it opens for the account
                under that cursor.
        """
        self._end_search()
        if self.narrow and self.reading:  # The list shows the folder, in the reader's place.
            self.reading = False
            self._lay_out()
        self.folder = folder
        self._group = None
        self._title(folder)
        sidebar = self.query_one(Sidebar)
        if isinstance(folder, AllInboxes):
            if follow:
                sidebar.show_inboxes()
            if keep:
                self._keep_left(ui_state.ALL_INBOXES)
        else:
            if follow:
                sidebar.show_folder(folder)
            if keep:
                self._keep_folder(folder)
                self._keep_left(None)
        if self._explore():  # Explorer, as it was left in this folder (#11).
            return
        self._arrange_list()
        self.query_one(MessageList).show(folder.source, self.scope, cursor=cursor)
        self.query_one(ListHeader).show(None)
        self.run_worker(
            later(self._read_header, folder), group="header", exclusive=True, exit_on_error=False
        )

    def _keep_folder(self, folder: Folder) -> None:
        """Keep a folder as its account's last, here at once and in ``ui_state`` on the data
        thread (D6), unless the account's last has changed again by then. Losing it is
        harmless (D19), so a failure is logged, never said."""
        self._last_folders[folder.account] = folder.name

        async def keep() -> None:
            try:
                await self.data.call(
                    ui_state.keep_folder,
                    folder.account,
                    folder.name,
                    wanted=lambda: self._last_folders.get(folder.account) == folder.name,
                )
            except Exception as error:
                logger.warning("the folder couldn't be kept: %s", type(error).__name__)

        self.run_worker(keep, group="ui-state", exit_on_error=False)

    def _keep_left(self, left: ui_state.Left | None) -> None:
        """Keep where the app is left, when that isn't a folder (#132), here at once and in
        ``ui_state`` on the data thread (D6), unless it has changed again by then; nothing is
        written when it is kept already. Losing it is harmless (D19), so a failure is logged,
        never said.

        Args:
            left: ``ui_state.ALL_INBOXES``; a view's id; or a view's id and
                ``ui_state.ALL_INBOXES``, for a view opened over them (#225). None for the last
                folder, as once one opens.
        """
        if left == self._left:
            return
        self._left = left

        async def keep() -> None:
            try:
                await self.data.call(ui_state.keep_left_in, left, wanted=lambda: self._left == left)
            except Exception as error:
                logger.warning("where the app is left couldn't be kept: %s", type(error).__name__)

        self.run_worker(keep, group="ui-state", exit_on_error=False)

    def _title(self, folder: Folder | AllInboxes | View) -> None:
        """Name a folder and its account above the list, and say so of a retired one (D7); or
        All Inboxes, or a view (#163); and say when Explorer shows it."""
        shown = " · Explorer" if self._exploring() else ""
        if isinstance(folder, View):
            self.query_one("#list-pane").border_title = Text(f"{one_line(folder.name)}{shown}")
            return
        if isinstance(folder, AllInboxes):
            self.query_one("#list-pane").border_title = Text(f"{ALL_INBOXES}{shown}")
            return
        account = self._account(folder.account)
        name = one_line(folder.path[-1] if folder.path else folder.name)
        owner = one_line(account.name) if account is not None else one_line(folder.account)
        if folder.source is not None and folder.source.retired:
            owner += " (retired)"
        self.query_one("#list-pane").border_title = Text(f"{name} · {owner}{shown}")

    async def _read_header(self, folder: Folder | AllInboxes) -> None:
        """Read a folder's counts, or All Inboxes' added up, for the list's header."""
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
        if self.folder is folder and self._search is None:
            self.query_one(ListHeader).show(header)

    def set_scope(self, scope: Scope) -> None:
        """Show the open folder's rows in another scope, during a search once it ends, and keep
        it for the next launch.

        Args:
            scope: The scope.
        """
        self._scope_picked = True
        self.scope = scope
        self.query_one(ScopeSwitch).scope = scope
        if self._explore():  # Explorer's tree, a view's too (#163), read in the scope.
            pass
        elif self.folder is not None and self._search is None:
            self.query_one(MessageList).show(self.folder.source, scope)
        self.run_worker(later(self._keep_scope, scope), group="ui-state", exit_on_error=False)

    async def _saved_scope(self) -> Scope:
        """Read the scope the app was left in, on the data thread (D6).

        Returns:
            The scope, or All when none was kept, or it can't be read: losing it is harmless
            (D19), so that isn't said.
        """
        try:
            return await self.data.call(ui_state.saved_scope)
        except Exception as error:
            logger.warning("the scope switch couldn't be read: %s", type(error).__name__)
            return Scope.ALL

    async def _keep_scope(self, scope: Scope) -> None:
        """Keep a scope picked for the next launch, on the data thread (D6), unless another is
        picked first. Losing it is harmless (D19), so a failure is logged, never said."""
        try:
            await self.data.call(ui_state.keep_scope, scope, wanted=lambda: self.scope is scope)
        except Exception as error:
            logger.warning("the scope switch couldn't be kept: %s", type(error).__name__)

    def _row_folder(self, row: Row | None = None) -> tuple[str, str] | None:
        """Which account and folder a message is in: a search's hit's own folder, or a message's
        it keeps listed (#404), or the one a row says it is in, as a conversation's message and
        a view's row in Explorer do (#163); else the open folder; None when nothing says, as for
        All Inboxes with no row."""
        found = self._search.found if self._search is not None else None
        place = found.place_of((row.kind, row.id)) if found and row else None
        opened = self.folder
        if place is not None:
            return place
        if row is not None and row.place is not None and row.account is not None:
            return row.account, row.place  # A conversation's message, or a view's (#163).
        if isinstance(opened, AllInboxes):  # Each row is of its account's INBOX.
            inbox = opened.inbox_of(row.account) if row is not None else None
            if row is None or row.account is None or inbox is None:
                return None
            return row.account, row.place or inbox.name
        if row is not None and row.place is not None and opened is not None:
            return opened.account, row.place  # A conversation's message.
        if opened is not None:
            return opened.account, opened.name
        return None

    def _folder_label(self, row: Row | None = None) -> str | None:
        """Where a message is, for the reader, such as ``INBOX · Personal``: a search's hit's
        own folder, else the open folder."""
        where = self._row_folder(row)
        if where is None:
            return ALL_INBOXES if isinstance(self.folder, AllInboxes) else None
        account_id, folder = where
        account = self._account(account_id)
        owner = one_line(account.name) if account is not None else one_line(account_id)
        return f"{one_line(folder)} · {owner}"

    def _account_name(self, account: Account) -> str:
        """What the app calls an account, safe to draw."""
        return one_line(account.name) or account.id

    # --- What the panes say ---------------------------------------------------------------

    @_needs_panes
    def on_sidebar_opened(self, event: Sidebar.Opened) -> None:
        """Open the folder the sidebar's cursor landed on, unless it is open already, as after
        the sidebar was read again, and no view hides it."""
        if not self._shows(event.folder) or self._view_shown() is not None:
            self.open_folder(event.folder)

    @_needs_panes
    def on_sidebar_inboxes_opened(self, event: Sidebar.InboxesOpened) -> None:
        """Open All Inboxes when the sidebar's cursor lands on it, unless it is open already."""
        if not isinstance(self.folder, AllInboxes) or self._view_shown() is not None:
            self.open_folder(event.inboxes)

    @_needs_panes
    def on_sidebar_view_opened(self, event: Sidebar.ViewOpened) -> None:
        """Run the view the sidebar's cursor landed on, unless it is shown already."""
        shown = self._view_shown()
        if shown is None or shown.id != event.view.id:
            self.open_view(event.view)

    @_needs_panes
    def on_sidebar_account_opened(self, event: Sidebar.AccountOpened) -> None:
        """Open the last folder of the account whose row the sidebar's cursor landed on, the
        cursor staying there, unless that folder is open already."""
        folder = self._folder_of(event.account)
        if folder is not None and (not self._shows(folder) or self._view_shown() is not None):
            self.open_folder(folder, follow=False)

    def _shows(self, folder: Folder) -> bool:
        """Whether a folder is the one open, by its account and name."""
        opened = self.folder
        return isinstance(opened, Folder) and (opened.account, opened.name) == (
            folder.account,
            folder.name,
        )

    def _view_shown(self) -> View | None:
        """The saved view the list shows, if it shows one."""
        return self._search.view if self._search is not None else None

    @_needs_panes
    def on_scope_switch_changed(self, event: ScopeSwitch.Changed) -> None:
        """Show the scope that was clicked."""
        self.set_scope(event.scope)

    @_needs_panes
    def on_message_list_highlighted(self, event: MessageList.Highlighted) -> None:
        """Show the cursor's message in the reader: its banner at once, its headers once read,
        and its body once opened; or, for a conversation's row, the thread view (#10).

        A message the reader comes to, unread, is marked read as it opens (D21), once: the same
        message that the list reads again, as after ``U``, shows again without being marked
        (#318); and a row that slid under the cursor as the list was read again, in place of
        one the list still holds, shows without being marked, as the user didn't come to it
        (#404). A read mark owed for a message the reader has left is dropped (#407)."""
        reader = self.query_one(ReaderPane)
        row = event.row
        if not event.again:  # The reader comes to it: the read mark is owed if it is unread.
            self._unmarked = None
            self._came = not event.slid
            if row is not None and row.messages == 1 and row.unread and self._came:
                self._unmarked = (row.kind, row.id)
        if row is None or row.messages == 1:  # The thread view goes, and what it owed with it.
            self._unmarked_in_thread = None
        if event.row is not None and event.row.messages > 1:
            reader.show_conversation(event.row, self._folder_label(event.row), again=event.again)
            self._drop_owed_mark_left()
            self.run_worker(
                later(self._open_conversation, event.row),
                group="opening",
                exclusive=True,
                exit_on_error=False,
            )
            return
        reader.show(event.row, None, self._folder_label(event.row))
        self._drop_owed_mark_left()
        if event.row is not None:
            self.run_worker(
                later(self._read_details, event.row),
                group="reader",
                exclusive=True,
                exit_on_error=False,
            )
            self.run_worker(
                later(self._open_message, event.row),
                group="opening",
                exclusive=True,
                exit_on_error=False,
            )

    async def _open_message(self, row: Row) -> None:
        """Open a message for the reader: find it on the data thread, read it on a thread
        worker, then index it for search on the data thread, unless it is indexed already; then
        mark it read, if it was unread as the reader came to it and this is the first opening to
        open it since, so that one the list's own read of its row cut short leaves it to the
        next (#318)."""
        reader = self.query_one(ReaderPane)

        def wanted() -> bool:
            return reader.row is row

        try:
            where = await self.data.call(locate, row.kind, row.id, wanted=wanted)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # Shown in the reader, never as a traceback.
            reader.show_body(row, Problem(f"it can't be found ({error})"))
            return
        if where is None:
            reader.show_body(row, Problem("it's gone from the list since it was read"))
            return
        reader.opening(row, fetching=where.vault_file is None)
        news = self._news.get(where.account, 0)  # So far, as its open begins (#266).
        worker = self.run_worker(
            partial(self._read_message, where, wanted),
            thread=True,
            group="reading",
            exit_on_error=False,
        )
        try:
            result = await worker.wait()
        except WorkerCancelled:  # The run is ending: there is nothing to show it in.
            return
        except WorkerFailed as failed:  # A bug: said in the reader, never as a traceback.
            result = Problem(f"it couldn't be read ({type(failed.error).__name__})")
        reader.show_body(row, result)
        self._open_again_if_over(result, news)
        if isinstance(result, Loaded) and not where.indexed and wanted():
            try:
                await self.data.call(index_opened, where, result.opened.raw)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # Search misses it until next time; the reader shows it.
                logger.warning("an opened message couldn't be indexed: %s", type(error).__name__)
        if isinstance(result, Loaded) and wanted() and self._unmarked == (row.kind, row.id):
            self._unmarked = None  # Once: shown again, as the list reads its row again, it isn't.
            self._mark_read_on_open(row)

    def _mark_read_on_open(self, row: Row) -> None:
        """Set ``\\Seen`` on the server for a message that was just opened, unless
        ``mark_read_on_open = false`` (D21, #9).

        A write already running keeps it from starting, as the TUI runs one write at a time:
        it is owed then, the list showing the message read, as on its way, and made once that
        write has ended, while it is still wanted (:meth:`_make_owed_mark`, #407): while the
        reader still shows the message, ``U`` hasn't taken the mark back, and the header cache
        has the message unread. One is owed at a time, the reader's message's, so holding ``j``
        piles up nothing, and one for a message the reader has left is dropped. ``s`` doesn't
        make it unwanted, as it sets no ``\\Seen``: made after ``s`` on its message, it goes on
        the undo stack under the star, so that ``u`` right after takes the star back first. A
        ``u`` that changes the message's ``\\Seen``, as the write that runs, leaves none owed;
        after ``m`` or ``#`` on it, its job finds it gone from the header cache, and sends
        nothing.

        No read mark starts at all while its account's login is refused (#318), nor while the
        last read of its password failed, as when the keychain is locked or has none for it, or
        the ``password_cmd`` fails (#407): each asked without reading anything, on the UI thread,
        as the status bar asks the first. So nothing shows the message read, no password is
        read, nothing is sent or said, and no other write is turned away as one running. Once a
        login of the account works and ends the refusal, or a read of the password works, the
        next time the reader comes to the message marks it read.

        One that finds the vault's lock held, as a sync's step after its sweep holds it, says
        nothing and waits, and is made once the vault is free, while it is still wanted
        (:meth:`on_read_mark_waits`, #386).

        Args:
            row: The message, as the list showed it.
        """
        if not writing.read_on_open(self.config, row):
            return
        account_id = self._row_account(row.kind, row.id, row)
        account = self._account(account_id) if account_id is not None else None
        if account is None:  # A retired account's mail opens from the vault alone (D7).
            return
        if not self._marks_for(account.id):  # No read, safe on the UI thread (#318, #407).
            return
        change = writing.Change(account, row, add=frozenset({"\\Seen"}))
        self._marks += 1
        mark = _Mark(change, order=self._marks)
        if writing.KIND in self.jobs:  # Owed until that write ends (#407).
            self._owe_read_mark(mark)
            return
        self._make_read_mark(mark)

    def _marks_for(self, account_id: str) -> bool:
        """Whether a read mark may start for an account's mail, as far as the UI thread can tell
        without reading anything or waiting for a login: no refusal of its login stands (#318),
        and the last read of its password didn't fail (#407), as
        :meth:`~mail_archive.core.logins.RefusedLogins.last_read_failed` says.

        Args:
            account_id: The account id.

        Returns:
            True when one may.
        """
        refused = self.logins.refused
        return account_id not in refused and not refused.last_read_failed(account_id)

    # --- The read mark owed while a write runs (#407) ------------------------------------------

    def _reader_key(self) -> tuple[int, int] | None:
        """The message the reader shows, as the keys act on it: the thread view's current one,
        else the message shown; as ``(kind, id)``, or None."""
        reader = self.query_one(ReaderPane)
        row = reader.current if reader.in_conversation else reader.row
        return (row.kind, row.id) if row is not None else None

    def _owe_read_mark(self, mark: _Mark) -> None:
        """Keep a read mark that the write running keeps from starting, to make once that write
        ends (#407): in place of any owed before, which is for a message the reader has left,
        and the list showing its message read meanwhile, as on its way. None is owed for a
        message the write running changes the ``\\Seen`` of, as ``u`` may; one owed while the
        user's flag change to its message runs, as ``s`` pressed as it opened, goes under that
        change's step on the undo stack, once made.

        Args:
            mark: The read mark.
        """
        job = self.jobs.get(writing.KIND)
        undoing = self._undoing
        if job is not None and undoing is not None and undoing[0] is job:
            if mark.key in _seen_changed_by(undoing[1]):  # u puts its \Seen as it was.
                return
        self._drop_owed_mark()  # One at a time: the reader's message's.
        changing = self._changing
        if job is not None and changing is not None and changing.job is job:
            if changing.key == mark.key:
                mark.under = changing
        self._owed = mark
        self.query_one(MessageList).show_flags(mark.key, unread=False)

    def _drop_owed_mark(self) -> _Mark | None:
        """Give up the read mark owed while a write runs, if there is one, and show its message
        as the header cache has it: unread (#407).

        Returns:
            The mark given up, or None.
        """
        mark, self._owed = self._owed, None
        if mark is not None and self._panes_mounted:
            self.query_one(MessageList).show_flags(mark.key, unread=True)
        return mark

    def _drop_owed_mark_left(self) -> None:
        """Give up the read mark owed while a write runs once the reader no longer shows its
        message, as when the cursor has moved to another (#407)."""
        mark = self._owed
        if mark is not None and self._reader_key() != mark.key:
            self._drop_owed_mark()

    def _make_owed_mark(self) -> None:
        """Make the read mark owed while a write ran, once no write runs, if it is still wanted
        (#407): the reader still shows its message, and :meth:`_mark_wanted` says so, as for a
        mark that waits for the vault; its job reads the rest, the header cache having the
        message unread, where the mark first found it, as #386's marks are made. It goes on the
        undo stack under the step of the user's change to its message that kept it from
        starting, if that change made one, else on top. Not wanted, it is given up, and the list
        shows its message unread again."""
        mark = self._owed
        if mark is None or writing.KIND in self.jobs or not self._panes_mounted:
            return
        if self._reader_key() != mark.key or not self._mark_wanted(mark):
            self._drop_owed_mark()
            return
        self._owed = None
        under = mark.under
        beneath = 1 if under is not None and self.undo_stack.last is not under.last else 0
        self._make_read_mark(mark, again=True, beneath=beneath)

    def _take_back_owed_mark(self) -> bool:
        """Take back the read mark that the reader's message owes while a write runs, as ``U``
        on the message, shown read, says how it reads (#407): it is dropped, and the list shows
        the message unread again, so ``U`` isn't turned away as a change running already. So is
        a read mark of the message still owed by its opening, or waiting for the vault from the
        same row. Another read mark of it may be on its way, its job running, or wait from its
        other row, which the UI thread can't tell without a read: so ``U``'s own job, taking
        the mark back, starts once the write running ends (:meth:`_start_taking_back`). It
        reads the header cache: unread still, it sends nothing and says so; read, as another
        read mark of it or another client made it, it takes ``\\Seen`` away, as ``U`` does on
        any read message; and either way it has the app drop a read mark of the message that
        waits for the vault, from either row (:class:`writing.ReadMarkUnwanted`), as #386's
        ``U`` does. Shown unread, as after the list is read again, ``U`` marks it read as ever,
        once the write running lets it.

        Returns:
            Whether it took one back.
        """
        mark = self._owed
        if mark is None or self._reader_key() != mark.key:
            return False
        if self.query_one(MessageList).unread_shown(mark.key) is not False:
            return False
        self._drop_owed_mark()
        self._forget_read_mark(mark.key)  # A mark that waits, from the same row.
        if self._unmarked == mark.key:
            self._unmarked = None
        if self._unmarked_in_thread is not None and self._unmarked_in_thread[0] == mark.key:
            self._unmarked_in_thread = None
        unseen = frozenset({"\\Seen"})
        self._taking_back = dataclasses.replace(mark.change, add=frozenset(), remove=unseen)
        return True

    def _start_taking_back(self) -> None:
        """Start ``U``'s job that takes back a read mark owed while a write ran, once no write
        runs (:meth:`_take_back_owed_mark`, #407). The list shows the message unread already."""
        change = self._taking_back
        if change is None or writing.KIND in self.jobs or not self._panes_mounted:
            return
        self._taking_back = None
        self._start_flags(change, taking_back=True)

    async def _open_conversation(self, row: Row) -> None:
        """Open a conversation for the thread view: read its messages on the data thread, then
        open each as one message is opened, the current one first and then the nearest to it
        (#114), and index it for search.

        A read of the conversation again, as a refresh makes (#165), an open again of what a
        refusal kept (#155), or a row of the same conversation that the list announces afresh,
        as after the read mark's write changed it, starts the opening again, cutting short the
        one under way, but not the read of the message in hand: the reader keeps that read as
        under way, and the opening that follows takes what it gives rather than read the message
        again, so each message is fetched and opened once (#270). A read is wanted while the
        thread view holds its message, not only while the row it began for shows.

        Each message opened unread is marked read once it is indexed, if it is the current one
        then: so once each time the reader comes to it (D21). An opening cut short after the
        message shows, as while it is indexed, leaves that to the next, as it passes the message
        over, opened (#318)."""
        reader = self.query_one(ReaderPane)

        def wanted() -> bool:
            return reader.row is row

        try:  # A search's conversation's messages say whether each is a hit (#289).
            members = await self.data.call(
                listing.conversation_rows, row.members, row.hits, wanted=wanted
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:  # Shown in the reader, never as a traceback.
            reader.show_body(row, Problem(f"its conversation can't be read ({error})"))
            return
        await reader.show_thread(row, members)
        for member in reader.opening_order:
            if not wanted():
                return
            if not reader.wants(row, member):
                self._mark_read_in_thread(member)  # Left to this one by one cut short (#318).
                continue
            reading = reader.under_way(row, member)  # As an opening cut short left it (#270).
            if reading is None:
                try:
                    where = await self.data.call(locate, member.kind, member.id, wanted=wanted)
                except asyncio.CancelledError:
                    raise
                except Exception as error:  # Shown in its card, never as a traceback.
                    reader.show_message(row, member, Problem(f"it can't be found ({error})"))
                    continue
                if where is None:
                    reader.show_message(row, member, Problem("it's gone since it was read"))
                    continue
                news = self._news.get(where.account, 0)  # So far, as its open begins (#266).
                worker = self.run_worker(
                    partial(self._read_message, where, partial(reader.holds, member)),
                    thread=True,
                    group="reading",
                    exit_on_error=False,
                )
                reading = Reading(worker, where, news)
                reader.keep_under_way(row, member, reading)
            try:
                # Shielded, so that cutting this opening short doesn't cut the read short too:
                # it stays under way, for the next opening to take (#270).
                result = await asyncio.shield(reading.worker.wait())
            except WorkerCancelled:  # The run is ending: there is nothing to show it in.
                return
            except WorkerFailed as failed:  # A bug: said in its card, never as a traceback.
                result = Problem(f"it couldn't be read ({type(failed.error).__name__})")
            reader.show_message(row, member, result)
            self._open_again_if_over(result, reading.news)
            where = reading.where
            # Owed (#318), if the reader came to the conversation, rather than it slid (#404).
            if isinstance(result, Loaded) and wanted() and member.unread and self._came:
                self._unmarked_in_thread = ((member.kind, member.id), result)
            if isinstance(result, Loaded) and not where.indexed and wanted():
                try:
                    await self.data.call(index_opened, where, result.opened.raw)
                except asyncio.CancelledError:
                    raise
                except Exception as error:  # Search misses it until next time.
                    logger.warning(
                        "an opened message couldn't be indexed: %s", type(error).__name__
                    )
            self._mark_read_in_thread(member)

    def _mark_read_in_thread(self, member: Row) -> None:
        """Make the read mark that the thread view's opening of one of its messages, unread,
        owes, once: if the message is the current one, the one the thread view shows; the others
        are only laid out beside it, so they stay unread until the reader moves to one (D21). The
        opening that showed the message makes it, once the message is indexed for search; if
        something cut that opening short first, as a read of the conversation again does (#165),
        the next makes it as it passes the message over, opened (#318). ``U`` on the message in
        between drops it.

        Args:
            member: The message, as the opening has it.
        """
        owed = self._unmarked_in_thread
        if owed is None or owed[0] != (member.kind, member.id):
            return
        self._unmarked_in_thread = None  # Made now, or not at all.
        reader = self.query_one(ReaderPane)
        current = reader.current
        if (
            reader.loaded is owed[1]  # As it opened, in the conversation the reader shows still.
            and current is not None
            and (current.kind, current.id) == (member.kind, member.id)
        ):
            self._mark_read_on_open(member)

    def _read_message(self, where: Where, wanted: Callable[[], bool]) -> Loaded | Problem | None:
        """Read and lay out a message, on a thread worker: never on the UI thread (D6).

        Returns:
            The message, why it couldn't be opened, or None when the reader moved on first.
        """
        # Nothing logs in for an account the config doesn't list, as a retired one (D7).
        listed = self._account(where.account) is not None
        try:
            opened = open_message(
                where,
                maildir=self.config.vault / MAILDIR,
                bodies=self.bodies,
                fetch=partial(self.foreground.fetch, wanted=wanted) if listed else None,
            )
        except Skipped:
            return None
        except Unavailable as error:
            if not listed and error.offline:  # Only on a server that nothing reads.
                return Problem("its account isn't in the config file, so its server isn't read")
            if error.refused:  # Now, or before: then nothing logged in (#125).
                return Problem(self.logins.problem(where.account), refused=where.account)
            if error.no_password:  # Opened again once it can be had (#266).
                # In the read's words, then the key that reads the password again (#272).
                why = self.logins.password_problem(str(error))
                return Problem(why, no_password=where.account)
            return Problem(str(error), offline=error.offline)
        try:
            rendered = render(opened.raw, prefer_html=self.config.prefer_html)
        except Exception as error:  # A bug a message could trigger: it costs that one alone.
            logger.warning("a message couldn't be laid out: %s", type(error).__name__)
            return Problem(f"it couldn't be laid out ({type(error).__name__})")
        return Loaded(opened, rendered)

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
            reader.show(row, details, self._folder_label(row))

    @_needs_panes
    def on_message_list_selection_changed(self, event: MessageList.SelectionChanged) -> None:
        """Show how many messages are selected, unless Explorer's tree shows in the list's
        place, whose groups the status bar counts then."""
        if not self._tree_shown():
            self.query_one(StatusBar).set_selected(event.count)

    # --- Actions: every key of the key table ------------------------------------------------

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Keep each action to the panes it works in (D11): selecting and opening a message to
        the list, folds to the reader, and the reader's links, attachments and source to it and
        the list.

        Returns:
            Whether the action can run now.
        """
        if action in ("select", "open_message", "expand_thread", "collapse_thread"):
            return self.focused in (self.query_one(MessageList), self.query_one(ExplorerTree))
        if action == "toggle_folds":
            return self.focused is self.query_one(ReaderPane)
        if action in _MESSAGE_ACTIONS:
            return self._pane() in ("messages", "reader") and not self._tree_shown()
        if action in ("explorer_up", "browse_by", "date_detail"):
            return self._exploring()
        return True

    def _step(self, delta: int) -> None:
        """Move to the next or previous item in the focused pane: a folder in the sidebar; in
        the thread view, a message of the conversation, then the list's next row past its
        last; else a message."""
        sidebar = self.query_one(Sidebar)
        reader = self.query_one(ReaderPane)
        if self.focused is sidebar:
            if delta > 0:
                sidebar.action_cursor_down()
            else:
                sidebar.action_cursor_up()
        elif self.focused is reader and reader.step(delta):
            return
        elif self._tree_shown():
            self.query_one(ExplorerTree).move(delta)
        else:
            self.query_one(MessageList).move(delta)

    def action_next_message(self) -> None:
        """Move to the next message, or the next folder in the sidebar."""
        self._step(1)

    def action_previous_message(self) -> None:
        """Move to the previous message, or the previous folder in the sidebar."""
        self._step(-1)

    def action_page_down(self) -> None:
        """Move the list's cursor, or Explorer's, a screenful down."""
        if self._tree_shown():
            self.query_one(ExplorerTree).page(1)
        else:
            self.query_one(MessageList).page(1)

    def action_page_up(self) -> None:
        """Move the list's cursor, or Explorer's, a screenful up."""
        if self._tree_shown():
            self.query_one(ExplorerTree).page(-1)
        else:
            self.query_one(MessageList).page(-1)

    def action_first_message(self) -> None:
        """Move the list's cursor to the first message, or Explorer's to the first group."""
        if self._tree_shown():
            self.query_one(ExplorerTree).move_to(0)
        else:
            self.query_one(MessageList).move_to(0)

    def action_last_message(self) -> None:
        """Move the list's cursor to the last message, or Explorer's to the last group."""
        if self._tree_shown():
            self.query_one(ExplorerTree).move_to_end()
            return
        messages = self.query_one(MessageList)
        messages.move_to(messages.rows - 1)

    def action_select(self) -> None:
        """Select or deselect the cursor's message, or conversation; in Explorer, its group. A
        message of a search's conversation that doesn't match isn't selected, which is said
        (#289)."""
        if self.focused is self.query_one(ExplorerTree):
            self.query_one(ExplorerTree).toggle_selection()
            return
        messages = self.query_one(MessageList)
        row = messages.current
        if row is not None and row.matches is False:
            self.notify(_UNMATCHED_SELECT, markup=False)
            return
        messages.toggle_selection()

    def action_open_message(self) -> None:
        """Read the cursor's message: in the reader, which takes the list's place when narrow;
        in Explorer, open its group."""
        tree = self.query_one(ExplorerTree)
        if self.focused is tree:
            if not tree.open():
                self.bell()
        elif self.query_one(MessageList).current is not None:
            self._go_to_pane("reader")

    def action_expand_thread(self) -> None:
        """Show the messages of the conversation the list's cursor is on (#10); in Explorer,
        the groups of the cursor's group."""
        tree = self.query_one(ExplorerTree)
        if self.focused is tree:
            done = tree.expand()
        else:
            done = self.query_one(MessageList).expand_conversation()
        if not done:
            self.bell()

    def action_collapse_thread(self) -> None:
        """Hide the expanded conversation's messages; in Explorer, the cursor's group's groups,
        or go to its parent."""
        tree = self.query_one(ExplorerTree)
        if self.focused is tree:
            done = tree.collapse()
        else:
            done = self.query_one(MessageList).collapse_conversation()
        if not done:
            self.bell()

    def action_clear(self) -> None:
        """Clear the selection; with none, close the search, which brings the folder back. In
        the search box, close the search. When narrow, the reader goes back to the list first."""
        box = self.query_one(SearchBox)
        if self.narrow and self.reading:
            self._go_to_pane("messages")
            return
        if self.focused is self.query_one(ExplorerTree):
            if self.query_one(ExplorerTree).deselect_all():
                return
        elif self.focused is not box and self.query_one(MessageList).deselect_all():
            return
        if self._search is not None or box.display:
            self.close_search()

    def _go(self, role: str) -> None:
        """Open the current account's INBOX, Sent or Drafts: in All Inboxes, the cursor's
        row's account's; in Explorer's tree, its conversation's (#163)."""
        if isinstance(self.folder, AllInboxes) and self._tree_shown():
            group = self.query_one(ExplorerTree).current
            account_id = group.account if group is not None else None
        elif isinstance(self.folder, AllInboxes):
            row = self.query_one(MessageList).current
            account_id = row.account if row is not None else None
        else:
            account_id = self.folder.account if self.folder is not None else None
        if account_id is None and self._accounts:
            account_id = self._accounts[0].id
        entry = next((e for e in self._accounts if e.id == account_id), None)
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
            self.notify(f"{entry.name} has no {role.title()} folder.", markup=False)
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

    def action_all_inboxes(self) -> None:
        """Open All Inboxes: every account's INBOX in one list (#12)."""
        inboxes = all_inboxes(self._accounts)
        if inboxes is None:
            self.notify("No account has an INBOX yet: sync first.", markup=False)
            return
        self.open_folder(inboxes)

    def action_scope(self) -> None:
        """Step the scope: All, Server, Vault, then All again."""
        self.set_scope(self.query_one(ScopeSwitch).next_scope())

    def _pane(self) -> str:
        """Which pane of the main screen has the focus, by its name in :data:`PANES`; the list
        if none, as while another screen is over it."""
        node: Widget | None = self.default_screen.focused
        while node is not None:
            if node.id in PANES:
                return node.id
            if node.id == "explorer":  # Explorer's tree, in the list's place.
                return "messages"
            parent = node.parent
            node = parent if isinstance(parent, Widget) else None
        return "messages"

    def _visited(self) -> list[str]:
        """The panes ``tab``, ``h`` and ``l`` move between, left to right: the sidebar while it
        shows, the list and the reader; when narrow, moving to one of the two shows it. While
        Explorer's tree shows, there is no message to read."""
        tree = self._tree_shown()
        return [
            name
            for name in PANES
            if (name != "sidebar" or self.sidebar_shown) and (name != "reader" or not tree)
        ]

    def _pane_widget(self, name: str) -> Widget:
        """A pane's widget, by its name in :data:`PANES`: for the list, Explorer's tree while it
        shows in the list's place."""
        if name == "messages" and self._tree_shown():
            return self.query_one(ExplorerTree)
        return self.query_one(f"#{name}")

    def _go_to_pane(self, name: str) -> None:
        """Focus a pane, by its name in :data:`PANES`; when narrow, the list or the reader
        shows first, in the other's place."""
        if self.narrow and name in ("messages", "reader"):
            self.reading = name == "reader"
            self._lay_out()
        self._pane_widget(name).focus()

    def _step_pane(self, delta: int, *, wrap: bool) -> None:
        """Focus the pane some places to the right, or the left for a negative number."""
        order = self._visited()
        here = self._pane()
        index = order.index(here) + delta if here in order else 0
        if wrap:
            index %= len(order)
        self._go_to_pane(order[max(0, min(index, len(order) - 1))])

    def action_next_pane(self) -> None:
        """Focus the next pane, round to the first."""
        self._step_pane(1, wrap=True)

    def action_previous_pane(self) -> None:
        """Focus the previous pane, round to the last."""
        self._step_pane(-1, wrap=True)

    def action_left_pane(self) -> None:
        """Focus the pane to the left."""
        self._step_pane(-1, wrap=False)

    def action_right_pane(self) -> None:
        """Focus the pane to the right."""
        self._step_pane(1, wrap=False)

    def action_toggle_sidebar(self) -> None:
        """Show the sidebar, with the focus, or hide it."""
        self.sidebar_shown = not self.sidebar_shown
        self._lay_out()
        if self.sidebar_shown:
            self.query_one(Sidebar).focus()

    def action_help(self) -> None:
        """Show the keys in effect."""
        self.push_screen(HelpScreen(self.keys))

    def action_toggle_folds(self) -> None:
        """Open or close every fold of the message in the reader."""
        self.query_one(ReaderPane).toggle_folds()

    def action_open_link(self, number: int | None = None) -> None:
        """Open a link of the message, once its target is shown and confirmed; with no number,
        as from the command palette, list them."""
        self.query_one(ReaderPane).open_link(number)

    def action_list_links(self) -> None:
        """List the message's links."""
        self.query_one(ReaderPane).list_links()

    def action_save_attachment(self) -> None:
        """Save one of the message's attachments where the user says."""
        self.query_one(ReaderPane).save_attachment()

    def action_view_source(self) -> None:
        """Show the message's raw source."""
        self.query_one(ReaderPane).view_source()

    def action_remove_from_vault(self) -> None:
        """Remove from the vault, to the vault bin, once confirmed, and twice for the last copy
        (:mod:`~mail_archive.tui.removing`, #33): out of the reader, the list's selection; else,
        on a conversation, from its row or the thread view, every message of it, but on a
        search's, its hits alone (#289); else the reader's message. A selection or a
        conversation is asked about once for all of its messages (#129)."""
        if "remove" in self.jobs:
            self._tell_running("A removal from your vault is running already")
            return
        asking = (ConfirmRemoval, ConfirmLastCopy)
        if any(isinstance(screen, asking) for screen in self.screen_stack):
            return
        reader = self.query_one(ReaderPane)
        messages = self.query_one(MessageList)
        if self.focused is not reader and messages.display and messages.selected:
            chosen = later(self._ask_removals, sorted(messages.selected), None)
            self.run_worker(chosen, group="removal", exclusive=True, exit_on_error=False)
            return
        row = reader.row
        if reader.in_conversation and row is not None:  # What it stands for (#10, #289).
            whole = later(self._ask_removals, list(row.keys), row)
            self.run_worker(whole, group="removal", exclusive=True, exit_on_error=False)
            return
        why = removing.refusal(row)
        if why is not None or row is None:
            self.notify(why or "", markup=False)
            return
        self.run_worker(
            later(self._ask_removal, row), group="removal", exclusive=True, exit_on_error=False
        )

    async def _ask_removal(self, row: Row) -> None:
        """Read what removing a message takes, on the data thread, then ask."""
        try:
            plan = await self.data.call(plan_removal, row.kind, row.id, self.config.vault)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # Shown as a notification, never as a traceback.
            self.notify(one_line(f"Can't remove it: {error}"), severity="error", markup=False)
            return
        why = removing.nothing_to_remove(plan)
        if why is not None or plan is None:
            self.notify(why or "", markup=False)
            return
        account = self._account(plan.account)
        name = self._account_name(account) if account is not None else one_line(plan.account)
        removal = removing.Removal(
            row,
            plan,
            self.config.bin_retention_days,
            name,
            bin_key=self.keys.shown("vault_bin"),
        )
        self.push_screen(ConfirmRemoval(removal), callback=partial(self._removal_said, removal))

    async def _ask_removals(self, keys: list[tuple[int, int]], conversation: Row | None) -> None:
        """Read what removing several messages takes, on the data thread, then ask once for all
        of them (#129).

        Args:
            keys: The messages, each as ``(kind, id)``.
            conversation: Their conversation's row, when they are its messages, or a search's
                conversation's hits (#289); None for the list's selection.
        """
        try:
            plans = await self.data.call(plan_removals, keys, self.config.vault)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # Shown as a notification, never as a traceback.
            self.notify(one_line(f"Can't remove them: {error}"), severity="error", markup=False)
            return
        of = "chosen"
        if conversation is not None:
            of = removing.of_conversation(conversation, len(plans))
        why = removing.nothing_among(plans, of=of)
        if why is not None:
            self.notify(why, markup=False)
            return
        going = tuple((key, plan) for key, plan in plans.items() if plan is not None and plan.files)
        names = []
        for account_id in dict.fromkeys(plan.account for _, plan in going):
            account = self._account(account_id)
            name = self._account_name(account) if account is not None else one_line(account_id)
            names.append((account_id, name))
        removal = removing.Removals(
            going,
            len(plans) - len(going),
            self.config.bin_retention_days,
            tuple(names),
            bin_key=self.keys.shown("vault_bin"),
            conversation=conversation,
        )
        self.push_screen(ConfirmRemoval(removal), callback=partial(self._removal_said, removal))

    def _removal_said(
        self, removal: removing.Removal | removing.Removals, yes: bool | None
    ) -> None:
        """Ask again for the last copy, or one that may be; else remove it, once said yes to."""
        if yes and removal.asks_twice:
            self.push_screen(ConfirmLastCopy(removal), callback=partial(self._remove, removal))
        elif yes:
            self._remove(removal, True)

    def _remove(self, removal: removing.Removal | removing.Removals, yes: bool | None) -> None:
        """Remove what was confirmed, as a job. Once the list's selection is, it is cleared, as
        ``e`` clears it (#129); any other removal deselects what it takes, its messages and
        their vault rows, whose ids may be given to other messages once they are gone (#300's
        review)."""
        if not yes:
            return
        if "remove" in self.jobs:
            self._tell_running("A removal from your vault is running already")
            return
        messages = self.query_one(MessageList)
        if isinstance(removal, removing.Removals) and removal.conversation is None:
            messages.deselect_all()
        else:
            messages.deselect(removing.taken(removal))
        body = partial(removing.remove, backends=self.backends, config=self.config, removal=removal)
        self.start_job(Job("remove", "Removing from your vault"), body)

    def action_vault_bin(self) -> None:
        """Show the vault bin, where an entry can be put back and the bin purged
        (:mod:`~mail_archive.tui.screens.bin`, #128)."""
        if self._open_screen(BinScreen) is not None:
            return
        self.run_worker(self._open_bin, group="bin-read", exclusive=True, exit_on_error=False)

    async def _open_bin(self) -> None:
        """Read what the vault bin holds, then show it."""
        contents = await self._read_bin()
        if contents is not None and self._open_screen(BinScreen) is None:
            self.push_screen(BinScreen(contents, tz=self._tz))

    async def _read_bin(self) -> removing.BinContents | None:
        """Read what the vault bin holds, on a thread worker (D6): it takes no lock, and
        settles nothing a crash left mid-move.

        Returns:
            What it holds; or None when it couldn't be read, which a notification says, or when
            the run is ending, which nothing says.
        """
        worker = self.run_worker(
            partial(removing.read_bin, self.backends, self.config),
            thread=True,
            group="bin-reading",
            exit_on_error=False,
        )
        try:
            return await worker.wait()
        except WorkerCancelled:  # The run is ending: there is nothing to show it in.
            return None
        except WorkerFailed as failed:  # Said in a notification, never as a traceback.
            error = failed.error
            why = str(error) or type(error).__name__
            self.notify(
                one_line(f"Can't read the vault bin: {why}"), severity="error", markup=False
            )
            return None

    def bin_job_running(self) -> bool:
        """Say whether a vault bin job, a restore or a purge, is running; when one is, say so,
        with the key that stops it (#226).

        The bin screen asks before a question opens, so that none is asked only for its yes to
        be refused. :meth:`restore_from_bin` and :meth:`purge_bin` ask again at the yes, for a
        job that started while the question was open, as one can when keys typed ahead stack
        two questions.

        Returns:
            Whether one is running.
        """
        if "bin" not in self.jobs:
            return False
        self._tell_running("A vault bin job is running already")
        return True

    def restore_from_bin(self, item: removing.BinItem) -> None:
        """Put a vault bin entry's file and record back in the vault, as a job (#128), unless a
        vault bin job is running already (:meth:`bin_job_running`).

        Args:
            item: The entry, as the bin screen listed it, once its restore was confirmed.
        """
        if self.bin_job_running():
            return
        body = partial(removing.restore, backends=self.backends, config=self.config, item=item)
        self.start_job(Job("bin", "Putting it back"), body)

    def purge_bin(self, *, everything: bool) -> None:
        """Purge the vault bin, as a job (#128): the one thing in the TUI that deletes a vault
        file on purpose, and only below ``.bin/`` (D9, invariant 5). What else can delete, and
        what a purge an earlier run was cut short in does, are in
        :mod:`~mail_archive.tui.removing` (#147). Not while a vault bin job is running already
        (:meth:`bin_job_running`).

        Args:
            everything: Delete every entry, rather than those that have waited
                ``bin_retention_days``, once that was confirmed.
        """
        if self.bin_job_running():
            return
        body = partial(
            removing.purge, backends=self.backends, config=self.config, everything=everything
        )
        self.start_job(Job("bin", "Purging the vault bin"), body)

    async def _show_bin_again(self, screen: BinScreen) -> None:
        """Read the vault bin again, after a restore or a purge, and show it in the screen that
        asked, while that is still the open one."""
        contents = await self._read_bin()
        if contents is not None and self._open_screen(BinScreen) is screen:
            screen.show(contents)

    # --- Server writes: flags, move, delete and undo (#9) -----------------------------------

    def action_mark_read(self) -> None:
        """Mark the reader's message read, or unread if it is read, on the server (``U``)."""
        self._toggle_flag("\\Seen")

    def action_star(self) -> None:
        """Star the reader's message, or unstar it if it is starred, on the server (``s``)."""
        self._toggle_flag("\\Flagged")

    def _toggle_flag(self, flag: str) -> None:
        """Turn one flag of the reader's message on or off, as a job, showing it at once. ``U``
        says how the message reads, so a read mark still owed for it, as its opening hasn't
        read it yet, isn't made after it (#318).

        On a message whose read mark waits for the vault (#386), ``U`` takes the mark back while
        the list shows the message read: its job sends nothing while the header cache has the
        message unread, else takes ``\\Seen`` away, as on any read message. Shown unread, as
        after a refresh, ``U`` marks it read as ever, and the mark that waits, wanting the same,
        stays, to send nothing once the cache has it read. ``s`` drops the mark, so that it
        isn't made after the star.

        ``U`` on a message whose read mark is owed while a write runs, shown read, takes it back,
        its own job starting once that write ends, so not turned away as a change running
        already (:meth:`_take_back_owed_mark`, #407). ``s`` can't drop an owed one: it is turned
        away while the write runs, and the ``s`` that runs keeps it, as it sets no ``\\Seen``."""
        if flag == "\\Seen" and self._take_back_owed_mark():
            return
        change = self._change()
        if change is None:
            return
        key = (change.row.kind, change.row.id)
        if flag == "\\Seen":
            if self._unmarked == key:
                self._unmarked = None
            if self._unmarked_in_thread is not None and self._unmarked_in_thread[0] == key:
                self._unmarked_in_thread = None
            if self._take_back_read_mark(change):
                return
        else:
            self._forget_read_mark(key)
        add, remove = writing.flag_change(change.row, flag=flag)
        self._write_flags(dataclasses.replace(change, add=add, remove=remove))

    def _write_flags(
        self, change: writing.Change, *, quiet: bool = False, taking_back: bool = False
    ) -> Job:
        """Change flags on the server as a job, and show the change in the list at once.

        The list shows the new flags before the server answers, and the job's end reads the
        screen's mail again from the cache, which the write has written by then; a write the
        server refused leaves the cache as it was, so the row goes back to what it said (#9).

        Args:
            change: What to change.
            quiet: Whether it is the read mark that opening a message sets, which says nothing
                when it worked, and waits for a vault that another job or command holds (#386).
            taking_back: Whether it is ``U`` taking back a read mark that waits (#386).

        Returns:
            The job.
        """
        unread, starred = writing.shown_flags(change.row, change.add, change.remove)
        self.query_one(MessageList).show_flags(
            (change.row.kind, change.row.id), unread=unread, starred=starred
        )
        return self._start_flags(change, quiet=quiet, taking_back=taking_back)

    def _start_flags(
        self,
        change: writing.Change,
        *,
        quiet: bool = False,
        taking_back: bool = False,
        beneath: int = 0,
    ) -> Job:
        """Start the job of a flag change, which :meth:`_write_flags` has shown. A change of the
        user's that sets no ``\\Seen``, as ``s``, is kept as the one running, so that a read
        mark of its message that it keeps from starting goes under its step (#407).

        Args:
            change: What to change.
            quiet: Whether it is the read mark (#386).
            taking_back: Whether it is ``U`` taking back a read mark that waits (#386).
            beneath: How many of the undo stack's newest steps it goes under: 1 for a read mark
                owed while the user's change to its message ran, which made one (#407).

        Returns:
            The job.
        """
        last = self.undo_stack.last  # Before the job, which may push its own on top.
        body = partial(
            writing.flags,
            backends=self.backends,
            config=self.config,
            stack=self.undo_stack,
            change=change,
            logins=self.logins,  # So a refused password isn't sent again (#238).
            quiet=quiet,
            taking_back=taking_back,
            beneath=beneath,
        )
        job = Job(writing.KIND, writing.WORDS)
        self.start_job(job, body)
        if not quiet and not taking_back and "\\Seen" not in change.add | change.remove:
            self._changing = _Changing(job, (change.row.kind, change.row.id), last)
        return job

    def action_move(self) -> None:
        """Move the reader's message to another folder, once one is picked (``m``)."""
        change = self._change()
        if change is None:
            return
        if any(isinstance(screen, ChooseFolder) for screen in self.screen_stack):
            return
        where = self._row_folder(change.row)
        name = where[1] if where is not None else None
        folders = next((e.folders for e in self._accounts if e.id == change.account.id), ())
        choices = choosable(folders, here=name)
        if not choices:
            self.notify("No other folder of this account can hold mail.", markup=False)
            return
        # The folder the list showed it in, which on Gmail is the label view rather than the
        # folder its rows are synced from: a move between two views is a label change (D2).
        # A search's hit is listed under All Mail itself, so a move from it to a view only
        # adds the view's label (#233).
        listed = next((writing.as_target(f) for f in folders if f.name == name), None)
        asked = dataclasses.replace(change, listed=listed)
        self.push_screen(ChooseFolder(change.row, choices), callback=partial(self._move_to, asked))

    def _move_to(self, change: writing.Change, target: MoveFolder | None) -> None:
        """Move the message to the folder picked, as a job."""
        if target is None:
            return
        body = partial(
            writing.move,
            backends=self.backends,
            config=self.config,
            stack=self.undo_stack,
            change=dataclasses.replace(change, target=target),
            logins=self.logins,
        )
        self._start_write(body, touches=(change.row.kind, change.row.id))

    def action_delete(self) -> None:
        """Delete the reader's message to the server's Trash, once confirmed (``#``, D9)."""
        change = self._change()
        if change is None:
            return
        if any(isinstance(screen, ConfirmDelete) for screen in self.screen_stack):
            return
        folders = next((e.folders for e in self._accounts if e.id == change.account.id), ())
        trash = writing.trash_folder(folders)
        if trash is None:
            self.notify(
                one_line(writing.no_trash(self._account_name(change.account))),
                severity="error",
                markup=False,
            )
            return
        # A plain delete needs no vault copy, but the confirmation has to say when there is
        # none (D9, invariant 1); the row's state is what the list already shows.
        warning = delete_warning(change.row.state.place is not Place.SERVER_ONLY)
        self.push_screen(
            ConfirmDelete(change.row, trash, warning),
            callback=partial(self._delete, dataclasses.replace(change, target=trash)),
        )

    def _delete(self, change: writing.Change, yes: bool | None) -> None:
        """Delete what was confirmed, as a job."""
        if not yes:
            return
        body = partial(
            writing.delete,
            backends=self.backends,
            config=self.config,
            stack=self.undo_stack,
            change=change,
            logins=self.logins,
        )
        self._start_write(body, touches=(change.row.kind, change.row.id))

    def action_undo(self) -> None:
        """Reverse the last change to a server, newest first (``u``): a read mark that waits for
        the vault is the newest, which it takes back, sending nothing (#386)."""
        if writing.KIND in self.jobs:
            self._tell_running("A change to the server is running already")
            return
        if self._take_back_newest_mark():
            return
        step = self.undo_stack.last
        if step is None:
            self.notify("Nothing to undo.", markup=False)
            return
        if not step.undoable:
            self.undo_stack.pop()
            self.notify(
                one_line(f"Can't undo {step.words.lower()}: {step.why_not}"),
                severity="warning",
                markup=False,
            )
            return
        account = self._account(step.account)
        if account is None:
            self.undo_stack.pop()
            self.notify("Can't undo it: its account isn't in the config file.", markup=False)
            return
        self._undo(account, step)

    def _undo(self, account: Account, step: Undoable) -> None:
        """Run the undo of one write as a job. The job's body takes it off the stack, once the
        server and the vault are open, so that a transient failure before that -- the vault
        held by another command -- leaves it to be tried again, as its note says. The step is
        kept as the one being undone, so that no read mark is owed meanwhile for a message
        whose ``\\Seen`` it changes (#407)."""
        body = partial(
            writing.undo,
            backends=self.backends,
            config=self.config,
            stack=self.undo_stack,
            account=account,
            step=step,
            logins=self.logins,
        )
        job = self._start_write(body)
        if job is not None:
            self._undoing = (job, step)

    def _start_write(
        self, body: Callable[[Reporter], None], *, touches: tuple[int, int] | None = None
    ) -> Job | None:
        """Start a write as a job, unless one is running already.

        Args:
            body: What it does, on the worker's thread, given its reporter.
            touches: The message it moves or deletes, as ``(kind, id)``, whose read mark that
                waits for the vault it drops, so that none is made after it (#386); None for
                ``u``, which took any back first.

        Returns:
            The job, or None when one was running already.
        """
        if writing.KIND in self.jobs:
            self._tell_running("A change to the server is running already")
            return None
        if touches is not None:
            self._forget_read_mark(touches)
        job = Job(writing.KIND, writing.WORDS)
        self.start_job(job, body)
        return job

    def _change(self) -> writing.Change | None:
        """What a write would work on: the reader's message, its account, and whether it may be
        changed; None, with a note, when it can't be."""
        if writing.KIND in self.jobs:
            self._tell_running("A change to the server is running already")
            return None
        reader = self.query_one(ReaderPane)
        row = reader.current if reader.in_conversation else reader.row
        account_id = self._row_account(row.kind, row.id, row) if row is not None else None
        account = self._account(account_id) if account_id is not None else None
        why = writing.refusal(row, account=account)
        if why is not None or row is None or account is None:
            self.notify(one_line(why or ""), markup=False)
            return None
        return writing.Change(account, row)

    # --- The read marks that wait for the vault (#386) --------------------------------------

    def _make_read_mark(self, mark: _Mark, *, again: bool = False, beneath: int = 0) -> None:
        """Start a read mark's job, showing its message read at once, as a flag change does: a
        quiet one, which says nothing when it works, and waits for a vault whose lock another
        job or command holds (D21, #386).

        Args:
            mark: The read mark.
            again: Whether it is made late, having waited for the vault (#386) or for a write
                that kept it from starting (#407): the list shows its message read again, each
                row's star as it is now, since the row the read mark has is as old as the
                opening that set it.
            beneath: How many of the undo stack's newest steps it goes under (#407).
        """
        self._forget_read_mark(mark.key)  # Made by this one, whether it waited or another did.
        if again:
            self.query_one(MessageList).show_flags(mark.key, unread=False)
            job = self._start_flags(mark.change, quiet=True, beneath=beneath)
        else:
            job = self._write_flags(mark.change, quiet=True)
        self._marking = _Marking(job, mark)

    def on_read_mark_waits(self, message: writing.ReadMarkWaits) -> None:
        """Keep the read mark that found the vault's lock held, to make again once the vault is
        free, while it is still wanted (#386). It says nothing; its job ends, so that no other
        write waits for it; and the list goes on showing its message read, as on its way.

        One read mark waits for each message, by where its job found it on the server, so that
        one opened from the message's other row, as its vault row in the Vault scope and its
        server row in the others are two, takes the place of the one that waited: ``U`` and
        ``u`` then take back the one there is. :attr:`mark_most` wait at most: past that, the
        oldest is left to the next time the reader comes to its message, or ``U``, and the list
        shows that message unread again, as the cache has it; so is one whose job couldn't find
        its message, as the header cache couldn't be read. As the run ends, with the panes gone,
        none waits."""
        marking = self._marking
        if marking is None or marking.job is not message.job or not self._panes_mounted:
            return
        marking.waits = True
        mark = marking.mark
        if message.at is None:  # Not to be told from its message's other row's: left.
            self.query_one(MessageList).show_flags(mark.key, unread=True)
            return
        mark.change = dataclasses.replace(mark.change, at=message.at)  # Made late, it changes it.
        if mark.idle is None:
            mark.idle = time.monotonic()
        self._waiting[message.at] = mark  # In place of one from the message's other row.
        while len(self._waiting) > self.mark_most:
            oldest = min(self._waiting.values(), key=_opened)
            self._drop_read_mark(oldest)
            self.query_one(MessageList).show_flags(oldest.key, unread=True)
        self._arm_mark_timer()

    def _try_read_mark(self) -> None:
        """Make the read marks that wait for the vault, one at a time, the oldest first, once
        no write runs: each one still wanted, once a thread worker finds the vault's lock free
        (:func:`writing.vault_free`), so that neither a write's job nor the write slot waits on
        the lock (#386). The end of each one's job tries the next.

        One look is under way at a time, as a drive that is slow to answer, such as an
        automount whose drive went away, can hold up its thread; asked for meanwhile, another
        follows it, unless that one made a read mark."""
        if not self._waiting or writing.KIND in self.jobs or not self._panes_mounted:
            return
        unwanted = [mark for mark in self._waiting.values() if not self._mark_wanted(mark)]
        if unwanted:
            self._drop_read_marks(unwanted)
            if not self._waiting:
                return
        if self._looking:
            self._look_again = True
            return
        self._looking = True
        self.run_worker(later(self._make_read_mark_if_free), group="read-mark", exit_on_error=False)

    async def _make_read_mark_if_free(self) -> None:
        """Look at the vault for the read marks that wait, on a thread worker, then make the
        oldest one still wanted, if the vault is free and no write runs; or look again, if asked
        to meanwhile (#386)."""
        try:
            worker = self.run_worker(
                partial(writing.vault_free, self.backends, self.config),
                thread=True,
                group="read-mark-vault",
                exit_on_error=False,
            )
            try:
                free = await worker.wait()
            except WorkerCancelled:  # The run is ending.
                return
            except WorkerFailed:  # A bug: the read mark's job says what's wrong, as ever.
                free = True
        finally:
            self._looking = False
        again, self._look_again = self._look_again, False
        wanted = [mark for mark in self._waiting.values() if self._mark_wanted(mark)]
        if free and wanted and writing.KIND not in self.jobs and self._panes_mounted:
            self._make_read_mark(min(wanted, key=_opened), again=True)
        elif again:
            self._try_read_mark()

    def _mark_wanted(self, mark: _Mark) -> bool:
        """Whether a read mark that waits, or is owed, is still wanted, as far as the UI thread
        can tell without reading anything: the setting is on, its account is still in the
        config file, and no refusal of its login stands, nor a failed read of its password,
        while which no read mark starts (#318, #407). Its job reads the rest: whether the header
        cache has the message, unread (#386)."""
        account_id = mark.change.account.id
        return (
            writing.read_on_open(self.config, mark.change.row)
            and self._account(account_id) is not None
            and self._marks_for(account_id)
        )

    def _arm_mark_timer(self) -> None:
        """Look at the vault again in :attr:`mark_seconds`, for the read marks that wait."""
        if self._mark_timer is None:
            self._mark_timer = self.set_timer(self.mark_seconds, self._mark_tick, name="mark")

    def _mark_tick(self) -> None:
        """Look at the vault for the read marks that wait, every :attr:`mark_seconds` while no
        job of the app's own runs, as one of them may hold the lock, and its end looks itself
        (:meth:`on_job_ended`); and give each read mark up once it has waited :attr:`mark_wait`
        seconds with none running, for a lock another command keeps (#386)."""
        self._mark_timer = None
        if not self._waiting:
            return
        now = time.monotonic()
        if self.jobs:  # Each one's wait counts from the end of the app's own jobs.
            for mark in self._waiting.values():
                mark.idle = now
        else:
            stale = [
                mark
                for mark in self._waiting.values()
                if mark.idle is not None and now - mark.idle >= self.mark_wait
            ]
            if stale:
                self._drop_read_marks(stale)
            self._try_read_mark()
        if self._waiting:
            self._arm_mark_timer()

    def _drop_read_marks(self, marks: Iterable[_Mark]) -> None:
        """Give up read marks that wait: the next time the reader comes to each one's message,
        or ``U``, marks it read instead, as before #386. The screen's mail is read again, so
        that the list shows the messages as the cache has them: unread.

        Args:
            marks: The read marks.
        """
        for mark in marks:
            self._drop_read_mark(mark)
        if self._panes_mounted:
            self.refresh_mail()

    def _drop_read_mark(self, mark: _Mark) -> None:
        """Stop a read mark waiting for the vault, if it waits (#386).

        Args:
            mark: The read mark.
        """
        at = mark.change.at
        if at is not None and self._waiting.get(at) is mark:
            del self._waiting[at]

    def _waiting_from(self, key: tuple[int, int]) -> _Mark | None:
        """The read mark that waits for the vault, opened from a row, if one does (#386).

        Args:
            key: The row, as ``(kind, id)``.

        Returns:
            The read mark, or None.
        """
        return next((mark for mark in self._waiting.values() if mark.key == key), None)

    def _take_back_read_mark(self, change: writing.Change) -> bool:
        """Take back the read mark that waits for the vault for ``U``'s message, as ``U``
        takes back one made, while the list shows the message read, as ``U`` says how it reads
        (#386). Its job sends nothing, taking neither the vault's lock nor a login, while the
        header cache has the message unread, as it does unless another client read it
        meanwhile; then it takes ``\\Seen`` away, as ``U`` does on any read message.

        Args:
            change: ``U``'s message and its account.

        Returns:
            Whether it took one back, starting its job.
        """
        key = (change.row.kind, change.row.id)
        mark = self._waiting_from(key)
        if mark is None or self.query_one(MessageList).unread_shown(key) is not False:
            return False
        self._drop_read_mark(mark)
        unseen = dataclasses.replace(change, add=frozenset(), remove=frozenset({"\\Seen"}))
        self._write_flags(unseen, taking_back=True)
        return True

    def _take_back_newest_mark(self) -> bool:
        """Take back the newest read mark that waits for the vault, as ``u`` takes back the
        newest change, before any on the undo stack, wherever the reader is: nothing is sent,
        the list shows its message unread again, and the note names it (#386).

        Returns:
            Whether one waited, which then needs no job.
        """
        mark = max(self._waiting.values(), key=_opened, default=None)
        if mark is None:
            return False
        self._drop_read_mark(mark)
        self.query_one(MessageList).show_flags(mark.key, unread=True)
        self.refresh_mail()  # The reader's row too, as the cache has it.
        self.notify(one_line(_TOOK_BACK.format(subject(mark.change.row.subject))), markup=False)
        return True

    def _forget_read_mark(self, key: tuple[int, int]) -> None:
        """Drop the read mark that waits for the vault opened from a row, if one waits: for a
        message that a write of the user's is about to change, so that it isn't made after that
        write, which it could undo; or that a read mark is made for now (#386). A write's own end
        shows the message as the cache has it.

        Args:
            key: The row, as ``(kind, id)``.
        """
        mark = self._waiting_from(key)
        if mark is not None:
            self._drop_read_mark(mark)

    def on_read_mark_unwanted(self, message: writing.ReadMarkUnwanted) -> None:
        """Drop the read mark that waits for the vault for a message that ``U`` is about to
        take ``\\Seen`` away from, or ``s`` to star or unstar, whichever of its rows it was
        opened from: it may be the message's other row, in another scope, whose mark the UI
        thread can't tell from another message's without a read. This comes before the write's
        end, whose look at the vault would make the mark, undoing ``U`` (#386)."""
        mark = self._waiting.get(message.at)
        if mark is not None:
            self._drop_read_mark(mark)

    def action_settings(self) -> None:
        """Show the settings: the files, the look and the accounts."""
        if not any(isinstance(screen, SettingsScreen) for screen in self.screen_stack):
            self.push_screen(SettingsScreen())

    # --- The layout: three panes, or one of the list and the reader when narrow -------------

    def on_resize(self, event: events.Resize) -> None:
        """Lay the panes out again for the terminal's new width."""
        self._fit(event.size.width)

    def _fit(self, width: int) -> None:
        """Lay the panes out for a width, once it crosses :data:`NARROW`: when narrow, the list
        or the reader, whichever had the focus, without the sidebar; when wide, all three."""
        narrow = width < NARROW
        if narrow == self.narrow:
            return
        self.narrow = narrow
        self.sidebar_shown = not narrow
        self.reading = narrow and self._mounted and self._pane() == "reader"
        self._lay_out()

    def _lay_out(self) -> None:
        """Show the panes the layout has, and keep the focus in one of them."""
        if not self._mounted:  # Not composed yet: the mount lays them out.
            return
        panes = self.query_one("#panes")
        panes.set_class(self.narrow, "-narrow")
        panes.set_class(self.narrow and self.reading, "-reading")
        panes.set_class(not self.sidebar_shown, "-no-sidebar")
        main = "reader" if self.narrow and self.reading else "messages"
        shown = {main} if self.narrow else {"messages", "reader"}
        if self._tree_shown():
            shown.discard("reader")
        if self.sidebar_shown:
            shown.add("sidebar")
        if self._pane() not in shown:
            self._pane_widget(main).focus()

    # --- Archive, sync and cancel: jobs on thread workers (D6) ------------------------------

    def action_archive(self) -> None:
        """Archive what is chosen: in the sidebar, the folder or account under its cursor; in
        the reader, its message; else the list's selection, or the cursor's message.

        It logs in through :attr:`logins`, so an account whose login the server refused is left
        out, with no login, until its password changes or ``ctrl+r``'s login works (#151)."""
        if "archive" in self.jobs:
            self._tell_running("An archive is running already")
            return
        if self.focused is self.query_one(ExplorerTree):
            self._archive_groups()
            return
        requests = self._archive_requests()
        if isinstance(requests, str):
            self.notify(requests, markup=False)
            return
        job = Job("archive", "Archiving")
        body = partial(
            archiving.archive,
            backends=self.backends,
            config=self.config,
            requests=requests,
            logins=self.logins,
            batch_size=self.archive_batch_size,
        )
        self.start_job(job, body)

    def _archive_requests(self) -> list[ArchiveRequest] | str:
        """Work out what ``e`` archives now, from what is on the screen, without the disk.

        Returns:
            One request for each account, or why there's nothing to archive.
        """
        sidebar = self.query_one(Sidebar)
        if self.focused is sidebar:
            node = sidebar.cursor_node
            data = node.data if node is not None else None
            if isinstance(data, Account):
                name = self._account_name(data)
                return [ArchiveRequest(data, name, name)]
            if isinstance(data, RetiredAccount):  # Nothing reads its server (D7).
                return f"Nothing to archive from {one_line(data.account)}: it's retired."
            if isinstance(data, Folder) and data.source is not None:
                return self._folder_request(data)
            if isinstance(data, AllInboxes):  # Each INBOX, but a retired account's (D7).
                asked = [self._folder_request(folder) for folder in data.inboxes]
                requests = [one for each in asked if isinstance(each, list) for one in each]
                return requests or "Nothing to archive from All Inboxes: no inbox can be."
            return "Nothing to archive there: put the sidebar's cursor on a folder or account."
        messages = self.query_one(MessageList)
        row = messages.current
        chosen = self.focused is not self.query_one(ReaderPane) and bool(messages.selected)
        if chosen:
            keys = set(messages.selected)
        else:
            # A conversation's row stands for every message of it (#10); a search's, for its
            # hits alone, and a message of it that doesn't match, for none (#289).
            keys = set(row.keys) if row is not None else set()
        if not keys and row is not None and row.matches is False:
            return _UNMATCHED_ARCHIVE
        if not keys:
            return "Nothing to archive: no message is chosen."
        by_account: dict[str, list[int]] = {}
        for kind, row_id in keys:
            account = self._row_account(kind, row_id)
            if kind == SERVER and account is not None:
                by_account.setdefault(account, []).append(row_id)
        if not by_account:
            return "Nothing to archive: your vault holds it already."
        requests = []
        for account_id, ids in by_account.items():
            account = self._account(account_id)
            if account is not None:
                name = self._account_name(account)
                requests.append(ArchiveRequest(account, name, name, ids=tuple(sorted(ids))))
        if not requests:
            return "Nothing to archive: its account isn't in the config file."
        if chosen:
            messages.deselect_all()
        return requests

    def _folder_request(self, folder: Folder) -> list[ArchiveRequest] | str:
        """Archive a folder: by its name; a Gmail view, by its rows (D2)."""
        account = self._account(folder.account)
        source = folder.source
        owner = self._account_name(account) if account is not None else one_line(folder.account)
        label = f"{one_line(folder.name)} · {owner}"
        short = one_line(folder.path[-1] if folder.path else folder.name)
        if source is not None and source.retired:
            return f"Nothing to archive from {label}: its account is retired."
        if account is None or source is None:
            return f"Nothing to archive from {label}: its account isn't in the config file."
        if source.server_folder is None:
            return f"Nothing to archive from {label}: the server no longer lists it."
        if source.label is not None or source.flag is not None:
            return [ArchiveRequest(account, label, short, view=source)]
        return [ArchiveRequest(account, label, short, folder=folder.name)]

    def _row_account(self, kind: int, row_id: int, row: Row | None = None) -> str | None:
        """The account of a row the list shows: a search's hit's, or a message's it keeps listed
        (#404), else the row's own, as All Inboxes' rows each say, else the open folder's.
        During a search, a message of a conversation that isn't a hit, as the thread view shows
        (#289), is its row's, which says it; None when that isn't given."""
        found = self._search.found if self._search is not None else None
        if found is not None:
            place = found.place_of((kind, row_id))
            if place is None:  # Not a hit: a conversation's message that doesn't match.
                return row.account if row is not None else None
            return place[0]
        owner = self.query_one(MessageList).account_of((kind, row_id))
        if owner is not None:
            return owner
        return self.folder.account if isinstance(self.folder, Folder) else None

    # --- Bulk operations and archive & delete (#15) ------------------------------------------

    def action_bulk(self) -> None:
        """Open bulk operations on the open folder (``B``, #15): its mail by year, preset or
        custom range, then Archive, Delete or Archive & delete, then the review. The years and
        the counts are read on the data thread, the review's dry run on a thread worker."""
        if self._open_screen(BulkScreen) is not None or self._open_screen(ReviewScreen):
            return
        target = self._bulk_target()
        if isinstance(target, str):
            self.notify(target, markup=False)
            return
        if self._shown_place() is None and self._search is not None:
            self.notify(
                "Bulk operations work on the whole folder by its dates, not on the search typed "
                "over it.",
                markup=False,
            )
        self.run_worker(later(self._ask_bulk, target), group="bulk-ask", exit_on_error=False)

    def _bulk_target(self) -> ArchiveRequest | str:
        """What ``B`` works on: the open folder, by its name, or a Gmail view by its rows (D2),
        a search typed over it or not; without the disk.

        Returns:
            The request, with no dates yet; or why there's nothing to work on.
        """
        place = self._shown_place()
        if place is None and self._search is not None:  # A search typed: the folder under it.
            place = self.folder
        if not isinstance(place, Folder) or place.source is None:
            return "Bulk operations work on one folder: open one of an account's folders."
        account = self._account(place.account)
        source = place.source
        owner = self._account_name(account) if account is not None else one_line(place.account)
        label = f"{one_line(place.name)} · {owner}"
        if source.retired:
            return f"No bulk operations on {label}: its account is retired."
        if account is None:
            return f"No bulk operations on {label}: its account isn't in the config file."
        if source.server_folder is None:
            return f"No bulk operations on {label}: the server no longer lists it."
        short = one_line(place.path[-1] if place.path else place.name)
        if source.label is not None or source.flag is not None:
            return ArchiveRequest(account, label, short, view=source)
        return ArchiveRequest(account, label, short, folder=place.name)

    async def _ask_bulk(self, target: ArchiveRequest) -> None:
        """Read the years of the folder's mail on the data thread, then open the first step."""
        try:
            ids = (
                None
                if target.view is None
                else await self.data.call(listing.server_ids, target.view)
            )
            years = await self.data.call(
                partial(bulk.years, folder=target.folder, ids=ids, tz=self._tz), target.account.id
            )
        except Exception as error:  # Shown as a notification, never as a traceback.
            self.notify(one_line(f"Can't count the mail: {error}"), severity="error", markup=False)
            return
        if self._open_screen(BulkScreen) is not None:
            return
        screen = BulkScreen(
            target.label,
            years,
            bulk.today(self._now(), self._tz),
            self._tz,
            counter=partial(self._count_bulk, target, ids),
            review=partial(self._review_bulk, target),
        )
        self.push_screen(screen)

    async def _count_bulk(
        self, target: ArchiveRequest, ids: list[int] | None, picked: DateRange
    ) -> int:
        """Count the messages some dates pick, as archive & delete would select them."""
        counted = partial(
            selection_counts,
            ranges=[(picked.after, picked.before)],
            folder=target.folder,
            ids=ids,
        )
        (number,) = await self.data.call(counted, target.account.id)
        return number

    def _review_bulk(
        self, target: ArchiveRequest, choice: BulkChoice, cancel: threading.Event
    ) -> bool:
        """Make the review of what bulk operations' first step picked, unless ``cancel`` is set
        first; it shows only while that step is open (#15's review).

        Returns:
            Whether the review is on its way: not while another is.
        """
        after, before = choice.picked.bounds
        request = dataclasses.replace(target, after=after, before=before)
        origin = self.screen if isinstance(self.screen, BulkScreen) else None
        return self._start_review(
            request, choice.action, choice.picked.words, cancel=cancel, origin=origin
        )

    def action_archive_delete(self) -> None:
        """Archive & delete what is chosen (``D``, #15): out of the reader, the list's
        selection; else the reader's or the cursor's message, a conversation's row standing for
        every message of it; in Explorer's tree, the selected groups or the cursor's, as ``e``
        takes them. The review comes first, and it starts once DELETE is typed."""
        if self._open_screen(ReviewScreen) is not None or self._reviewing:
            return
        if self.focused is self.query_one(ExplorerTree):
            self._archive_delete_groups()
            return
        request = self._chosen_request()
        if isinstance(request, str):
            self.notify(request, markup=False)
            return
        self._start_review(request, Action.ARCHIVE_DELETE, "")

    def _archive_delete_groups(self) -> None:
        """Review archive & delete of what ``D`` takes in Explorer's tree: the selected groups,
        else the cursor's; each the server rows the List lists in it, read on the data thread,
        as ``e`` reads them (:meth:`_archive_groups`), all of one account."""
        tree = self.query_one(ExplorerTree)
        place = self._shown_place()
        source = self._explored(place) if place is not None else None
        chosen = tree.chosen or ([tree.current] if tree.current is not None else [])
        if place is None or source is None or not chosen:
            self.notify("Nothing to archive & delete: no group is chosen.", markup=False)
            return
        if isinstance(source, Source) and source.retired:
            self.notify("Nothing to archive & delete: its account is retired.", markup=False)
            return
        mode = self._position_of(place).mode
        withins = [explorer.within(mode, group.path, tz=self._tz) for group in chosen]
        names = (
            " › ".join(tree.crumbs(chosen[0].path))
            if len(chosen) == 1
            else count(len(chosen), "group")
        )
        self._reviewing = True
        self.run_worker(
            later(
                self._review_groups, source, [each for each in withins if each is not None], names
            ),
            group="bulk-groups",
            exit_on_error=False,
        )

    async def _review_groups(
        self, source: listing.Listed, withins: list[listing.Within], names: str
    ) -> None:
        """Read the chosen groups' server rows on the data thread, then review their archive &
        delete, if they are all of one account the config file lists."""
        try:
            found = await self.data.call(explorer.server_rows, source, self.scope, withins)
        except Exception as error:  # Shown as a notification, never as a traceback.
            self._reviewing = False
            self.notify(one_line(f"Can't read the groups: {error}"), severity="error", markup=False)
            return
        self._reviewing = False
        rows = {account_id: ids for account_id, ids in found.items() if ids}
        if not rows:
            self.notify("Nothing to archive & delete: none of it is on the server.", markup=False)
            return
        if len(rows) > 1:
            self.notify(
                "Archive & delete works on one account's mail at a time: choose one's.",
                markup=False,
            )
            return
        ((account_id, ids),) = rows.items()
        account = self._account(account_id)
        if account is None:
            self.notify(
                "Nothing to archive & delete: its account isn't in the config file.", markup=False
            )
            return
        label = f"{names} · {self._account_name(account)}"
        request = ArchiveRequest(account, label, names, ids=tuple(sorted(ids)))
        self._start_review(request, Action.ARCHIVE_DELETE, "")

    def _chosen_request(self) -> ArchiveRequest | str:
        """What ``D`` works on, from what is on the screen, without the disk: the server rows
        chosen, all of one account. Never a row the screen doesn't show: from the sidebar, or
        while Explorer's tree hides the list, it works on nothing (#15's review).

        Returns:
            The request, by the rows' ids; or why there's nothing to work on.
        """
        if self.focused is self.query_one(Sidebar) or self._tree_shown():
            return (
                "D works on the list's selection or message, or on Explorer's groups: move "
                "there first. B works on a folder's mail by its dates."
            )
        messages = self.query_one(MessageList)
        reader = self.query_one(ReaderPane)
        row = None
        if self.focused is not reader and messages.selected:
            keys = set(messages.selected)
        else:
            if self.focused is reader:
                row = reader.current if reader.in_conversation else reader.row
            else:
                row = messages.current
            keys = set(row.keys) if row is not None else set()
        by_account: dict[str, list[int]] = {}
        for kind, row_id in keys:
            account_id = self._row_account(kind, row_id)
            if kind == SERVER and account_id is not None:
                by_account.setdefault(account_id, []).append(row_id)
        if not by_account:
            return "Nothing to archive & delete: no message chosen is on the server."
        if len(by_account) > 1:
            return "Archive & delete works on one account's mail at a time: choose one's."
        ((account_id, ids),) = by_account.items()
        account = self._account(account_id)
        if account is None:
            return "Nothing to archive & delete: its account isn't in the config file."
        # Named by the server rows it takes, which a row's vault copies don't add to; a lone
        # message by its subject (D20: drawn through one_line()).
        if row is None:
            words = count(len(ids), "chosen message")
        elif len(ids) == 1 and row.subject:
            words = one_line(row.subject)
        else:
            words = "the message" if len(ids) == 1 else f"{len(ids):,} messages"
        label = f"{words} · {self._account_name(account)}"
        return ArchiveRequest(account, label, words, ids=tuple(sorted(ids)))

    def _start_review(
        self,
        request: ArchiveRequest,
        action: Action,
        words: str,
        *,
        cancel: threading.Event | None = None,
        origin: Screen[Any] | None = None,
    ) -> bool:
        """Make a bulk action's dry run on a thread worker, then show its review, one at a
        time (#15).

        Args:
            request: What the action works on.
            action: What it does.
            words: The dates picked, as the first step calls them.
            cancel: Set to drop the review, before its login is sent if it hasn't been.
            origin: The first step that asked for it, which must still be open to show it.

        Returns:
            Whether it is on its way: not while another is, nor while a job of the kind it
            would start runs, which is said now, before the review, so the picks stay.
        """
        if self._reviewing:
            return False
        running = (
            ("archive", "An archive is running already")
            if action is Action.ARCHIVE
            else (writing.KIND, "A change to the server is running already")
        )
        if running[0] in self.jobs:
            self._tell_running(running[1])
            return False
        self._reviewing = True
        self.run_worker(
            partial(self._make_review, request, action, words, cancel, origin),
            thread=True,
            name="review",
            group="bulk-review",
            exit_on_error=False,
        )
        return True

    def _make_review(
        self,
        request: ArchiveRequest,
        action: Action,
        words: str,
        cancel: threading.Event | None,
        origin: Screen[Any] | None,
    ) -> None:
        """Make the dry run on the worker's thread, never the UI's (D6), and hand it over."""
        try:
            found = clearing.review(
                self.backends,
                self.config,
                request,
                action,
                words=words,
                logins=self.logins,
                cancel=cancel,
            )
        except Exception as error:  # Shown in the review, never as a traceback.
            problem = one_line(f"Can't make the review: {error}")
            found = Review(request, action, words, problem=problem)
        try:
            self.call_from_thread(self._show_review, found, cancel, origin)
        except RuntimeError:  # The app has stopped meanwhile.
            return

    def _show_review(
        self,
        review: Review | None,
        cancel: threading.Event | None = None,
        origin: Screen[Any] | None = None,
    ) -> None:
        """Show a bulk action's review, over bulk operations' first step, if it is open; drop
        one cancelled, or whose first step has closed meanwhile (#15's review)."""
        self._reviewing = False
        if review is None or (cancel is not None and cancel.is_set()):
            return
        if origin is not None and origin not in self.screen_stack:
            return
        if self._open_screen(ReviewScreen) is not None:
            return
        self.push_screen(
            ReviewScreen(review, self.glyphs), callback=partial(self._reviewed, review)
        )

    def _reviewed(self, review: Review, started: Started | None) -> None:
        """Start what the review was told to, as a job, closing bulk operations' first step;
        sent back, do nothing (#15)."""
        if started is None:
            return
        if isinstance(self.screen, BulkScreen):
            self.pop_screen()
        request = review.request
        if review.action is Action.ARCHIVE:
            if "archive" in self.jobs:
                self._tell_running("An archive is running already")
                return
            body = partial(
                archiving.archive,
                backends=self.backends,
                config=self.config,
                requests=[request],
                logins=self.logins,
                batch_size=self.archive_batch_size,
            )
            self.start_job(Job("archive", "Archiving"), body)
            return
        if writing.KIND in self.jobs:
            self._tell_running("A change to the server is running already")
            return
        # Each action that takes mail off the server is named here: one this doesn't know, as
        # #16's would be until it is added, starts nothing rather than archive & delete.
        match review.action:
            case Action.DELETE:
                body = partial(
                    clearing.bulk_delete,
                    backends=self.backends,
                    config=self.config,
                    request=request,
                    rows=review.rows,
                    logins=self.logins,
                    batch_size=self.archive_batch_size,
                )
                self.start_job(Job(writing.KIND, clearing.DELETE_WORDS), body)
            case Action.ARCHIVE_DELETE:
                body = partial(
                    clearing.archive_delete,
                    backends=self.backends,
                    config=self.config,
                    request=request,
                    rows=review.rows,
                    verify=started.verify,
                    logins=self.logins,
                    batch_size=self.archive_batch_size,
                )
                self.start_job(Job(writing.KIND, clearing.WORDS), body)
            case _:
                self.notify(
                    f"Nothing started: {one_line(review.action.value)} has no job in this build.",
                    severity="error",
                    markup=False,
                )

    def _look_for_unfinished(self) -> None:
        """Find the jobs a run left unfinished, on a thread worker, and offer them in the
        recovery banner (#15)."""
        found = clearing.unfinished(self.backends, self.config, self._tz)
        if not found:
            return
        try:
            self.call_from_thread(self._offer_recovery, found)
        except RuntimeError:  # The app has stopped meanwhile.
            return

    def _offer_recovery(self, found: list[Unfinished]) -> None:
        """Show the recovery banner, unless it is open."""
        if self._open_screen(RecoveryBanner) is not None:
            return
        self.push_screen(RecoveryBanner(found), callback=self._recover)

    def _recover(self, answer: tuple[str, int] | None) -> None:
        """Resume or cancel the job the banner was told to, as a write job, one at a time."""
        if answer is None:
            return
        verb, job_id = answer
        if writing.KIND in self.jobs:
            self._tell_running("A change to the server is running already")
            return
        if verb == CANCEL:
            body = partial(
                clearing.cancel, backends=self.backends, config=self.config, job_id=job_id
            )
            self.start_job(Job(writing.KIND, f"Cancelling job {job_id}"), body)
            return
        body = partial(
            clearing.resume,
            backends=self.backends,
            config=self.config,
            job_id=job_id,
            logins=self.logins,
            batch_size=self.archive_batch_size,
        )
        self.start_job(Job(writing.KIND, f"Carrying on job {job_id}"), body)

    def action_export(self) -> None:
        """Export vault mail to an MBOX file or ``.eml`` files (#17), once a format and a path
        are given: in the sidebar, the folder, All Inboxes or the view under its cursor; else,
        out of the reader, the list's selection; else the reader's or the cursor's message, a
        conversation's row standing for every message of it, and a search's for its hits
        alone (#289). Only vault copies are written; the rest are counted."""
        if "export" in self.jobs:
            self._tell_running("An export is running already")
            return
        if any(isinstance(screen, ExportScreen) for screen in self.screen_stack):
            return
        target = self._export_target()
        if isinstance(target, str):
            self.notify(target, markup=False)
            return
        self.run_worker(
            partial(self._prepare_export, target),
            thread=True,
            group="export-ask",
            exit_on_error=False,
        )

    def _export_target(self) -> exporting.Target | str:
        """Work out what ``X`` exports, from what is on the screen, without the disk.

        Returns:
            What it exports, or why there's nothing to export.
        """
        sidebar = self.query_one(Sidebar)
        if self.focused is sidebar:
            node = sidebar.cursor_node
            data = node.data if node is not None else None
            if isinstance(data, Folder) and data.source is not None:
                account = self._account(data.account)
                owner = self._account_name(account) if account else one_line(data.account)
                short = data.path[-1] if data.path else data.name
                label = f"{one_line(data.name)} · {owner}"
                return exporting.Target(label, short, listed=data.source)
            if isinstance(data, AllInboxes):
                return exporting.Target("All Inboxes", "All Inboxes", listed=data.source)
            if isinstance(data, View):
                listed = self._explored(data)
                if listed is None:
                    return f"Can't export {one_line(data.name)}: its query can't be read."
                return exporting.Target(f"the view {one_line(data.name)}", data.name, listed=listed)
            return "Nothing to export there: put the sidebar's cursor on a folder or a view."
        if self.focused is self.query_one(ExplorerTree):
            return "Export from the List, or from a folder or view in the sidebar."
        reader = self.query_one(ReaderPane)
        messages = self.query_one(MessageList)
        if self.focused is not reader and messages.display and messages.selected:
            keys = tuple(sorted(messages.selected))
            label = f"the {count(len(keys), 'chosen message')}"
            return exporting.Target(label, "messages", keys=keys)
        row = reader.row if self.focused is reader else messages.current
        keys = tuple(row.keys) if row is not None else ()
        if row is None or not keys:
            return "Nothing to export: no message is chosen."
        if len(keys) == 1:
            return exporting.Target("the message", row.subject or "message", keys=keys)
        label = f"the conversation's {len(keys):,} messages"
        return exporting.Target(label, row.subject or "conversation", keys=keys)

    def _prepare_export(self, target: exporting.Target) -> None:
        """Find where an export would go, on a thread worker, then ask."""
        directory = downloads()
        self.call_from_thread(self._ask_export, target, directory)

    def _ask_export(self, target: exporting.Target, directory: Path) -> None:
        """Ask for the format and the path."""
        if any(isinstance(screen, ExportScreen) for screen in self.screen_stack):
            return
        dialog = ExportScreen(target.label, target.name, directory)
        self.push_screen(dialog, callback=partial(self._export, target))

    def _export(self, target: exporting.Target, choice: ExportChoice | None) -> None:
        """Export what the dialog was told, as a job."""
        if choice is None:
            return
        if "export" in self.jobs:
            self._tell_running("An export is running already")
            return
        body = partial(
            exporting.export,
            backends=self.backends,
            config=self.config,
            target=target,
            written_as=choice.written_as,
            destination=choice.destination,
            tz=self._tz,
        )
        self.start_job(Job("export", "Exporting"), body)

    def action_sync(self) -> None:
        """Sync every account now, as ``mail-archive sync`` does; and have each account's next
        login read its password, rather than answer from a read in the last half-minute (#152,
        #236), since a sweep that borrows a watcher's connection logs in to nothing. As the sync
        ends, what the reader couldn't open as a password couldn't be had opens again, unless
        the sync's read of that password failed (#266)."""
        if "sync" in self.jobs:
            self._tell_running("A sync is running already")
            return
        if not self.config.accounts:
            self.notify(f"No accounts yet: {self._how_to_add()}.", markup=False)
            return
        # So a password that can be read again, once a read failed, is read by the next login,
        # the reader's too, though this sync borrows the account's watcher's connection (#236).
        self.logins.refused.forget_reads()
        self.start_sync(self.config.accounts)

    def start_sync(self, accounts: Sequence[Account], *, automatic: bool = False) -> bool:
        """Sync some accounts, as a job, unless a sync is running already.

        With live updates, each sweep borrows its account's background connection. Either way,
        it logs in through :attr:`logins`, so a refused login ``ctrl+r`` tries again ends the
        reader's refusal too (#125).

        Args:
            accounts: The accounts, in the config's order.
            automatic: Whether the app starts it on its own, as live updates do: then it shows
                only what went wrong.

        Returns:
            Whether it started.
        """
        if "sync" in self.jobs or not accounts:
            return False
        lending = self.logins if self.live is None else self.live
        body = partial(
            syncing.sync,
            backends=self.backends,
            vault_root=self.config.vault,
            accounts=accounts,
            sessions=partial(lending.sessions, automatic=automatic),
            quiet=automatic,
        )
        self.start_job(Job("sync", "Syncing", automatic=automatic), body)
        return True

    def action_cancel(self) -> None:
        """Stop the jobs that are running, at their next step."""
        if not self.jobs:
            self.notify("Nothing is running.", markup=False)
            return
        for job in self.jobs.values():
            job.stop()
        self._show_jobs()

    def _tell_running(self, what: str) -> None:
        """Say that a job of a kind is running already, and how to stop it."""
        keys = self.keys.keys_for("cancel")
        stop = f"; {display(keys[0])} stops it" if keys else ""
        self.notify(f"{what}{stop}.", markup=False)

    def start_job(self, job: Job, body: Callable[[Reporter], None]) -> None:
        """Run a job on a thread worker, with its progress in the status bar.

        As its body ends, on the same thread, the job makes the renames of vault files that a
        busy vault left owed, if the vault is free then (#420): it may be the job that held it,
        as a write or an archive does. A job asked to stop leaves them to the next.

        Args:
            job: The job; none of its kind may be running.
            body: What it does, on the worker's thread, given its reporter.
        """
        self.jobs[job.kind] = job
        self._show_jobs()
        owed = partial(syncing.rename_owed, backends=self.backends, vault_root=self.config.vault)
        self.run_worker(
            partial(run_body, self, job, body, after=owed),
            thread=True,
            name=f"job:{job.kind}",
            group=f"job:{job.kind}",
            # Not the body's repr, Textual's default, which would show what it was given, such
            # as a new account's password, in the worker's description (D16).
            description=job.words,
            exit_on_error=False,
        )

    def on_job_progress(self, message: JobProgress) -> None:
        """Show a job's progress; the add-account screen's on the form too, as which service a
        look-up asks (#34, D16)."""
        message.job.progress = message.text
        if self.jobs.get(message.job.kind) is message.job:
            self._show_jobs()
        if message.job.kind == "account" and message.text is not None:
            screen = self._open_screen(AddAccountScreen)
            if screen is not None:
                screen.show_progress(message.text)

    def on_job_note(self, message: JobNote) -> None:
        """Show what a job says, as a notification; an automatic one's, only when it's news."""
        if message.job.automatic and self.live is not None and not self.live.worth_saying(message):
            return
        timeout = _TIMEOUTS.get(message.severity, 6.0)
        self.notify(message.text, severity=message.severity, markup=False, timeout=timeout)

    def on_index_failed(self, message: IndexFailed) -> None:
        """Note that the indexing failed, so that it doesn't count as run and is tried again
        (#131); and say why, unless the last try that failed said the same and none has run to
        its end since: a failure that lasts is said once."""
        self._index_failed = True
        if message.text == self._index_said:
            return
        self._index_said = message.text
        self.notify(message.text, severity="warning", markup=False, timeout=_TIMEOUTS["warning"])

    def on_job_ended(self, message: JobEnded) -> None:
        """Take a job that ended off the status bar, and read the screen's mail again, unless
        the job changes no mail: then save the look again if it changed meanwhile, or tell the
        add-account screen that its test or add has ended. After indexing, it reads again only
        if a database changed, so a start with nothing to index reads nothing twice (D15). After
        a restore or a purge, the open bin screen reads the bin again (#128). While the last
        indexing has failed, the end of any other job that wasn't stopped starts it again, but
        never its own end, so that a failure that lasts makes no loop (#131).

        A read mark that the vault's lock turned away changed nothing, so its job's end reads
        nothing again, and the list goes on showing its message read; the end of any other job
        tries a read mark that waits again, as that job may be the one that held the lock, a
        sync's step after its sweep, say (#386). A write's end makes the read mark it kept from
        starting, owed meanwhile, if it is still wanted, before those that wait (#407)."""
        job = message.job
        if self.jobs.get(job.kind) is job:
            del self.jobs[job.kind]
        marking = self._marking
        waits = marking is not None and marking.job is job and marking.waits
        if marking is not None and marking.job is job:
            self._marking = None
        if job.kind == "index":
            if job.stopping:  # Cut short, failed or not: the next search or view does the rest.
                self._indexed = self._index_failed = False
            elif not self._index_failed:  # One that failed doesn't count as run (#131).
                self._indexed = True
                self._index_said = None  # It ran to its end: a failure from now on is news.
        elif job.stopping and job.kind in ("archive", writing.KIND):
            # Its indexing may be cut short, as archive & delete's may (#15); the next search
            # does the rest.
            self._indexed = False
        self._show_jobs()
        if job.kind == "look" and self._unsaved_look:
            self._save_look()
        elif job.kind == "account":
            screen = self._open_screen(AddAccountScreen)
            if screen is not None:
                screen.job_ended()
        elif job.kind == "bin":
            bin_screen = self._open_screen(BinScreen)
            if bin_screen is not None:
                self.run_worker(
                    later(self._show_bin_again, bin_screen),
                    group="bin-read",
                    exclusive=True,
                    exit_on_error=False,
                )
        elif job.kind == "sync" and not job.automatic:  # Ctrl+r's, the only one not automatic.
            # Ctrl+r had the next login read each password (#236), and its sweep may have
            # borrowed a watcher's connection, reading none: so what a password that couldn't be
            # had kept from opening opens again, through the reader's own login, unless the
            # sweep's read of it failed (#266). Before the refresh, whose read of a conversation
            # takes this open's place before it has opened anything.
            for account in self.config.accounts:
                self._take_news(account.id, refused=False)
        if job.kind == "index":
            self.run_worker(self._refresh_if_changed, group="indexed", exit_on_error=False)
        elif job.kind not in _NOT_MAIL and not waits:
            self.refresh_mail()
        if self.live is not None:
            self.live.job_ended(job)
        if self._index_failed and job.kind != "index" and not job.stopping:
            self._start_index()
        if self._changing is not None and self._changing.job is job:
            self._changing = None
        if self._undoing is not None and self._undoing[0] is job:
            self._undoing = None
        self._start_taking_back()  # U's, first: it was pressed before any owed now (#407).
        self._make_owed_mark()  # Once no write runs: its job takes the write slot (#407).
        if not waits:
            self._try_read_mark()

    def on_live_changed(self, message: LiveChanged) -> None:
        """Take in what an account's watcher reports (#13), or what a login changed (#112),
        which is said with live updates or without (#125); and once a login of an account has
        worked, as it ends a refusal (#155), or as its own news says (#266), open again what the
        reader shows as kept from opening for it. Live updates take no notice of a login's own
        news."""
        event = message.event
        if isinstance(event, LoginWorked):
            self._take_news(event.account)
            return
        if isinstance(event, Refusal):
            self.logins.changed(event)
            if event.reason is None:
                self._take_news(event.account)
        if self.live is not None:
            self.live.changed(event)

    def _take_news(self, account: str, *, refused: bool = True) -> None:
        """Take in news that may end what the reader shows as kept from opening for an account:
        that a login of it worked (#155, #266); or that ``ctrl+r``'s sync has ended, whose sweep
        may have borrowed a watcher's connection and read no password, so that the reader's own
        login is the next to read it (#266). Then what the reader shows so opens again. The
        news is counted, for an open on its way meanwhile, which :meth:`_open_again_if_over`
        looks at again once the reader is given it.

        Args:
            account: The account id.
            refused: Whether the news may end a refusal, as a login that worked does; not the
                end of ``ctrl+r``'s sync, whose own login said how its try of a refusal went.
        """
        self._news[account] = self._news.get(account, 0) + 1
        self._open_again(account, refused=refused)

    def _open_again(self, account: str, *, refused: bool = True) -> None:
        """Open again what the reader shows as kept from opening for an account: what its
        refusal kept, once a login has ended the refusal (#155), unless ``refused`` is False;
        and what its password kept, as it couldn't be had, unless the last read of the password
        failed, as :meth:`~mail_archive.core.logins.RefusedLogins.last_read_failed` says, reading
        nothing, so that nothing reads it more often than before while it can't be had (#266).
        The message the reader shows, or the conversation's messages so kept, from the row it
        has, through the same open as a row the list announces, on the data thread and thread
        workers (D6). The list isn't read again, and nothing else opens again: not what opened,
        nor another account's mail; and nothing opens for a row the reader has left, or once
        the run is ending (#179).

        Args:
            account: The account id.
            refused: Whether what a refusal kept may open again, once the refusal is over.
        """
        if not self._panes_mounted:
            return
        reader = self.query_one(ReaderPane)
        row = reader.row
        if row is None:
            return
        logins = self.logins.refused
        over = refused and account not in logins  # A login has ended the refusal (#155).
        had = not logins.last_read_failed(account)  # As far as the last read says (#266).
        if not reader.forget_problems(account, refused=over, no_password=had):
            return
        opening = self._open_conversation if reader.in_conversation else self._open_message
        self.run_worker(later(opening, row), group="opening", exclusive=True, exit_on_error=False)

    def _open_again_if_over(self, result: Loaded | Problem | None, news: int) -> None:
        """Open again what the reader was just given, if what kept it from opening has ended
        since its open began, whose news came first and found nothing to open again: a refusal
        of its account's login that a login has ended (#155); or its account's password, which
        couldn't be had, once news of the account has come, unless the last read of the
        password failed (#266). One that no such news met on its way isn't opened again, though
        its read may no longer stand.

        Args:
            result: What opening a message gave.
            news: How many times news had come for its account as its open began.
        """
        if not isinstance(result, Problem):
            return
        if result.refused is not None and result.refused not in self.logins.refused:
            self._open_again(result.refused)
        elif result.no_password is not None and self._news.get(result.no_password, 0) != news:
            self._open_again(result.no_password, refused=False)

    def _open_screen[S: Screen[Any]](self, kind: type[S]) -> S | None:
        """The screen of a kind on the stack, the topmost, if one is open."""
        return next((s for s in reversed(self.screen_stack) if isinstance(s, kind)), None)

    def on_login_tested(self, message: LoginTested) -> None:
        """Show what a connection test found on the add-account screen that started it, or, if
        that has closed, in a notification: never on another one, opened since."""
        screen = self._open_screen(AddAccountScreen)
        if screen is not None and screen.sent is message.account:
            screen.show_login(message)
        elif message.problem is not None:
            self.notify(f"Can't log in: {message.problem}", severity="error", markup=False)

    def on_servers_found(self, message: ServersFound) -> None:
        """Hand what a look-up found to the add-account screen that asked (#34); once that has
        closed, it is no one's."""
        screen = self._open_screen(AddAccountScreen)
        if screen is not None and screen.asked == message.email:
            screen.show_found(message)

    def on_account_added(self, message: AccountAdded) -> None:
        """Take an account that was added: list it in the sidebar, watch it for new mail (#13),
        say so, and close the add-account screen; or show why it wasn't added."""
        account = message.account
        if message.config is not None:
            self.config = dataclasses.replace(self.config, accounts=message.config.accounts)
            # The config, read from its file again, can change where a password comes from, as
            # adding an account again with its id does: so each refused account's next login
            # reads its password, rather than wait for its last read's half-minute (#152).
            self.logins.refused.forget_reads()
            self.refresh_mail()
            if self.live is not None:
                self.live.watch(account)
            self.notify(self._added(message), markup=False, timeout=10)
        screen = self._open_screen(AddAccountScreen)
        if screen is not None:
            screen.added(message)
        elif message.problem is not None:
            why = f"Didn't add account {account.id!r}: {message.problem}"
            self.notify(why, severity="error", markup=False, timeout=15)

    def _added(self, message: AccountAdded) -> str:
        """Say that an account was added, where its password is, and how to sync it."""
        account = message.account
        said = f"Added account {account.id!r} ({one_line(account.email)})."
        if account.password_cmd is None:
            said += f" Its password is in {self.backends.passwords.where}."
        else:
            said += " Its password comes from its password_cmd."
        if message.resumed:
            said += " Its id was retired; it carries on with its mail in the vault."
        keys = self.keys.keys_for("sync")
        if keys:
            said += f" Press {display(keys[0])} to sync it."
        return said

    # --- The look: the theme and the glyph set --------------------------------------------

    def set_look(self, *, theme: str | None = None, glyphs: str | None = None) -> None:
        """Change the theme or the glyph set at once, and save it in the config file.

        Args:
            theme: The theme's name, one of :data:`~mail_archive.tui.theme.THEMES`; None to
                keep it.
            glyphs: The glyph set's name, one of :data:`~mail_archive.tui.theme.GLYPH_SETS`;
                None to keep it.
        """
        changed: dict[str, str] = {}
        if theme is not None and theme != self.config.theme:
            self.theme = THEMES[theme].name
            changed["theme"] = theme
        if glyphs is not None and glyphs != self.config.glyphs:
            self.glyphs = GLYPH_SETS[glyphs]
            for widget in (ListHeader, MessageList, ReaderPane, StatusBar):
                self.query_one(widget).glyphs = self.glyphs
            changed["glyphs"] = glyphs
        if not changed:
            return
        self.config = dataclasses.replace(self.config, **changed)
        if "theme" not in changed:  # Else once Textual has set its colors: see on_mount.
            self._redraw_look()
        self._unsaved_look.update(changed)
        if "look" not in self.jobs:  # Else it is saved once that save has ended.
            self._save_look()

    def _redraw_look(self) -> None:
        """Draw again what was drawn with the old look's colors or glyphs."""
        for widget in (ListHeader, MessageList, StatusBar):
            self.query_one(widget).refresh()
        self.query_one(ReaderPane).redraw()
        self._show_jobs()

    def _save_look(self) -> None:
        """Save the look's changes not saved yet, in a job: one at a time, the last one last."""
        settings, self._unsaved_look = self._unsaved_look, {}
        body = partial(configuring.save, backends=self.backends, settings=settings)
        self.start_job(Job("look", "Saving the settings"), body)

    def _show_jobs(self) -> None:
        """Show the jobs that are running in the status bar, with the key that stops them."""
        try:
            status = self.query_one(StatusBar)
        except NoMatches:  # The app is closing, and its screen is gone: a job's news came late.
            return
        if not self.jobs:
            status.set_progress(None)
            return
        text = Text()
        for job in self.jobs.values():
            if text:
                text.append("  ")
            text.append(f"{self.glyphs.working} ", style=color(self, "accent"))
            text.append(job.progress or f"{job.words}…")
            if job.stopping:
                text.append(" · stopping", style="italic")
        keys = self.keys.keys_for("cancel")
        if keys and not all(job.stopping for job in self.jobs.values()):
            text.append(f"  {display(keys[0])}", style="bold")
            text.append(" cancel")
        status.set_progress(text)

    # --- Search ---------------------------------------------------------------------------

    def action_search(self) -> None:
        """Open the search box, with the search shown, if any, to change; above the list, which
        comes back when narrow. In Explorer it searches the group under the cursor, or the
        group whose messages show (#11), of a folder, All Inboxes or a view (#163); else all
        the mail."""
        search = self._search
        if self._exploring():
            self._search_in = self._explored_group() or self._whole_folder()
            self._search_back = self._view_shown()
        elif search is not None:  # The search shown, to change.
            self._search_in, self._search_back = search.inside, search.back
        else:
            self._search_in, self._search_back = None, None
        self._open_search_box()

    def action_search_folder(self) -> None:
        """Open the search box to search the whole folder shown, All Inboxes or the view shown
        (#163), in the List or Explorer."""
        inside = self._whole_folder()
        if inside is None:
            self.notify("Open a folder to search it.", markup=False)
            return
        self._search_in = inside
        self._search_back = self._searched_view()
        self._open_search_box()

    def _open_search_box(self) -> None:
        """Show the search box, and give it the focus."""
        if self.narrow and self.reading:
            self.reading = False
            self._lay_out()
        box = self.query_one(SearchBox)
        box.display = True
        box.focus()

    @_needs_panes
    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Run the search typed, and show what it finds in the list."""
        if event.input is not self.query_one(SearchBox):
            return
        event.stop()
        text = event.value.strip()
        if not text:
            self.close_search()
            return
        try:
            query = parse_query(text)
        except QueryError as error:
            why = f"Can't read the query: {one_line(str(error))}"
            self.notify(why, severity="error", markup=False)
            return
        messages = self.query_one(MessageList)
        cursor = self._search.cursor if self._search is not None else messages.cursor
        inside, back = self._search_in, self._search_back
        self._search = search = _Search(text, query, cursor, inside=inside, back=back)
        self._arrange_list()  # The list shows what it finds, in Explorer's place too.
        messages.show_rows([], note="Searching…")
        self._show_search(search)
        messages.focus()
        self._run_search(search, keep=False)
        self._start_index()

    def _start_index(self) -> None:
        """Index the vault files not indexed yet, as a job, unless indexing runs already or has
        run to its end since the start: at the start (#94), and at a search or a view (#12)
        after none had, or once ``ctrl+x`` stopped an archive's or the start's; and once one
        has failed, at the end of another job too (#131)."""
        if self._indexed or "index" in self.jobs:
            return
        self._index_failed = False  # Until this try fails too.
        body = partial(
            archiving.index,
            backends=self.backends,
            vault_root=self.config.vault,
            retired=self._retired(),
        )
        self.start_job(Job("index", "Indexing for search"), body)

    def open_view(self, view: View, *, keep: bool = True) -> bool:
        """Show what a saved view finds (#12), as a search shows what it finds, until ``Esc``
        gives back the folder; it runs again as the mail changes, after a sync too. A view left
        in Explorer shows there, as a folder does (#163), its tree read again as the mail
        changes.

        Args:
            view: The view.
            keep: Keep it as where the app is left, by its id, for the next launch (#132),
                with All Inboxes when it opens over them (#225); not when the app opens it on
                its own.

        Returns:
            Whether it shows: not when its query can't be read, which is said.
        """
        try:
            query = parse_query(view.query)
        except QueryError as error:  # As a later release may have saved it.
            why = f"Can't read the view {one_line(view.name)}: {one_line(str(error))}"
            self.notify(why, severity="error", markup=False)
            return False
        messages = self.query_one(MessageList)
        cursor = self._search.cursor if self._search is not None else messages.cursor
        self._end_search()
        self._search = search = _Search(view.query, query, cursor, view=view)
        self.query_one(Sidebar).show_view(view)
        if keep:
            over = isinstance(self.folder, AllInboxes)
            self._keep_left((view.id, ui_state.ALL_INBOXES) if over else view.id)
        self._start_index()
        if self._explore():  # Its tree, as it was left (#163): its search isn't run.
            return True
        self._arrange_list()  # The list shows what it finds, in Explorer's place too.
        messages.show_rows([], note="Searching…")
        self._show_search(search)
        self._run_search(search, keep=False)
        return True

    def _run_search(self, search: _Search, *, keep: bool) -> None:
        """Run a search on the data thread."""
        self.run_worker(
            later(self._read_search, search, keep),
            group="search",
            exclusive=True,
            exit_on_error=False,
        )

    async def _read_search(self, search: _Search, keep: bool) -> None:
        """Read what a search finds, gathered into conversations (#289), and show it in the
        list; run again, with the conversation whose messages the list shows, if it shows
        one's.

        Run again, it keeps listed what the cursor's row stands for, as it was, though the
        search no longer finds it, as once the read mark has made the message the reader shows
        read: so the reader keeps its message, and no other hit slides under the cursor, for
        the reader to come to and mark read, and so on down the list (#404). A message alone on
        the cursor's row stays alone, though a reply that came in would gather it into its
        conversation's row; and the cursor finds a conversation's row by its thread, which a
        reply may have made another hit's and moved, the thread view keeping its message. A
        message that has left, as after a delete, isn't kept, and the row that takes its place
        is come to. Should the cursor move while the search runs, it runs again, for the row it
        is on then."""
        messages = self.query_one(MessageList)
        me, now = self._me(), self._now()
        inside = search.inside[0] if search.inside is not None else None
        shown = messages.opened if keep else None
        opened = shown.thread if shown is not None else None
        kept = messages.held() if keep else ()
        alone = messages.alone() if keep else None
        try:
            found, members = await self.data.call(
                _found,
                search.query,
                self._tz,
                me,
                now,
                self._retired(),
                inside,
                opened,
                kept,
                alone,
            )
        except Exception as error:  # Shown in the list and a notification, never a traceback.
            if self._search is search:
                why = one_line(f"Can't search: {error}")
                messages.show_rows([], note=why)
                self.notify(why, severity="error", markup=False)
            return
        if self._search is not search:
            return
        if keep and messages.held() != kept:  # The cursor moved meanwhile: keep its row now.
            self._run_search(search, keep=True)
            return
        search.found = found
        messages.show_rows(found.rows, note="No messages match.", keep=keep, opened=members)
        self._show_search(search)

    def _show_search(self, search: _Search) -> None:
        """Say in the list's header what a search or a view is and found: how many messages,
        and how many conversations hold them (#289); and how to get back."""
        note = Text(no_wrap=True, overflow="ellipsis")
        view = search.view
        if view is not None:
            note.append(one_line(view.name), style="bold")
            note.append(f"  {one_line(search.text)}", style="dim")
        else:
            note.append("Search ", style="bold")
            note.append(one_line(search.text))
            if search.inside is not None:
                note.append(f"  in {search.inside[1]}", style="dim")
        note.append("\n")
        found = search.found
        if found is None:
            note.append("Searching…", style="italic")
        elif not found.matches:
            note.append("0 messages found", style="dim")
        else:  # Each hit, gathered or on its own, is in a conversation (#289).
            held = count(found.conversations, "conversation")
            if found.more:
                matched = f"The newest {found.matches:,} of more that match, in {held}"
                note.append(f"{matched}: narrow the search", style="dim")
            else:
                note.append(f"{count(found.matches, 'message')} found in {held}", style="dim")
        keys = self.keys.keys_for("clear")
        inside = self._view_back(search)  # What Esc gives back, as close_search() does.
        back = one_line(inside.name) if inside is not None else self._folder_label()
        if keys and back is not None:
            note.append(f"\n{display(keys[0])} back to {back}", style="dim")
        title = one_line(view.name) if view is not None else "Search"
        self.query_one("#list-pane").border_title = Text(title)
        self.query_one(ListHeader).show_note(note)

    def close_search(self) -> None:
        """Close the search box, or the view, and bring back the folder the search was made
        from, or All Inboxes, which is then where the app is left (#132). With neither under
        it, the first folder opens if a sync has listed one since, as after the first sync;
        else the list shows as the start shows it with no folder (#225). A search typed inside
        a view gives the view back, as it was left (#163), which is still where the app is
        left."""
        search = self._search
        self._end_search()
        messages = self.query_one(MessageList)
        view = self._view_back(search) if search is not None else None
        if view is not None and self.open_view(view, keep=False):
            tree = self.query_one(ExplorerTree)
            (tree if self._tree_shown() else messages).focus()
            return
        if search is not None:
            under = self.folder if self.folder is not None else self._first_folder()
            if under is not None:
                self.open_folder(under, cursor=search.cursor, keep=False)
            else:
                self._show_no_folder()
        self._keep_left(ui_state.ALL_INBOXES if isinstance(self.folder, AllInboxes) else None)
        messages.focus()

    def _view_back(self, search: _Search) -> View | None:
        """The view ``Esc`` gives back from a search typed inside it (#163), as it is now, which
        the header's hint names too; None for any other search, or when the view has gone
        since, as the folder under it is given back then."""
        back = search.back
        if back is None:
            return None
        return next((each for each in self._views if each.id == back.id), None)

    def _end_search(self) -> None:
        """Forget the search, and hide its box."""
        box = self.query_one(SearchBox)
        box.display = False
        self._search = None
        self._search_in = None
        self._search_back = None
        self.workers.cancel_group(self, "search")

    # --- Saved views (#12) ----------------------------------------------------------------

    def action_new_view(self) -> None:
        """Save a new view: the search shown, to name, or a query to type."""
        search = self._search
        query = search.text if search is not None and search.view is None else ""
        screen = ViewScreen(
            vault_root=self.config.vault, check_mounts=self.backends.check_mounts, query=query
        )
        self.push_screen(screen, self._view_saved)

    def action_edit_view(self) -> None:
        """Edit or delete a view: the one under the sidebar's cursor, else the one shown."""
        sidebar = self.query_one(Sidebar)
        view = sidebar.view if self.focused is sidebar else None
        view = view if view is not None else self._view_shown()
        if view is None:
            self.notify("Open a view, or put the sidebar's cursor on one, to edit it.")
            return
        screen = ViewScreen(
            vault_root=self.config.vault, check_mounts=self.backends.check_mounts, view=view
        )
        self.push_screen(screen, self._view_saved)

    def _view_saved(self, result: ViewSaved | None) -> None:
        """List a view saved, changed or deleted in the sidebar at once, and say so: one saved
        opens; one deleted closes, if it was shown. The next poll reads them all again."""
        if result is None:
            return
        view = result.view
        name = one_line(view.name)
        if result.deleted:
            self._views = [each for each in self._views if each.id != view.id]
            self.notify(f"Deleted the view {name}; the mail it found is as it was.", markup=False)
        else:
            known = any(each.id == view.id for each in self._views)
            self._views = [view if each.id == view.id else each for each in self._views]
            if not known:
                self._views.append(view)
            self.notify(f"Saved the view {name}.", markup=False)
        self.query_one(Sidebar).update(self._accounts, self._views)
        shown = self._view_shown()
        if result.deleted:
            if shown is not None and shown.id == view.id:
                self.close_search()
        else:
            self.open_view(view)

    # --- Explorer (#11) -----------------------------------------------------------------------

    def _position_of(self, place: Folder | AllInboxes | View | None) -> Position:
        """Where Explorer was left in a folder, in All Inboxes or in a view (#163): the List's,
        for anything else."""
        if isinstance(place, Folder):
            return self._positions.get((place.account, place.name), Position())
        if isinstance(place, AllInboxes):
            return self._place_positions.get(ui_state.ALL_INBOXES, Position())
        if isinstance(place, View):
            return self._place_positions.get(place.id, Position())
        return Position()

    def _keep_position(self, place: Folder | AllInboxes | View, position: Position) -> None:
        """Keep where Explorer is in a folder, All Inboxes or a view (#163), here at once and in
        ``ui_state`` on the data thread (D6, D19), unless it moves again first. Losing it is
        harmless, so a failure is logged, never said."""
        write: Callable[..., None]
        if isinstance(place, Folder):
            key = (place.account, place.name)
            self._positions[key] = position
            write, args = ui_state.keep_explorer, (place.account, place.name, position)

            def current() -> bool:
                return self._positions.get(key) == position

        else:
            kept: ui_state.ExplorerPlace = (
                place.id if isinstance(place, View) else ui_state.ALL_INBOXES
            )
            self._place_positions[kept] = position
            write, args = ui_state.keep_explorer_in, (kept, position)

            def current() -> bool:
                return self._place_positions.get(kept) == position

        async def keep() -> None:
            try:
                await self.data.call(write, *args, wanted=current)
            except Exception as error:
                logger.warning("Explorer's place couldn't be kept: %s", type(error).__name__)

        # The function, not a coroutine of it: one the app ends before starting isn't left.
        self.run_worker(keep, group="ui-state", exit_on_error=False)

    def _shown_place(self) -> Folder | AllInboxes | View | None:
        """What the list's pane shows, which Explorer can browse (#163): the view shown, else
        the folder or All Inboxes; None while a search typed shows, or nothing."""
        if self._search is not None:
            return self._search.view
        return self.folder

    def _explored(self, place: Folder | AllInboxes | View) -> Listed | None:
        """What Explorer reads for a folder, All Inboxes or a view (#163): the folder's rows,
        the INBOXes', or the view's mail as of now, as its search would find it; None for a
        folder with no mail, or a view whose query this release can't read."""
        if not isinstance(place, View):
            return place.source
        try:
            query = parse_query(place.query)
        except QueryError:  # Its search says so, as it opens.
            return None
        return Matching(
            query,
            retired=tuple(sorted(self._retired())),
            me=tuple(sorted(self._me())),
            now=self._now(),
            tz=self._tz,
        )

    def _exploring(self) -> bool:
        """Whether the list's pane shows Explorer: the open folder's, All Inboxes' or the view's
        shown (#163), while no search typed shows."""
        place = self._shown_place()
        if place is None or (isinstance(place, Folder) and place.source is None):
            return False
        return self._position_of(place).shown

    def _tree_shown(self) -> bool:
        """Whether Explorer's tree shows, in the list's place, rather than a group's messages."""
        return self._exploring() and self._group is None

    def _arrange_list(self) -> None:
        """Show in the list's pane what it shows now: Explorer's bar, with its tree or a group's
        messages; else the list's header and rows. While the tree shows, the reader hides, and
        the focus moves to whichever of the tree and the list shows."""
        exploring = self._exploring()
        tree = self.query_one(ExplorerTree)
        messages = self.query_one(MessageList)
        before = self.focused
        self.query_one(ExplorerBar).display = exploring
        self.query_one(ListHeader).display = not exploring
        tree.display = exploring and self._group is None
        messages.display = not tree.display
        self.query_one("#panes").set_class(tree.display, "-tree")
        status = self.query_one(StatusBar)
        if tree.display:
            status.set_selected(len(tree.selected), groups=True)
            if before is messages:
                tree.focus()
        else:
            status.set_selected(len(messages.selected))
            if before is tree:
                messages.focus()
        self._lay_out()

    def _explore(self) -> bool:
        """Show what the list's pane shows in Explorer, where it was left, if it was left in
        Explorer: a folder, All Inboxes or a view (#163); its tree, read down to the group the
        cursor was on, and that group's messages if they showed.

        Returns:
            Whether it shows in Explorer.
        """
        place = self._shown_place()
        if place is None or not self._exploring():
            return False
        source = self._explored(place)
        if source is None:
            return False
        position = self._position_of(place)
        self._group = None
        self._title(place)
        self._arrange_list()
        tree = self.query_one(ExplorerTree)
        tree.accounts = self._account_marks()
        tree.show(
            source,
            self.scope,
            position.mode,
            position.days,
            position.path,
            open_rows=position.rows,
        )
        self._show_bar()
        return True

    def _account_marks(self) -> dict[str, tuple[str, str | None]]:
        """Each sidebar account's name, safe to draw, and color, by its id, for the lines of
        conversations in what spans accounts (#163): a retired one's color is None, as the List
        marks its rows muted."""
        colors = self._colors()
        return {entry.id: (entry.name, colors.get(entry.id)) for entry in self._accounts}

    def _crumbs(self, place: Folder | AllInboxes | View) -> list[str]:
        """The breadcrumbs' first: the account and the folder; All Inboxes; or the view's name
        (#163); safe to draw."""
        if isinstance(place, View):
            return [one_line(place.name)]
        if isinstance(place, AllInboxes):
            return [ALL_INBOXES]
        account = self._account(place.account)
        owner = self._account_name(account) if account is not None else one_line(place.account)
        return [owner, one_line(place.path[-1] if place.path else place.name)]

    def _show_bar(self) -> None:
        """Show in Explorer's bar how what it browses is grouped, and where the cursor is: on a
        group, or in a group's messages."""
        place = self._shown_place()
        if place is None:
            return
        position = self._position_of(place)
        tree = self.query_one(ExplorerTree)
        group = self._group if self._group is not None else tree.current
        if group is not None:
            group = tree.group_at(group.path) or group  # As last counted.
        crumbs = self._crumbs(place) + (tree.crumbs(group.path) if group is not None else [])
        whole = "view" if isinstance(place, View) else "folder"
        if isinstance(place, AllInboxes):
            whole = "inboxes"
        self.query_one(ExplorerBar).show(
            position.mode,
            position.days,
            crumbs,
            group,
            rows=self._group is not None,
            whole=whole,
        )

    def _explored_group(self) -> tuple[Listed, str] | None:
        """The group ``/`` searches in Explorer: the one whose messages show, else the one under
        the tree's cursor; of a folder, All Inboxes or a view (#163); with what to call it, safe
        to draw."""
        place = self._shown_place()
        source = self._explored(place) if place is not None else None
        if place is None or source is None:
            return None
        tree = self.query_one(ExplorerTree)
        group = self._group if self._group is not None else tree.current
        if group is None:
            return None
        mode = self._position_of(place).mode
        within = explorer.within(mode, group.path, tz=self._tz)
        named = " › ".join(self._crumbs(place) + tree.crumbs(group.path))
        return listing.kept_to(source, within), named

    def _searched_view(self) -> View | None:
        """The view a search typed now would be inside: the view shown, or the one a search
        shown was typed inside (#163)."""
        search = self._search
        if search is None:
            return None
        return search.view if search.view is not None else search.back

    def _whole_folder(self) -> tuple[Listed, str] | None:
        """What ``S`` searches: the folder shown, All Inboxes, or the view shown or searched
        inside (#163), with what to call it, safe to draw."""
        view = self._searched_view()
        place = view if view is not None else self.folder
        source = self._explored(place) if place is not None else None
        if place is None or source is None:
            return None
        return source, " › ".join(self._crumbs(place))

    def action_explorer(self) -> None:
        """Show what the list shows in Explorer, where it was left, or back in the List: the
        open folder, All Inboxes, or the view shown (#163), which stays shown, Explorer's
        place kept as a folder's is; from a search typed, what it gives back, in Explorer: the
        folder, All Inboxes, or the view it was typed inside."""
        search = self._search
        view = self._searched_view()
        if view is not None:
            view = next((each for each in self._views if each.id == view.id), view)
            position = self._position_of(view)
            shown = True if search is not None and search.view is None else not position.shown
            self._keep_position(view, dataclasses.replace(position, shown=shown))
            self.open_view(view, keep=False)
            return
        folder = self.folder
        if folder is None or folder.source is None:
            self.notify("Open a folder, All Inboxes or a view to see it in Explorer.", markup=False)
            return
        position = self._position_of(folder)
        shown = True if search is not None else not position.shown
        self._keep_position(folder, dataclasses.replace(position, shown=shown))
        self.open_folder(folder, keep=False)
        # From a search, what it gives back is where the app is left (#132).
        self._keep_left(ui_state.ALL_INBOXES if isinstance(folder, AllInboxes) else None)

    def action_explorer_up(self) -> None:
        """Go up a level in Explorer: from a group's messages back to the tree, else to the
        cursor's group's parent."""
        place = self._shown_place()
        tree = self.query_one(ExplorerTree)
        if not self._exploring() or place is None:
            self.bell()
            return
        group = self._group
        if group is None:
            if not tree.up():
                self.bell()
            return
        self._group = None
        position = self._position_of(place)
        self._keep_position(place, dataclasses.replace(position, path=group.path, rows=False))
        self._title(place)
        self._arrange_list()
        tree.go_to(group.path)
        tree.focus()
        self._show_bar()

    def action_browse_by(self) -> None:
        """Browse by the next mode: Date, Sender, Conversation, then Date again, from the top."""
        place = self._shown_place()
        if not self._exploring() or place is None:
            self.bell()
            return
        position = self._position_of(place)
        modes = list(Mode)
        mode = modes[(modes.index(position.mode) + 1) % len(modes)]
        self._keep_position(place, dataclasses.replace(position, mode=mode, path=(), rows=False))
        self._explore()

    def action_date_detail(self) -> None:
        """Take date groups down to days, or back to months, keeping the cursor's place."""
        place = self._shown_place()
        if not self._exploring() or place is None:
            self.bell()
            return
        position = self._position_of(place)
        if position.mode is not Mode.DATE:
            keys = self.keys.keys_for("browse_by")
            how = f": press {display(keys[0])} to browse by date" if keys else ""
            self.notify(f"Only date groups have days{how}.", markup=False)
            return
        days = not position.days
        path = position.path[: explorer.depth(Mode.DATE, days=days)]
        rows = position.rows and explorer.is_leaf(Mode.DATE, path, days=days)
        self._keep_position(place, dataclasses.replace(position, days=days, path=path, rows=rows))
        self._explore()

    @_needs_panes
    def on_explorer_tree_moved(self, event: ExplorerTree.Moved) -> None:
        """Keep the group the tree's cursor is on as Explorer's place, and show it in the bar."""
        place = self._shown_place()
        if not self._exploring() or place is None:
            return
        if self._group is None:
            position = self._position_of(place)
            path = event.group.path if event.group is not None else ()
            if position.path != path or position.rows:
                kept = dataclasses.replace(position, path=path, rows=False)
                self._keep_position(place, kept)
        self._show_bar()

    @_needs_panes
    def on_explorer_tree_opened(self, event: ExplorerTree.Opened) -> None:
        """List a group's messages, in the tree's place: the List's rows, kept to the group; of
        a folder, All Inboxes or a view (#163)."""
        place = self._shown_place()
        source = self._explored(place) if place is not None else None
        if not self._exploring() or place is None or source is None:
            return
        group = event.group
        position = self._position_of(place)
        within = explorer.within(position.mode, group.path, tz=self._tz)
        if within is None:
            return
        self._group = group
        self._keep_position(place, dataclasses.replace(position, path=group.path, rows=True))
        self._arrange_list()
        messages = self.query_one(MessageList)
        messages.show(listing.kept_to(source, within), self.scope)
        if self.focused is not self.query_one(Sidebar):
            messages.focus()
        self._show_bar()

    @_needs_panes
    def on_explorer_tree_selection_changed(self, event: ExplorerTree.SelectionChanged) -> None:
        """Show how many groups are selected."""
        if self._tree_shown():
            self.query_one(StatusBar).set_selected(event.count, groups=True)

    def _archive_groups(self) -> None:
        """Archive what ``e`` takes in Explorer's tree: the selected groups, else the cursor's;
        each the server rows the List lists in it, read on the data thread, through the same
        archive as the List's selection (#29), one request for each account whose mail it
        holds, as in All Inboxes or a view (#163). Nothing on the server or in the vault
        moves."""
        tree = self.query_one(ExplorerTree)
        place = self._shown_place()
        source = self._explored(place) if place is not None else None
        chosen = tree.chosen or ([tree.current] if tree.current is not None else [])
        if place is None or source is None or not chosen:
            self.notify("Nothing to archive: no group is chosen.", markup=False)
            return
        named = " › ".join(self._crumbs(place))
        if isinstance(place, Folder):
            if isinstance(source, Source) and source.retired:
                self.notify(
                    f"Nothing to archive from {named}: its account is retired.", markup=False
                )
                return
            if self._account(place.account) is None:
                self.notify(
                    f"Nothing to archive from {named}: its account isn't in the config file.",
                    markup=False,
                )
                return
        if self._archiving_groups:
            self._tell_running("An archive is starting already")
            return
        mode = self._position_of(place).mode
        withins = [explorer.within(mode, group.path, tz=self._tz) for group in chosen]
        names = (
            " › ".join(tree.crumbs(chosen[0].path))
            if len(chosen) == 1
            else count(len(chosen), "group")
        )
        where = one_line(place.name) if isinstance(place, Folder | View) else ALL_INBOXES
        self._archiving_groups = True
        chosen_withins = [each for each in withins if each is not None]
        self.run_worker(
            partial(self._archive_chosen, source, chosen_withins, names, where),
            group="archive-groups",
            exit_on_error=False,
        )

    async def _archive_chosen(
        self, source: Listed, withins: list[listing.Within], names: str, where: str
    ) -> None:
        """Read the chosen groups' server rows on the data thread, by account, then archive
        them as a job: each account's that the config file lists, as a retired one's server
        is never read (D7)."""
        try:
            found = await self.data.call(explorer.server_rows, source, self.scope, withins)
        except Exception as error:  # Shown as a notification, never as a traceback.
            self.notify(one_line(f"Can't archive: {error}"), severity="error", markup=False)
            return
        finally:
            self._archiving_groups = False
        requests = []
        for account_id, ids in found.items():
            account = self._account(account_id)
            if account is not None and ids:
                label = f"{names} · {where} · {self._account_name(account)}"
                requests.append(ArchiveRequest(account, label, names, ids=tuple(ids)))
        if not requests:
            self.notify("Nothing to archive: your vault holds it already.", markup=False)
            return
        if "archive" in self.jobs:
            self._tell_running("An archive is running already")
            return
        body = partial(
            archiving.archive,
            backends=self.backends,
            config=self.config,
            requests=requests,
            logins=self.logins,  # So a refused login is no login at all (#151).
            batch_size=self.archive_batch_size,
        )
        self.start_job(Job("archive", "Archiving"), body)
        self.query_one(ExplorerTree).deselect_all()

    # --- Refreshing what the screen shows -----------------------------------------------------

    def _poll(self) -> None:
        """Look for writes by other connections, unless a look is under way."""
        if not self._polling:
            self._polling = True
            self.run_worker(self._look, group="poll", exit_on_error=False)

    async def _look(self) -> None:
        """Ask the data thread whether either database changed, and read again if so."""
        try:
            changed = await self.data.call(self.data.changed)
        except Exception as error:  # Said once, never as a traceback.
            why = one_line(f"Can't look for new mail: {error}")
            if why != self._poll_error:
                self._poll_error = why
                self.notify(why, severity="warning", markup=False)
            return
        finally:
            self._polling = False
        self._poll_error = None
        if changed:
            self.refresh_mail()

    async def _refresh_if_changed(self) -> None:
        """Read again what the screen shows if another connection has written since the last
        look, as a poll does, but at once and whether or not a poll is under way."""
        try:
            changed = await self.data.call(self.data.changed)
        except Exception:  # The next poll says why.
            return
        if changed:
            self.refresh_mail()

    def refresh_mail(self) -> None:
        """Read again what the screen shows: the sidebar's folders and counts, the folder's
        header and the rows in view, or the search, keeping the cursor on its message; and the
        conversation the reader shows, whose messages the rows in view don't say."""
        self.run_worker(self._refresh, group="refresh", exclusive=True, exit_on_error=False)

    def _reread_conversation(self) -> None:
        """Read the conversation the reader shows again, if it shows one.

        The list shows a conversation at its newest message, so that row says nothing about the
        others: a write that leaves the newest alone leaves the row equal, the list says nothing
        changed, and the thread view would keep the states it had (#165). Reading the
        conversation again is :meth:`_open_conversation`, which the list's own read supersedes
        when it does find the row changed, as both run in the ``opening`` group: it reads the
        messages' rows once more, leaves the bodies it has opened alone, and takes what the read
        of the message in hand gives, rather than read it again (#270).
        """
        row = self.query_one(ReaderPane).row
        if row is not None and row.messages > 1:
            self.run_worker(
                later(self._open_conversation, row),
                group="opening",
                exclusive=True,
                exit_on_error=False,
            )

    async def _refresh(self) -> None:
        """Do what :meth:`refresh_mail` says."""
        self._reread_conversation()  # Before the rows, so that their own read supersedes it.
        try:
            # First, as a poll would: a vault a job made is attached, and what is read now
            # isn't read again on the next poll.
            await self.data.call(self.data.changed)
            entries = await self._read_accounts()
            found_views = await self.data.call(views.views)
        except Exception as error:  # Shown as a notification, never as a traceback.
            self.notify(one_line(f"Can't read the mail: {error}"), severity="error", markup=False)
            return
        self._accounts, self._views = entries, found_views
        self.query_one(MessageList).account_colors = self._colors()
        sidebar = self.query_one(Sidebar)
        sidebar.update(entries, found_views)
        shown = self._view_shown()
        if shown is not None:  # Changed or deleted elsewhere, as by another window.
            fresh_view = next((view for view in found_views if view.id == shown.id), None)
            if fresh_view is None:
                self.close_search()
                return
            if fresh_view != shown:
                self.open_view(fresh_view, keep=False)
                return
            sidebar.show_view(shown)
        if isinstance(self.folder, AllInboxes):
            self.folder = all_inboxes(entries) or self.folder
            if shown is None:
                sidebar.show_inboxes()
        elif self.folder is not None:
            key = (self.folder.account, self.folder.name)
            fresh = next(
                (f for e in entries for f in e.folders if (f.account, f.name) == key), None
            )
            if fresh is not None:
                self.folder = fresh
                if shown is None and not sidebar.on_account(fresh.account):
                    sidebar.show_folder(fresh)
        place = self._shown_place()
        explored = self._explored(place) if place is not None and self._exploring() else None
        if place is not None and explored is not None:  # A folder's, All Inboxes' or a view's.
            self.query_one(ExplorerTree).reload(explored)
            group = self._group
            if group is not None:
                mode = self._position_of(place).mode
                within = explorer.within(mode, group.path, tz=self._tz)
                self.query_one(MessageList).reload(listing.kept_to(explored, within))
        elif self._search is not None:
            self._run_search(self._search, keep=True)
        elif self.folder is not None and self.folder.source is not None:
            self.query_one(MessageList).reload(self.folder.source)
            self.run_worker(
                later(self._read_header, self.folder),
                group="header",
                exclusive=True,
                exit_on_error=False,
            )
        else:
            first = self._first_folder()
            messages = self.query_one(MessageList)
            if first is not None:  # The first sync has filled the cache.
                self.open_folder(first, keep=False)
            elif self.folder is None and messages.note != self._no_folder():
                messages.show(None, self.scope, note=self._no_folder())  # An account was added.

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
        """Run the app, with SIGTERM and SIGHUP asking it to exit, as does the terminal going
        away without a SIGHUP, and the signals' handlers given back once it has stopped.

        It returns once the live updates' watchers have ended too, on threads of their own
        (#112), as the event loop's pool of thread workers waits for its threads: so nothing
        they do, such as a log line, comes after the run. Once a signal, or the terminal going
        away, has ended the app, it waits for them :attr:`LiveUpdates.signal_wait` seconds at
        most, since the process should end: one held up by a keychain prompt doesn't keep it.

        Args:
            **options: As for ``App.run_async``.
        """
        self._take_signals()
        watch: HangupWatch | None = None
        try:
            if not options.get("headless"):
                watch = self._watch_terminal()
            return await super().run_async(**options)
        finally:
            if watch is not None:
                watch.stop()
            self._give_back_signals()
            if self.live is not None:
                self.live.stop()  # As the app unmounted, unless it ended before that.
                wait = None if self.signalled is None else self.live.signal_wait
                if left := self.live.join(wait):
                    logger.info("the app ends with %d of its watchers still running", len(left))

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

    def _watch_terminal(self) -> HangupWatch | None:
        """Watch the terminal, which then asks the app to exit if it goes away without a
        SIGHUP (:mod:`~mail_archive.tui.hangup`).

        Returns:
            The watch, or None if the standard input, which Textual reads, isn't a terminal.
        """
        stdin = sys.__stdin__
        try:
            if stdin is None or not stdin.isatty():
                return None
            fd = stdin.fileno()
        except ValueError, OSError:  # Closed.
            return None
        loop = asyncio.get_running_loop()
        watch = HangupWatch(fd, partial(loop.call_soon_threadsafe, self._on_hangup))
        watch.start()
        return watch

    def _on_hangup(self) -> None:
        """Exit as on the first SIGHUP, now that the terminal has gone without one."""
        logger.info("the terminal went away without a SIGHUP")
        self._on_signal(signal.SIGHUP)

    # --- For tests and benchmarks -----------------------------------------------------------

    @property
    def settled(self) -> bool:
        """Whether the app has drawn all it was asked to: nothing is read or waiting to be, and
        the reader has put the text in view where it belongs (#10)."""
        if not self.data.idle or self.query_one(MessageList).busy:
            return False
        if self.query_one(ExplorerTree).busy:
            return False
        if self.query_one(ReaderPane).placing:
            return False
        return not any(worker.is_running for worker in self.workers if worker.name != "mail-data")


def _found(
    cache: Any,
    query: Query,
    tz: tzinfo | None,
    me: frozenset[str],
    now: datetime,
    retired: frozenset[str],
    inside: Listed | None = None,
    opened: int | None = None,
    kept: Sequence[tuple[int, int]] = (),
    alone: tuple[int, int] | None = None,
) -> tuple[Found, tuple[Row, list[Row]] | None]:
    """Run a search on the data thread, for the list: :func:`mail_archive.core.listing.found`,
    its hits gathered into their conversations (#289), inside a folder, All Inboxes or a view,
    or an Explorer group of one (#11, #163), when one is given. On the same snapshot, the
    messages of the conversation whose messages the list shows, by its thread, while the search
    still gathers it, so that they stay shown as the search runs again. ``kept`` are the
    messages the cursor's row stands for, which it keeps listed, though it no longer finds
    them, while they are there; ``alone``, the message alone on the cursor's row, which it keeps
    a row of its own (#404).

    Returns:
        What it found; and that conversation's row among them, with its messages, or None.
    """
    with read_transaction(cache):
        found = listing.found(
            cache,
            query,
            retired=retired,
            limit=SEARCH_LIMIT,
            tz=tz,
            me=me,
            now=now,
            source=inside,
            conversations=True,
            kept=kept,
            alone=alone,
        )
        if opened is None:
            return found, None
        row = next((r for r in found.rows if r.thread == opened and r.messages > 1), None)
        if row is None:
            return found, None
        return found, (row, listing.conversation_rows(cache, row.members, row.hits))
