"""Live updates in the TUI (#13): new mail shows up without a key press.

- **Watchers.** As the app starts, :class:`LiveUpdates` runs an
  :class:`~mail_archive.core.live.AccountWatcher` for each account, and for an account added in
  the TUI, as it is added (:meth:`LiveUpdates.watch`). Each runs on a thread of its own, as
  :mod:`~mail_archive.tui.hangup`'s watch does, rather than on the event loop's pool of thread
  workers, so that however many accounts there are, the pool keeps its threads for jobs and
  opening mail (D6, #112). Each waits in ``IDLE`` on its account's background connection, and
  syncs INBOX, or All Mail on Gmail, when the server reports a change. The flag changes a folder
  sync reads, as one made in webmail, or the star a Gmail move into Starred leaves to the next
  sync, rename their vault files then, on the watcher's thread, before it lets the account's
  lock go, as the sync job renames a sweep's (:func:`~mail_archive.tui.syncing.rename_for_watcher`,
  D2, #400); while another command holds the vault they are owed, as the sync job's are, and
  each folder sync after makes those owed once it finds the vault free (#420). What
  a watcher reports comes to the app as a :class:`LiveChanged` message, and a folder sync that
  changed mail refreshes the screen through the app's refresh path (#29) at once, rather than
  at the next poll.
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
  the automatic syncs no longer log in to the account, until its password changes: each reads
  the password, as a sync does, but logs in only with another one than the server refused, so
  an account with no connection to borrow is passed over. ``ctrl+r`` tries the account again.
  A read that finds the refused password stands for the logins after it for half a minute,
  which read nothing (#152); ``ctrl+r`` reads it anyway, and the app forgets the reads as it
  reads its config again, as an account added has it do.
  The refusal is said once, in a notification that says ``ctrl+r`` tries again; the watcher
  waits meanwhile, and watches again once a sweep's login works.
- **A login mail-archive can't send (#153)**, as its server offers no way to, such as no
  ``AUTH=PLAIN`` for a password outside ASCII, sends nothing, and is passed over, and tried
  again by ``ctrl+r``, as a refused login is. But its notification says the server's
  configuration is in the way, not a wrong password, and what the server would have to offer;
  the status bar says the account can't be logged in to; and the reader, the archive and the
  writes say that the server's configuration keeps mail-archive out. A login whose username or
  password holds a character mail-archive can't send, such as a control character or a NUL,
  sends nothing either, and is passed over the same way (#271): its notification says which,
  and that a changed password mends it, as a refused login's does; the status bar says the
  account can't be logged in to; and the reader, the archive and the writes say that
  mail-archive didn't send the login.
- **A password that can't be had (#126)**, as when the keychain has none for the account, or
  its ``password_cmd`` fails, has the watcher say once that the account has no live updates,
  and why; it then waits as for a refused login, reading the password no more on its own,
  until a sync's login works, the periodic one's or ``ctrl+r``'s: it takes that connection.
  The reader's login or an archive's that works ends the wait too, though they keep their
  sessions (D6): :class:`Logins` tells the watcher, on that login's thread, and it logs in on
  its own, without waiting for the next sync (#221); a write's login, which doesn't go through
  :meth:`Logins.log_in`, doesn't. Meanwhile the status bar names the account, and says ``live``
  again once every account is watched. A read that fails stands for the logins after it for
  half a minute too, refused or not (#236): they raise its
  ``CredentialError`` again, with its words, reading nothing, so that opening a conversation
  runs a failing ``password_cmd`` once. The app forgets the reads as ``ctrl+r`` starts its sync,
  and as it reads its config again, so the next login reads it: the reader's too, since a sweep
  that borrows a watcher's connection logs in to nothing. What the reader couldn't open for it
  opens again once a login of the account works, as :class:`Logins` posts a
  :class:`LoginWorked`, or as ``ctrl+r``'s sync ends, unless the last read failed (#266).
- **The reader's logins (#125)** go through the same one, the app's :class:`Logins`, which it
  holds rather than the live updates, as a run without them opens mail too. While an account's
  login is refused, opening mail that is neither archived nor cached logs in to nothing, and the
  reader says so, and which key tries again; a refusal of its login is recorded, and said, as a
  sync's is, so the automatic syncs don't log in to the account either.
- **The archive's logins (#151)** go through it too. An archive asks :meth:`Logins.refuses`
  before it journals anything, so an account whose login is refused is left out of the archive
  without a login and with nothing written, and the archive's own note says which key tries the
  account again. Asked while a login of the account is on its way, as the watcher's is as the
  app starts, it waits for that login's answer first, so a refusal it brings counts too (#239).
  It asks before it takes the vault's lock, and its login, made under the lock, doesn't wait
  for the account's turn: the archive lets the lock go to wait (#320).
- **The writes' logins (#238)** go through it too: ``U``, ``s``, ``m``, ``#``, ``u`` and the
  read mark on opening. Each job logs in through :attr:`Logins.refused` itself, with an opener
  that :mod:`~mail_archive.tui.writing` names, since this module names nothing that writes
  (#178). It asks first, as an archive does, and opens nothing while a refusal stands; its
  login under the vault's lock doesn't wait for the account's turn: the job lets the lock go to
  wait (#320); its note says why in :meth:`Logins.problem`'s words, and a refusal of its login is
  recorded, and said, as a sync's is.
- **One login at a time (#156).** Through it, one login per account goes to its server at a
  time, whoever makes it, a write too. One begun meanwhile waits for that one's answer, a
  watcher's on its own thread and the others on their thread workers, never on the UI thread,
  and takes a refusal of the same password for its own: so the reader's login and a watcher's,
  begun at once as the app starts, send a wrong password once. Meanwhile the reader says it is
  fetching the message from the server, and keys answer; and no wait holds the vault's lock, so
  a command that needs the vault isn't turned away as busy (#320). A watcher's own login stops
  as the watcher does, as the app ends: a wait for its turn ends at once, and one not yet sent
  isn't (#239). A login already sent, or one that the reader or a job waits to send, is still
  waited for as the app ends, up to 30 seconds.
- **A server that can't check logins just now (#154)**, as it fails a login with RFC 5530's
  ``[UNAVAILABLE]``, hasn't refused it: nothing is recorded (D16), and the syncs on their own go
  on trying, as does the account's watcher, after a wait that grows from half a minute to five
  minutes (:class:`~mail_archive.core.live.LoginsDown`, #326), so that its mail is live again
  without waiting for the next sync. Each login a watcher or a sweep makes tells the app how it
  ended, as an :class:`Unavailable`: the first that fails so has a notification say once, until
  a login ends otherwise or is refused, that the account's server can't check logins just now,
  and what it said; the status bar names the account meanwhile. Those, not the watcher's
  events, keep the spell, since a sweep's login can end one, or start one, as well: once a
  sweep's login works, the note goes, while the sweep still has the connection. A try of the
  watcher's that can't reach the server, or read the password, ends the spell too, and the
  status bar then names the account as its watcher's event says, offline or without a password.
  An automatic sync leaves that failure to the notification, and ``ctrl+r``'s sync says its own,
  as it does any error.
- **The status bar** says ``live`` while every account is watched, names an account whose login
  was refused, or can't be sent (#153, #271), else one whose watcher waits for its password
  (#221), since only the user can mend either, else one whose server can't check logins just
  now (#154), and else one that is offline while its watcher reconnects.
"""

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING

from rich.cells import cell_len
from textual.css.query import NoMatches
from textual.message import Message
from textual.timer import Timer

from mail_archive.backends import SessionOpener
from mail_archive.config import Account
from mail_archive.core.imap import ImapLoginError, ImapSession
from mail_archive.core.live import (
    FIRST_BACKOFF,
    IDLE_SECONDS,
    MAX_BACKOFF,
    RETRY_SECONDS,
    UNAVAILABLE_BACKOFF,
    AccountWatcher,
    Ended,
    FolderSynced,
    LiveEvent,
    NoPassword,
    Offline,
    Watching,
)
from mail_archive.core.logins import LoginStop, Refusal, RefusedLogins, for_now
from mail_archive.credentials import CredentialError
from mail_archive.tui import syncing
from mail_archive.tui.keys import display
from mail_archive.tui.text import fit, one_line
from mail_archive.tui.widgets.status_bar import StatusBar
from mail_archive.tui.work import Job, JobNote

if TYPE_CHECKING:
    from mail_archive.tui.app import MailArchiveApp

#: How long after a folder sync finds mail gone the sweep that follows it starts, in seconds.
SWEEP_DELAY = 10.0

#: How long the notification of a refused login stays, in seconds, and that of a server that
#: can't check logins just now (#154).
REFUSED_TIMEOUT = 15.0

#: The most cells the status bar's note of a refused login takes, or of a server that can't
#: check logins (#154), or of a watcher waiting for its password (#221), its account's name
#: shortened to fit, so that the default key hints still fit beside it at 120 columns: of the
#: bar's 118 inside its padding, the legend takes 62, the gap before the note 3 and the hints 25,
#: which need one more to show (#112).
LIVE_CELLS = 27

#: How long, at most, the app's run waits for the watchers' threads once a signal, or the
#: terminal going away, has ended it, in seconds (#112). A watcher in ``IDLE`` ends within a
#: second, but one held up reading a password, as by a keychain prompt nobody answers, would
#: hold the process up as long; the threads are daemon threads, which an exit doesn't wait for.
SIGNAL_WAIT = 5.0

#: What reading a password raises when it can't be had: a watcher waits after one (#126), and
#: the run's logins keep a read that raised one for the logins after it, which raise one of its
#: kind with its words (#236). Both name the same, so that each still tells it apart.
NO_PASSWORD: tuple[type[Exception], ...] = (CredentialError,)


@dataclass(frozen=True, slots=True)
class Unavailable:
    """How a login that live updates made for an account ended, a watcher's or a sweep's (#154):
    whether its server failed it only for now, with RFC 5530's ``[UNAVAILABLE]``, as when its
    check of logins is down. That isn't a refusal, so nothing is recorded of it (D16).

    Attributes:
        account: The account id.
        reason: What the server said, from its ``[UNAVAILABLE]`` on, untrusted text (D20); None
            if the login ended otherwise: it worked, or failed another way.
        automatic: Whether the app made the login on its own, as a watcher and an automatic sync
            do; ``ctrl+r``'s sync says its own failure.
    """

    account: str
    reason: str | None
    automatic: bool = True


@dataclass(frozen=True, slots=True)
class LoginWorked:
    """A login of an account that :meth:`Logins.log_in` made has worked, whoever made it: the
    reader, an archive, a sync or a watcher (#266). The reader then opens again what it couldn't
    open as the account's password couldn't be had. Live updates take no notice of it.

    Attributes:
        account: The account id.
    """

    account: str


class LiveChanged(Message):
    """A watcher, or a login, has something to report.

    Attributes:
        event: What it reports.
    """

    def __init__(self, event: LiveEvent | Refusal | Unavailable | LoginWorked) -> None:
        """Make the message.

        Args:
            event: What the watcher reports, or what a login changed.
        """
        super().__init__()
        self.event = event


class Logins:
    """How the app logs in to its accounts' servers: the reader's foreground connection (#125),
    the archive (#151), the watchers and the syncs (#112), each through the run's one
    :class:`~mail_archive.core.logins.RefusedLogins`; and the writes (#238), whose jobs log in
    through :attr:`refused` with the opener of their own module. So once a server refuses an
    account's password, nothing logs in with it again, not even to open mail, to archive or to
    change mail, until it changes or ``ctrl+r`` tries again; and a refusal of the reader's
    login, or a write's, is recorded, and said, as a sync's is.

    The app makes it before its foreground connection and its live updates, and holds it, not
    the live updates: a run without them, as some tests make, opens mail, archives and syncs
    too. Logging in, :meth:`refuses` and :meth:`sessions` run on the thread that needs the
    session, never the UI's (D6), which is where a login waits for another of its account's on
    its way to the server (#156); :meth:`changed` runs on the UI thread, and :meth:`problem` and
    :meth:`password_problem` on any. Each login :meth:`log_in` makes that works, the reader's, an
    archive's, a sweep's or a watcher's, tells the live updates, if the run has them, on its own
    thread, so that a watcher waiting for the account's password logs in then (#221); and the
    app, from that thread, as a :class:`LoginWorked`, with live updates or without, so that the
    reader opens again what the account's password kept from opening (#266). A write's login
    doesn't, as it doesn't go through :meth:`log_in`.

    Attributes:
        refused: The accounts whose login a server refused, each with a keyed digest of the
            password refused, in memory only (D16); and each account's last read of its
            password that raised a :data:`NO_PASSWORD` error, as its kind, words and moment,
            which the logins in the half-minute after it raise again without reading (#236).
    """

    def __init__(self, app: MailArchiveApp) -> None:
        """Start with no login refused.

        Args:
            app: The app, to which each refusal, and each end of one, is posted as a
                :class:`LiveChanged`, from the thread of the login that made it.
        """
        self._app = app
        self.refused = RefusedLogins(partial(_post, app), no_password=NO_PASSWORD)

    def log_in(
        self,
        account: Account,
        *,
        again: bool = False,
        stop: LoginStop | None = None,
        waits: bool = True,
    ) -> ImapSession:
        """Log in to an account's server, read-only, on the caller's thread, never the UI's
        (D6): unless the server refused the same password before, and this doesn't try again.

        A login that works, whoever makes it, the reader, an archive or the live updates, ends
        the wait of the account's watcher for its password, if it waits, from this thread: the
        watcher then logs in on its own (#221). It is posted to the app, from this thread too,
        so that the reader opens again what the password kept from opening (#266).

        Args:
            account: The account.
            again: Try even the password the server refused, as ``ctrl+r``'s sync does.
            stop: Stops the login unless it has been sent, as a watcher's own is stopped as the
                app ends (#239).
            waits: Wait for the account's turn while another login of it is on its way, as
                every login does but an archive's, which it makes under the vault's lock: False
                raises :class:`~mail_archive.core.logins.LoginInFlight` then, having sent
                nothing, so that the archive waits with the lock let go (#320).

        Returns:
            The session.

        Raises:
            LoginRefused: If the server refuses the login, now or before, as said then.
            LoginInFlight: If it doesn't wait, and another login of the account is on its way.
            Exception: Whatever else reading the password, or logging in, raises; unless
                ``again``, a ``CredentialError`` that a read in the last half-minute raised,
                again, with nothing read (#236).
        """
        backends = self._app.backends
        session = self.refused.log_in(
            account.id,
            partial(backends.read_password, account),
            partial(_open_with, backends.open_session, account),
            again=again,
            stop=stop,
            waits=waits,
        )
        live = self._app.live
        if live is not None:  # A run without live updates has no watcher to tell.
            live.login_worked(account.id)
        _post(self._app, LoginWorked(account.id))  # With live updates or without (#266).
        return session

    def refuses(self, account: Account) -> bool:
        """Whether :meth:`log_in` would be refused without logging in, on the caller's thread,
        never the UI's (D6): the server refused the password the account would log in with now.

        Work that writes before it connects asks first, so that a refusal stops it before it
        has written anything: the archive does (#151), and says :meth:`problem` then. While a
        login of the account is on its way, as the watcher's is as the app starts, it waits for
        that login's answer first, half a minute at most, so that a refusal which that login
        brings counts too (#239).

        Args:
            account: The account.

        Returns:
            True if a login would be refused without being tried.

        Raises:
            ImapConnectionError: If a login of the account on its way had no answer in that
                half-minute (#239).
            Exception: Whatever reading the account's password raises; where it would read, a
                ``CredentialError`` that a read in the last half-minute raised, again, with
                nothing read (#236).
        """
        backends = self._app.backends
        return self.refused.refuses(account.id, partial(backends.read_password, account))

    def sessions(self, account: Account, *, automatic: bool) -> AbstractContextManager[ImapSession]:
        """The session a sync uses for an account with no watcher to lend one, as in a run
        without live updates: a connection of its own, logged in through :meth:`log_in`, which
        tries a refused password again unless the sync is automatic.

        Args:
            account: The account.
            automatic: Whether the app started the sync on its own; ``ctrl+r``'s isn't.

        Returns:
            A context manager that holds the account's sync lock while it lends the session. It
            raises :class:`~mail_archive.core.logins.LoginRefused` if the login is refused, now
            or before: that has been said.
        """
        log_in = partial(self.log_in, account, again=not automatic)
        return syncing.locked_session(self._app.backends, account, log_in=log_in)

    def changed(self, change: Refusal) -> None:
        """Say once that an account's server refused its login, whoever logged in, and which
        key tries again: with live updates or without. A login mail-archive couldn't send, as
        the server offers no way to, is said to be the server's configuration, not a wrong
        password, with what the server would have to offer (#153).

        Args:
            change: What a login changed. Its reason is untrusted text (D20).
        """
        if change.reason is None:  # A login worked: the status bar's to show.
            return
        said = f"{_name(self._app, change.account)}: {change.reason.rstrip('. ')}."
        if change.needs is None:
            said += " Syncs on their own won't log in to it until its password changes"
        else:
            said += (
                " The server's configuration is in the way, not a wrong password: it would have "
                f"to offer {change.needs}. Syncs on their own pass it over"
            )
        self._app.notify(
            one_line(f"{said}{_again(self._app)}."),
            severity="error",
            markup=False,
            timeout=REFUSED_TIMEOUT,
        )

    def problem(self, account: str) -> str:
        """Say why a refused login stops work on an account, now or before, and which key tries
        it again: the reader can't open a message of it (#125), and an archive of it makes no
        login (#151), nor does a write (#238). It doesn't quote the server, which the refusal's
        own notification did. A login mail-archive can't send, as the server offers no way to,
        is the server's configuration, not the password (#153). One whose username or password
        holds a character mail-archive can't send is mail-archive's, which didn't send it, not
        the server's, and a changed password mends it (#271).

        Args:
            account: The account id.

        Returns:
            The words, which the reader draws through ``safe_line()``, and which a job's note
            puts through it (D20).
        """
        name, needs = _name(self._app, account), self.refused.needs(account)
        if needs is not None:
            return (
                f"the server's configuration keeps mail-archive from logging in to {name}, as it "
                f"doesn't offer {needs}{_again(self._app)}"
            )
        if self.refused.unsent(account):  # No more of the password than the adapter's words.
            return (
                f"mail-archive didn't send {name}'s login, as its username or password holds a "
                "character mail-archive can't send, so it isn't tried again until its password "
                f"changes{_again(self._app)}"
            )
        return (
            f"the server refused {name}'s login, so it isn't tried again until its password "
            f"changes{_again(self._app)}"
        )

    def password_problem(self, why: str) -> str:
        """Say why the reader can't open a message as its account's password can't be had, and
        which key reads the password again, as :meth:`problem` says which key tries a refused
        login again (#272): that key's sync has the next login read it, the reader's too
        (#236), and the reader then opens the message, if it can (#266). Only the key and what
        it does are added to the read's words, which never hold what a ``password_cmd``
        printed (D16).

        Args:
            why: Why, in the read's words, as the reader's login said it: untrusted text (D20).

        Returns:
            The words, which the reader draws through ``safe_line()`` (D20).
        """
        does = "reads the password again, and opens this message if it can"
        return f"{why}{_again(self._app, does)}"


class LiveUpdates:
    """The app's live updates: a watcher per account, the periodic sync, and the sweeps that
    follow mail leaving.

    Every method runs on the UI thread, except :meth:`sessions`, which a sync calls on its job's
    thread, :meth:`login_worked`, which any login that works calls on its own (#221), and the
    logins and reports that watchers and syncs make on theirs: each login tells the app how it
    ended, as an :class:`Unavailable` (#154).

    Attributes:
        idle_seconds: How long each ``IDLE`` lasts before it is re-issued.
        retry_seconds: How soon a watcher's folder sync that a lock kept out tries again.
        first_backoff: The first wait before a watcher reconnects.
        unavailable_backoff: The first wait before a watcher logs in again after its server
            failed its login only for now (#326).
        max_backoff: The longest wait before a watcher reconnects, or logs in again.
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
        self.unavailable_backoff = UNAVAILABLE_BACKOFF
        self.max_backoff = MAX_BACKOFF
        self.sweep_delay = SWEEP_DELAY
        self.signal_wait = SIGNAL_WAIT
        self._watchers: dict[str, AccountWatcher] = {}
        self._threads: dict[str, threading.Thread] = {}  # Each watcher's own.
        self._stopped = False
        self._states: dict[str, LiveEvent] = {}
        # The accounts whose server can't check logins just now, each said once a spell (#154).
        self._unavailable: set[str] = set()
        self._logins = app.logins  # The app's, which the reader logs in through too (#125).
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
        # Set as the watcher is stopped, as the app ends: its own login, if it waits for its
        # account's turn, stops waiting at once, and sends nothing (#239).
        stop = LoginStop()
        watcher = AccountWatcher(
            account.id,
            partial(self._log_in, account, stop=stop),
            app.backends.data_dir,
            partial(_post, app),
            no_password=NO_PASSWORD,  # Then it waits for a sync's login (#126).
            login_stop=stop,
            # The flag changes each folder sync reads rename their vault files, as a sweep's
            # do, before the watcher lets the account's lock go (#400).
            flags_changed=partial(
                syncing.rename_for_watcher, app.backends, app.config.vault, account.id
            ),
            idle_seconds=self.idle_seconds,
            retry_seconds=self.retry_seconds,
            first_backoff=self.first_backoff,
            unavailable_backoff=self.unavailable_backoff,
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
        :meth:`stop` while it waits in ``IDLE``, and at once while its login waits for its
        account's turn (#239).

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
        unless the sync is ``ctrl+r``'s, which tries again (#112): for an account whose login
        was refused, it logs in even while the watcher still has a connection, as after the
        reader's login was refused (#125). Either login tells the app how it ended (#154).

        Args:
            account: The account.
            automatic: Whether the app started the sync on its own.

        Returns:
            A context manager that holds the account's sync lock while it lends the session. It
            raises :class:`~mail_archive.core.logins.LoginRefused` if the login is refused, now
            or before: that has been said.
        """
        log_in = partial(self._log_in, account, again=not automatic)
        watcher = self._watchers.get(account.id)
        if watcher is None:
            return syncing.locked_session(self._app.backends, account, log_in=log_in)
        if not automatic and account.id in self._logins.refused:
            return _trying(watcher, log_in)
        return watcher.lend(log_in)

    def login_worked(self, account: str) -> None:
        """End the wait of an account's watcher for its password, as a login of the account has
        just worked, whoever made it: on that login's thread, never the UI's (D6, #221). The
        watcher then logs in on its own, as the reader's session and an archive's are their
        own; one that has a connection, or waits after a refused login, carries on as it was,
        and one that waits to log in again, as its server couldn't check logins, waits its time
        out (#326).

        Args:
            account: The account id.
        """
        watcher = self._watchers.get(account)
        if watcher is not None:
            watcher.login_worked()

    def changed(self, event: LiveEvent | Refusal | Unavailable) -> None:
        """Take in what a watcher reports, or what a login changed, which the app's
        :class:`Logins` has said, or how a login for live updates ended (#154).

        Args:
            event: What it reports.
        """
        if isinstance(event, Unavailable):
            self._login_ended(event)
            return
        if isinstance(event, Refusal):
            # Refused now, or a login worked: either ends a spell of a server that couldn't
            # check logins (#154).
            self._unavailable.discard(event.account)
            self._show()
            return
        if isinstance(event, FolderSynced):
            folders = event.result.folders
            if any(one.new or one.changed or one.removed or one.reset for one in folders):
                self._app.refresh_mail()
            if event.sweep_wanted:
                self.sweep_soon(event.account)
            return
        before = self._states.get(event.account)
        self._states[event.account] = event
        if isinstance(event, Watching):  # Its login worked, whichever thread said what first.
            self._unavailable.discard(event.account)
        # Said once a wait for the password, though the watcher's own login, once another login
        # has worked, can find it gone again (#221).
        again = isinstance(event, NoPassword) and isinstance(before, NoPassword)
        if isinstance(event, Ended | NoPassword) and event.reason is not None and not again:
            self._app.notify(
                one_line(f"{_name(self._app, event.account)}: no live updates: {event.reason}"),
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

    def _log_in(
        self, account: Account, *, again: bool = False, stop: LoginStop | None = None
    ) -> ImapSession:
        """Log in to an account's server for its watcher or a sweep, through the app's
        :class:`Logins`, on their thread, never the UI's (D6); and tell the app how the login
        ended, as an :class:`Unavailable`, from that thread (#154).

        Args:
            account: The account.
            again: Try even the password the server refused, as ``ctrl+r``'s sweep does, the
                one login the app doesn't make on its own.
            stop: Stops the login unless it has been sent: the watcher's own, as the watcher is
                stopped (#239); None for a sweep's.

        Returns:
            The session.

        Raises:
            Exception: Whatever :meth:`Logins.log_in` raises.
        """
        said: str | None = None
        try:
            return self._logins.log_in(account, again=again, stop=stop)
        except ImapLoginError as error:  # Refusals too, whose words never hold the code.
            said = for_now(str(error))
            raise
        finally:
            _post(self._app, Unavailable(account.id, said, automatic=not again))

    def _login_ended(self, event: Unavailable) -> None:
        """Take in how a login for live updates ended (#154): the first of a spell that its
        server failed only for now is said once, unless ``ctrl+r``'s sync says it, and the
        status bar names the account until a login ends otherwise, or is refused.

        Args:
            event: How it ended.
        """
        account, spell = event.account, event.account in self._unavailable
        if event.reason is None:  # Worked, or failed another way: the spell is over.
            if spell:
                self._unavailable.discard(account)
                self._show()
            return
        if spell:  # Said once a spell, not once a try.
            return
        self._unavailable.add(account)
        if event.automatic:
            said = f"{_name(self._app, account)}: the server can't check logins just now"
            self._app.notify(
                one_line(
                    f"{said}: {event.reason.rstrip('. ')}. Syncs on their own go on trying"
                    f"{_again(self._app)}."
                ),
                severity="warning",
                markup=False,
                timeout=REFUSED_TIMEOUT,
            )
        self._show()

    def _show(self) -> None:
        """Say in the status bar whether mail is live, or which account's login was refused, or
        can't be logged in to as mail-archive sent nothing of its login, its server offering no
        way to send it (#153), or its username or password holding a character mail-archive
        can't send (#271), or else whose watcher waits for its password (#221), or else whose
        server can't check logins just now (#154), or else which is offline."""
        app, refused_logins = self._app, self._logins.refused
        refused = [a.id for a in app.config.accounts if a.id in refused_logins]
        # Not one whose server a later login found can't check logins: it read the password (#154).
        no_password = [
            a.id
            for a in app.config.accounts
            if isinstance(self._states.get(a.id), NoPassword)
            and a.id not in refused_logins
            and a.id not in self._unavailable
        ]
        unavailable = [
            a.id
            for a in app.config.accounts
            if a.id in self._unavailable and a.id not in refused_logins
        ]
        offline = [
            _name(app, a)
            for a, state in self._states.items()
            if isinstance(state, Offline) and a not in refused_logins
        ]
        watching = [a for a, state in self._states.items() if isinstance(state, Watching)]
        try:
            status = self._app.query_one(StatusBar)
        except NoMatches:  # The app is closing, and its screen is gone.
            return
        # Short, so the key hints still fit at 120 columns.
        if refused:  # First: unlike being offline, it doesn't end on its own.
            said = _name(app, refused[0]) if len(refused) == 1 else f"{len(refused)} accounts"
            # A login mail-archive couldn't send was refused by no server (#153, #271); "can't
            # log in" is true of every account named, whichever refused it.
            by_servers = not any(refused_logins.unsent(one) for one in refused)
            rest = ": login refused" if by_servers else ": can't log in"
            status.set_live(_fitted(said, rest), warning=True)
        elif no_password:  # Next: only the user can mend it too, as a refusal.
            one = len(no_password) == 1
            said = _name(app, no_password[0]) if one else f"{len(no_password)} accounts"
            status.set_live(_fitted(said, ": no password"), warning=True)
        elif unavailable:  # After a refusal, and apart from being offline: the server answers.
            one = len(unavailable) == 1
            said = _name(app, unavailable[0]) if one else f"{len(unavailable)} accounts"
            status.set_live(_fitted(said, ": logins down"), warning=True)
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


@contextmanager
def _trying(watcher: AccountWatcher, log_in: Callable[[], ImapSession]) -> Iterator[ImapSession]:
    """Lend a watcher's connection to ``ctrl+r``'s sweep of an account whose login was refused,
    with the login tried again first, as ``ctrl+r`` does (#112), even while the watcher still has
    a connection: as when the reader's login was refused (#125) once the password changed
    elsewhere, and the server kept the session it had let in before. Then the try is a login of
    its own, logged out at once, and the sweep borrows the watcher's connection only once the
    login has worked, which ends the refusal.

    Args:
        watcher: The account's watcher.
        log_in: How the sweep logs in, trying even the password the server refused.

    Yields:
        The session, which only the block may use.

    Raises:
        LoginRefused: If the server refuses the login again, as said then.
        Exception: Whatever else lending the connection, or logging in, raises.
    """
    tried = False

    def trying() -> ImapSession:
        nonlocal tried
        tried = True
        return log_in()

    with watcher.lend(trying) as session:
        if not tried:  # Lent without a login: the watcher's connection outlived the refusal.
            with log_in():
                pass
        yield session


def _post(app: MailArchiveApp, event: LiveEvent | Refusal | Unavailable | LoginWorked) -> None:
    """Hand a watcher's event, or a login's change or end, to the app, on the thread that made
    it.

    Args:
        app: The app.
        event: The event.
    """
    try:
        app.post_message(LiveChanged(event))
    except RuntimeError:  # The app's loop has closed: nothing is left to show it.
        pass


def _name(app: MailArchiveApp, account: str) -> str:
    """An account's name, safe to draw."""
    for one in app.config.accounts:
        if one.id == account:
            return one_line(one.name) or one.id
    return account


def _again(app: MailArchiveApp, does: str = "tries again") -> str:
    """What ends the words of a refused login, to say which key tries it again, or those of a
    password that can't be had, to say which key reads it again (#272): the sync action's own,
    from the key table, never a key written here.

    Args:
        app: The app.
        does: What the key does.

    Returns:
        ``"; ctrl+r tries again"``, or what else it does, with the first key the sync action
        has; empty if none.
    """
    keys = app.keys.keys_for("sync")
    return f"; {display(keys[0])} {does}" if keys else ""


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
