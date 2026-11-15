"""Live updates in the TUI (#13): new mail shows up without a key press.

- **Watchers.** As the app starts, :class:`LiveUpdates` runs an
  :class:`~mail_archive.core.live.AccountWatcher` for each account on a Textual thread worker
  (D6), and for an account added in the TUI, as it is added (:meth:`LiveUpdates.watch`). Each
  waits in ``IDLE`` on its account's background connection, and syncs INBOX, or All Mail on
  Gmail, when the server reports a change. What a watcher reports comes to the app as a
  :class:`LiveChanged` message, and a folder sync that changed mail refreshes the screen through
  the app's refresh path (#29) at once, rather than at the next poll.
- **Periodic sync.** As the app starts, and then every ``sync_minutes`` of the config (5 by
  default), the app runs its sync job on every account, as ``ctrl+r`` does, but automatically;
  in a run that began with no accounts, every ``sync_minutes`` from when the first is added.
  :meth:`LiveUpdates.sessions` lends it each watcher's connection, so an account never has a
  second one for syncing. An automatic sync says nothing when all goes well, and each warning or
  error once, until a sync no longer says it.
- **Locking.** Both yield to another sync's per-account lock, such as ``mail-archive sync`` in
  another terminal: the automatic sync leaves the account to it, without a word, and the watcher
  tries again shortly. The other sync's writes reach the screen through the app's poll.
- **A sweep after mail leaves.** A folder sync that finds mail gone takes "only copy" away until
  the next complete sweep (D9, invariant 3), so a sync of that account follows,
  :attr:`LiveUpdates.sweep_delay` seconds later.
- **The status bar** says ``live`` while every account is watched, and names an account that is
  offline while its watcher reconnects.
"""

from contextlib import AbstractContextManager
from functools import partial
from typing import TYPE_CHECKING

from textual.css.query import NoMatches
from textual.message import Message
from textual.timer import Timer

from mail_archive.config import Account
from mail_archive.core.imap import ImapSession
from mail_archive.core.live import (
    FIRST_BACKOFF,
    IDLE_SECONDS,
    MAX_BACKOFF,
    RETRY_SECONDS,
    AccountWatcher,
    Ended,
    FolderSynced,
    LiveEvent,
    Offline,
    Watching,
)
from mail_archive.tui import syncing
from mail_archive.tui.text import one_line
from mail_archive.tui.widgets.status_bar import StatusBar
from mail_archive.tui.work import Job, JobNote

if TYPE_CHECKING:
    from mail_archive.tui.app import MailArchiveApp

#: The worker group of the watchers, which run as long as the app does.
LIVE_GROUP = "live"

#: How long after a folder sync finds mail gone the sweep that follows it starts, in seconds.
SWEEP_DELAY = 10.0


class LiveChanged(Message):
    """A watcher has something to report.

    Attributes:
        event: What it reports.
    """

    def __init__(self, event: LiveEvent) -> None:
        """Make the message.

        Args:
            event: What the watcher reports.
        """
        super().__init__()
        self.event = event


class LiveUpdates:
    """The app's live updates: a watcher per account, the periodic sync, and the sweeps that
    follow mail leaving.

    Every method runs on the UI thread, except what the watchers call on theirs.

    Attributes:
        idle_seconds: How long each ``IDLE`` lasts before it is re-issued.
        retry_seconds: How soon a watcher's folder sync that a lock kept out tries again.
        first_backoff: The first wait before a watcher reconnects.
        max_backoff: The longest wait before a watcher reconnects.
        sweep_delay: How long after mail leaves its sweep starts.
    """

    def __init__(self, app: MailArchiveApp) -> None:
        """Prepare live updates for an app, which start with :meth:`start`.

        Args:
            app: The app.
        """
        self._app = app
        self.idle_seconds = IDLE_SECONDS
        self.retry_seconds = RETRY_SECONDS
        self.first_backoff = FIRST_BACKOFF
        self.max_backoff = MAX_BACKOFF
        self.sweep_delay = SWEEP_DELAY
        self._watchers: dict[str, AccountWatcher] = {}
        self._states: dict[str, LiveEvent] = {}
        self._sweeps: set[str] = set()  # Accounts to sweep soon, as mail left them.
        self._timer: Timer | None = None
        self._periodic: Timer | None = None
        self._said: set[str] = set()  # What the last automatic sync said.
        self._saying: set[str] = set()  # What the one running says.

    def start(self) -> None:
        """Start a watcher per account, the periodic sync, and a first sync now."""
        for account in self._app.config.accounts:
            self.watch(account)
        self.sync_all()

    def watch(self, account: Account) -> None:
        """Start an account's watcher, as the app starts or once the account is added in the
        TUI; and the periodic sync, unless it runs already, as when the run began with none.

        Args:
            account: The account.
        """
        if account.id in self._watchers:  # As when an add ended while the app was starting.
            return
        app = self._app
        backends = app.backends
        watcher = AccountWatcher(
            account.id,
            partial(backends.open_session, account),
            backends.data_dir,
            self._post,
            idle_seconds=self.idle_seconds,
            retry_seconds=self.retry_seconds,
            first_backoff=self.first_backoff,
            max_backoff=self.max_backoff,
        )
        self._watchers[account.id] = watcher
        app.run_worker(
            watcher.run,
            thread=True,
            name=f"live:{account.id}",
            group=LIVE_GROUP,
            exit_on_error=False,
        )
        if self._periodic is None:
            self._periodic = app.set_interval(app.sync_seconds, self.sync_all, name="periodic-sync")
        self._show()  # Not live until this account is watched too.

    def stop(self) -> None:
        """Stop every watcher, closing its connection, so none keeps the app waiting."""
        for watcher in self._watchers.values():
            watcher.stop()

    def sync_all(self) -> None:
        """Sync every account automatically, unless a sync is running already."""
        self._app.start_sync(self._app.config.accounts, automatic=True)

    def sessions(self, account: Account) -> AbstractContextManager[ImapSession]:
        """The session a sync uses for an account: its watcher's connection, lent, or else a
        connection of its own, as when the app runs without live updates.

        Args:
            account: The account.

        Returns:
            A context manager that holds the account's sync lock while it lends the session.
        """
        watcher = self._watchers.get(account.id)
        if watcher is None:
            return syncing.locked_session(self._app.backends, account)
        return watcher.lend()

    def changed(self, event: LiveEvent) -> None:
        """Take in what a watcher reports.

        Args:
            event: What it reports.
        """
        if isinstance(event, FolderSynced):
            folders = event.result.folders
            if any(one.new or one.changed or one.removed or one.reset for one in folders):
                self._app.refresh_mail()
            if event.sweep_wanted:
                self.sweep_soon(event.account)
            return
        self._states[event.account] = event
        if isinstance(event, Ended) and event.reason is not None:
            self._app.notify(
                one_line(f"{self._name(event.account)}: no live updates: {event.reason}"),
                severity="warning",
                markup=False,
                timeout=10,
            )
        self._show()

    def sweep_soon(self, account: str) -> None:
        """Sweep an account soon, with any others that want it.

        Args:
            account: The account id.
        """
        self._sweeps.add(account)
        if self._timer is None:
            self._timer = self._app.set_timer(self.sweep_delay, self._sweep)

    def worth_saying(self, note: JobNote) -> bool:
        """Whether an automatic sync's note is worth a notification.

        Args:
            note: The note.

        Returns:
            False for news that all went well, and for what the last automatic sync said too.
        """
        if note.severity == "information":
            return False
        self._saying.add(note.text)
        return note.text not in self._said

    def job_ended(self, job: Job) -> None:
        """Note that a job has ended, and start a sweep that waited for it.

        Args:
            job: The job.
        """
        if job.kind != "sync":
            return
        if job.automatic:
            self._said, self._saying = self._saying, set()
        if self._sweeps and self._timer is None:
            self._sweep()

    def _sweep(self) -> None:
        """Sweep the accounts that mail left, unless a sync is running: then, once it ends."""
        self._timer = None
        accounts = [one for one in self._app.config.accounts if one.id in self._sweeps]
        if self._app.start_sync(accounts, automatic=True):
            self._sweeps.clear()

    def _post(self, event: LiveEvent) -> None:
        """Hand a watcher's event to the app, on the watcher's thread.

        Args:
            event: The event.
        """
        try:
            self._app.post_message(LiveChanged(event))
        except RuntimeError:  # The app's loop has closed: nothing is left to show it.
            pass

    def _name(self, account: str) -> str:
        """An account's name, safe to draw."""
        for one in self._app.config.accounts:
            if one.id == account:
                return one_line(one.name) or one.id
        return account

    def _show(self) -> None:
        """Say in the status bar whether mail is live, or which account is offline."""
        offline = [self._name(a) for a, state in self._states.items() if isinstance(state, Offline)]
        watching = [a for a, state in self._states.items() if isinstance(state, Watching)]
        try:
            status = self._app.query_one(StatusBar)
        except NoMatches:  # The app is closing, and its screen is gone.
            return
        if offline:  # Short, so the key hints still fit at 120 columns.
            said = offline[0] if len(offline) == 1 else f"{len(offline)} accounts"
            status.set_live(f"{said} offline", warning=True)
        elif self._watchers and len(watching) == len(self._watchers):
            status.set_live("live")
        else:
            status.set_live(None)
