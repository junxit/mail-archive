"""Live updates in the TUI (#13): new mail shows up without a key press.

- **Watchers.** As the app starts, :class:`LiveUpdates` runs an
  :class:`~mail_archive.core.live.AccountWatcher` for each account, and for an account added in
  the TUI, as it is added (:meth:`LiveUpdates.watch`). Each runs on a thread of its own, as
  :mod:`~mail_archive.tui.hangup`'s watch does, rather than on the event loop's pool of thread
  workers, so that however many accounts there are, the pool keeps its threads for jobs and
  opening mail (D6, #112). Each waits in ``IDLE`` on its account's background connection, and
  syncs INBOX, or All Mail on Gmail, when the server reports a change. What a watcher reports
  comes to the app as a :class:`LiveChanged` message, and a folder sync that changed mail
  refreshes the screen through the app's refresh path (#29) at once, rather than at the next
  poll.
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
- **A refused login (#112).** Every login a watcher or a sync makes goes through
  :class:`~mail_archive.core.logins.RefusedLogins`. Once a server refuses an account's login,
  the automatic syncs pass the account over without logging in, until its password changes:
  each reads the password, as a sync does, but logs in only with another one than the server
  refused. ``ctrl+r`` tries the account again. The refusal is said once, in a notification that
  says ``ctrl+r`` tries again; the watcher waits meanwhile, and watches again once a sweep's
  login works.
- **The status bar** says ``live`` while every account is watched, names an account whose login
  was refused, and else one that is offline while its watcher reconnects.
"""

import threading
import time
from contextlib import AbstractContextManager
from functools import partial
from typing import TYPE_CHECKING

from rich.cells import cell_len
from textual.css.query import NoMatches
from textual.message import Message
from textual.timer import Timer

from mail_archive.backends import SessionOpener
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
from mail_archive.core.logins import Refusal, RefusedLogins
from mail_archive.tui import syncing
from mail_archive.tui.keys import display
from mail_archive.tui.text import fit, one_line
from mail_archive.tui.widgets.status_bar import StatusBar
from mail_archive.tui.work import Job, JobNote

if TYPE_CHECKING:
    from mail_archive.tui.app import MailArchiveApp

#: How long after a folder sync finds mail gone the sweep that follows it starts, in seconds.
SWEEP_DELAY = 10.0

#: How long the notification of a refused login stays, in seconds.
REFUSED_TIMEOUT = 15.0

#: The most cells the status bar's note of a refused login takes, its account's name shortened
#: to fit, so that the default key hints still fit beside it at 120 columns: of the bar's 118
#: inside its padding, the legend takes 62, the gap before the note 3 and the hints 25, which
#: need one more to show (#112).
LIVE_CELLS = 27

#: How long, at most, the app's run waits for the watchers' threads once a signal, or the
#: terminal going away, has ended it, in seconds (#112). A watcher in ``IDLE`` ends within a
#: second, but one held up reading a password, as by a keychain prompt nobody answers, would
#: hold the process up as long; the threads are daemon threads, which an exit doesn't wait for.
SIGNAL_WAIT = 5.0


class LiveChanged(Message):
    """A watcher, or a login, has something to report.

    Attributes:
        event: What it reports.
    """

    def __init__(self, event: LiveEvent | Refusal) -> None:
        """Make the message.

        Args:
            event: What the watcher reports, or what a login changed.
        """
        super().__init__()
        self.event = event


class LiveUpdates:
    """The app's live updates: a watcher per account, the periodic sync, and the sweeps that
    follow mail leaving.

    Every method runs on the UI thread, except :meth:`sessions`, which a sync calls on its job's
    thread, and the logins and reports that watchers and syncs make on theirs.

    Attributes:
        idle_seconds: How long each ``IDLE`` lasts before it is re-issued.
        retry_seconds: How soon a watcher's folder sync that a lock kept out tries again.
        first_backoff: The first wait before a watcher reconnects.
        max_backoff: The longest wait before a watcher reconnects.
        sweep_delay: How long after mail leaves its sweep starts.
        signal_wait: How long, at most, the app's run waits for the watchers' threads once a
            signal, or the terminal going away, has ended it (:data:`SIGNAL_WAIT`).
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
        self.signal_wait = SIGNAL_WAIT
        self._watchers: dict[str, AccountWatcher] = {}
        self._threads: dict[str, threading.Thread] = {}  # Each watcher's own.
        self._stopped = False
        self._states: dict[str, LiveEvent] = {}
        self._refused = RefusedLogins(self._post)  # The logins servers refused (#112).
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
        """Start an account's watcher, on a thread of its own, as the app starts or once the
        account is added in the TUI; and the periodic sync, unless it runs already, as when the
        run began with none.

        Args:
            account: The account.
        """
        if account.id in self._watchers:  # As when an add ended while the app was starting.
            return
        if self._stopped:  # The app is ending, and waits only for the watchers it stopped.
            return
        app = self._app
        watcher = AccountWatcher(
            account.id,
            partial(self._log_in, account),
            app.backends.data_dir,
            self._post,
            idle_seconds=self.idle_seconds,
            retry_seconds=self.retry_seconds,
            first_backoff=self.first_backoff,
            max_backoff=self.max_backoff,
        )
        self._watchers[account.id] = watcher
        # Not a thread worker, which would hold a thread of the event loop's pool for the
        # app's life: with a few accounts on one or two CPUs, none would be left for jobs.
        thread = threading.Thread(target=watcher.run, name=f"live:{account.id}", daemon=True)
        self._threads[account.id] = thread
        thread.start()
        if self._periodic is None:
            self._periodic = app.set_interval(app.sync_seconds, self.sync_all, name="periodic-sync")
        self._show()  # Not live until this account is watched too.

    def stop(self) -> None:
        """Stop every watcher, closing its connection, so none keeps the app waiting; and start
        no more."""
        self._stopped = True
        for watcher in self._watchers.values():
            watcher.stop()

    def join(self, timeout: float | None = None) -> list[threading.Thread]:
        """Wait for every watcher's thread to end, as each does within a second of
        :meth:`stop` while it waits in ``IDLE``.

        Args:
            timeout: How long to wait for them all, at most, in seconds; None to wait as long as
                they take.

        Returns:
            The threads still running when the time ran out: daemon threads, which an exit
            doesn't wait for.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        for thread in list(self._threads.values()):
            thread.join(None if deadline is None else max(0.0, deadline - time.monotonic()))
        return [thread for thread in self._threads.values() if thread.is_alive()]

    def threads(self) -> list[threading.Thread]:
        """The watchers' threads, in the order they started.

        Returns:
            The threads, ended ones too.
        """
        return list(self._threads.values())

    def sync_all(self) -> None:
        """Sync every account automatically, unless a sync is running already."""
        self._app.start_sync(self._app.config.accounts, automatic=True)

    def sessions(self, account: Account, *, automatic: bool) -> AbstractContextManager[ImapSession]:
        """The session a sync uses for an account: its watcher's connection, lent, or else a
        connection of its own, as before the watchers start.

        Either logs in only if the account's server hasn't refused the same password before,
        unless the sync is ``ctrl+r``'s, which tries again (#112).

        Args:
            account: The account.
            automatic: Whether the app started the sync on its own.

        Returns:
            A context manager that holds the account's sync lock while it lends the session. It
            raises :class:`~mail_archive.core.logins.LoginRefused` if the login is refused, now
            or before: this has said so.
        """
        log_in = partial(self._log_in, account, again=not automatic)
        watcher = self._watchers.get(account.id)
        if watcher is None:
            return syncing.locked_session(self._app.backends, account, log_in=log_in)
        return watcher.lend(log_in)

    def changed(self, event: LiveEvent | Refusal) -> None:
        """Take in what a watcher reports, or what a login changed.

        Args:
            event: What it reports.
        """
        if isinstance(event, Refusal):
            if event.reason is not None:  # Refused now: said once, here, whoever logged in.
                self._say_refused(event.account, event.reason)
            self._show()
            return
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

    def _log_in(self, account: Account, *, again: bool = False) -> ImapSession:
        """Log in to an account's server, for its watcher or a sweep, on their thread: unless
        the server refused the same password before, and this isn't ``ctrl+r``'s sweep (#112).

        Args:
            account: The account.
            again: Try even the password the server refused.

        Returns:
            The session.

        Raises:
            LoginRefused: If the server refuses the login, now or before, as said here.
            Exception: Whatever else reading the password, or logging in, raises.
        """
        backends = self._app.backends
        return self._refused.log_in(
            account.id,
            partial(backends.read_password, account),
            partial(_open_with, backends.open_session, account),
            again=again,
        )

    def _say_refused(self, account: str, reason: str) -> None:
        """Say once that an account's server refused its login, and what tries again.

        Args:
            account: The account id.
            reason: What the server said. Untrusted text (D20).
        """
        keys = self._app.keys.keys_for("sync")
        again = f"; {display(keys[0])} tries again" if keys else ""
        self._app.notify(
            one_line(
                f"{self._name(account)}: {reason.rstrip('. ')}. Syncs on their own pass it over "
                f"until its password changes{again}."
            ),
            severity="error",
            markup=False,
            timeout=REFUSED_TIMEOUT,
        )

    def _post(self, event: LiveEvent | Refusal) -> None:
        """Hand a watcher's event, or a login's change, to the app, on the thread that made it.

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
        """Say in the status bar whether mail is live, or which account's login was refused,
        or else which is offline."""
        refused = [self._name(a.id) for a in self._app.config.accounts if a.id in self._refused]
        offline = [
            self._name(a)
            for a, state in self._states.items()
            if isinstance(state, Offline) and a not in self._refused
        ]
        watching = [a for a, state in self._states.items() if isinstance(state, Watching)]
        try:
            status = self._app.query_one(StatusBar)
        except NoMatches:  # The app is closing, and its screen is gone.
            return
        # Short, so the key hints still fit at 120 columns.
        if refused:  # First: only the user can mend it.
            said = refused[0] if len(refused) == 1 else f"{len(refused)} accounts"
            status.set_live(_fitted(said, ": login refused"), warning=True)
        elif offline:
            said = offline[0] if len(offline) == 1 else f"{len(offline)} accounts"
            status.set_live(f"{said} offline", warning=True)
        elif self._watchers and len(watching) == len(self._watchers):
            status.set_live("live")
        else:
            status.set_live(None)


def _fitted(name: str, rest: str) -> str:
    """A note for the status bar's live text: an account's name, then the rest, the name cut
    with an ellipsis if need be, as the list cuts text, so that the whole takes
    :data:`LIVE_CELLS` cells at most.

    Args:
        name: The name, safe to draw.
        rest: What follows it, such as ``": login refused"``.

    Returns:
        The text.
    """
    room = LIVE_CELLS - cell_len(rest)
    return (fit(name, room) if cell_len(name) > room else name) + rest


def _open_with(open_session: SessionOpener, account: Account, password: str) -> ImapSession:
    """Log in to an account's server with the password read for it, read-only.

    However the login ends, the password leaves this frame, which the traceback of a failed
    login keeps, as when the server can't be reached: a crash screen that shows local
    variables, as Textual's does, can't show it (D16).

    Args:
        open_session: The run's session opener.
        account: The account.
        password: The password.

    Returns:
        The session.
    """
    try:
        return open_session(account, password=password)
    finally:
        del password  # Out of tracebacks that show local variables (D16).
