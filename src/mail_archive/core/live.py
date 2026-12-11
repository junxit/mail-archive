"""Live updates: IDLE on each account's background connection, between the sweeps that borrow it.

docs/PLAN.md §5.5 (step 8) and §5.7 describe the design.

**One background connection per account (D6).** An :class:`AccountWatcher` owns it, on a thread
of its own. While nothing else needs it, the watcher waits on it with ``IDLE`` (RFC 2177) in the
folder new mail arrives in: INBOX, or All Mail (``\\All``) on Gmail, where INBOX is a view of it
(D2). When the server reports a change there, the watcher syncs that folder alone
(:func:`~mail_archive.core.sync.sync_account` with ``folder``), and waits again. It syncs the
folder as it starts, and after each reconnection, too: mail may have come while nothing watched.
A sweep borrows the same connection with :meth:`AccountWatcher.lend`: the watcher ends its
``IDLE`` within :data:`~mail_archive.core.imap.IDLE_CHECK_SECONDS` and hands the connection over,
then takes it back once the sweep is done. So sync and IDLE share one connection per account,
and the foreground one stays free for opening mail.

**After a sweep.** Mail that came after the sweep's ``STATUS`` of the folder is in the folder as
the watcher opens it again, which ``IDLE`` never reports. So the watcher compares what that
``EXAMINE`` reports, UIDVALIDITY, UIDNEXT, EXISTS and HIGHESTMODSEQ, with the folder's row in
the cache, as the sweep left it, and syncs the folder only when they differ. A quiet sweep then
costs the watcher only the ``EXAMINE`` that ``IDLE`` needs: no ``LIST``, and no ``STATUS`` beyond
the sweep's one per folder (D15).

**Flags into the vault's names (#400).** The watcher is often the first to read a flag change in
its folder: one made in webmail, or on Gmail the ``\\Flagged`` that a move into Starred leaves to
the next sync. Once a sync has written a change into the cache, no later sync finds it changed,
so the vault file of the copy is renamed for it then, or the rename is owed until the vault is
free (#420). A caller that hands the watcher ``flags_changed`` is told, after each folder sync,
of the flag changes the sync read, none included, while the watcher still holds the account's
sync lock, as the TUI's sync job renames those a sweep reads before it lets the lock go (D2,
docs/PLAN.md §5.5 step 8a). A folder sync that read none tells it too, since the caller may owe
renames from before, which a sync that finds the vault free makes. The TUI renames the files
with it; this module doesn't know the vault.

**Timing.** An ``IDLE`` is re-issued every :data:`IDLE_SECONDS`, 29 minutes, as RFC 2177 asks,
since a server may log out a client that has been idle for 30. A connection that drops, or can't
be made, is tried again after a wait that doubles from :data:`FIRST_BACKOFF` up to
:data:`MAX_BACKOFF`, and starts over once an ``IDLE`` has ended as it should. A server without
``IDLE``, or Gmail's All Mail hidden from IMAP, ends the watching instead: trying again wouldn't
help.

**A refused login (#112)** doesn't end it, but the watcher never logs in again on its own, since
a server may lock an account that fails to log in again and again. It reports :class:`Refused`
and waits, until a sweep that borrows the connection logs in: then it takes that connection and
watches again. Which logins a sweep tries is the caller's to say, through the ``open_session``
it gives :meth:`AccountWatcher.lend`, as :class:`~mail_archive.core.logins.RefusedLogins`
decides.

**A server that can't check logins just now (#326)**, as it fails the watcher's login with RFC
5530's ``[UNAVAILABLE]``, as when the service it checks passwords with is down, hasn't refused
it, and :class:`~mail_archive.core.logins.RefusedLogins` records nothing of it. The watcher
reports :class:`LoginsDown`, and logs in again on its own, after a wait that doubles from
:data:`UNAVAILABLE_BACKOFF`, half a minute, up to :data:`MAX_BACKOFF`. It is the wait that a
dropped connection's failures double, so a failure of either kind in a row doubles it, and an
``IDLE`` that ends as it should starts it over. A sweep's login that works meanwhile lends the
watcher its connection, as after a refusal; a try that the server refuses reports
:class:`Refused`, one that can't reach the server :class:`Offline`, and one whose password can't
be had :class:`NoPassword`, each followed by its own wait, as ever.

**A password that can't be had (#126)**, as when the keychain has none for the account, or its
``password_cmd`` fails, doesn't end it either. The watcher reports :class:`NoPassword` and waits
the same way, reading the password no more on its own, since the sweeps read it anyway (one
begun within half a minute of a read that failed answers from that read instead, as
:class:`~mail_archive.core.logins.RefusedLogins` keeps it, #236): the first sweep whose login
works lends it the connection. So does another login of the account that the caller tells the
watcher has worked, with :meth:`AccountWatcher.login_worked`, from that login's thread, as the
TUI does of the reader's and an archive's, which keep their own sessions (D6): the watcher then
logs in on its own, as it would after a dropped connection, rather than wait for the next sweep
(#221). Only a login that works after the watcher's own last began ends the wait. Where
passwords come from isn't core's to know, so the errors that say one can't be had are the
caller's to name, as ``no_password``.

**Locking.** The watcher's folder sync holds the account's sync lock
(:func:`~mail_archive.core.sync.account_lock`) until ``flags_changed`` has been told what it
read, and yields to any other sync that holds it, in this process or another: it tries again
:data:`RETRY_SECONDS` later, in ``IDLE`` meanwhile. A sweep that borrows the connection takes
the lock once it has the connection, so neither waits on the other while holding what the
other needs.

**Only copy.** A folder sync that finds mail gone leaves the account dirty, so "only copy"
isn't shown until the next complete sweep (D9, invariant 3). Its event says so
(:attr:`FolderSynced.sweep_wanted`), for the caller to sweep soon.

**Read-only.** Everything goes through the read-only session (D9, invariant 7), whose wire guard
allows ``IDLE`` and the ``DONE`` that ends it. A session that can write, should an opener return
one, for the watcher or for a sweep that borrows its connection, is refused before it is used
(:func:`~mail_archive.core.imap.refuse_writable`): it is closed, the caller gets the
``TypeError``, and the watching ends, saying why.

**Stopping.** :meth:`AccountWatcher.stop` ends an ``IDLE`` within a second, closing the
connection. A login of the watcher's own that waits for its account's turn behind another login
(:class:`~mail_archive.core.logins.RefusedLogins`, #156) stops waiting at once, and one whose turn
has come isn't sent, through the :class:`~mail_archive.core.logins.LoginStop` that the caller
hands both the watcher, as ``login_stop``, and the logins its ``open_session`` makes (#239). A
login already sent goes on until the server answers it, or it times out.

Typical usage example, on a thread of the caller's:

    watcher = AccountWatcher(account.id, partial(open_session, account), data_dir, report)
    worker = threading.Thread(target=watcher.run)
    worker.start()
    with watcher.lend() as session:  # A sweep, on another thread.
        sync_account(session, cache, account.id)
    watcher.stop()
"""

import logging
import sqlite3
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from mail_archive.core.db import CACHE, CACHE_FILE
from mail_archive.core.db import connect as connect_database
from mail_archive.core.imap import (
    ImapCommandError,
    ImapConnectionError,
    ImapError,
    ImapLoginError,
    ImapSession,
    refuse_writable,
)
from mail_archive.core.logins import LoginStop, for_now
from mail_archive.core.models import SelectInfo
from mail_archive.core.sync import (
    LOCK_DIR,
    AccountResult,
    SyncAlreadyRunning,
    account_lock,
    sync_account,
)
from mail_archive.core.text import safe_line

#: How long one ``IDLE`` lasts before it is re-issued, in seconds: 29 minutes (RFC 2177).
IDLE_SECONDS = 29 * 60.0

#: How soon a folder sync that another sync's lock kept out tries again, in seconds.
RETRY_SECONDS = 10.0

#: The first wait before reconnecting, in seconds; each failure in a row doubles it.
FIRST_BACKOFF = 1.0

#: The longest wait before reconnecting, in seconds.
MAX_BACKOFF = 300.0

#: The first wait before the watcher logs in again after its server failed its login only for
#: now, with RFC 5530's ``[UNAVAILABLE]``, in seconds (#326); each failure in a row doubles it,
#: up to :data:`MAX_BACKOFF`. Half a minute, not a dropped connection's second: a server whose
#: check of logins is down is seldom back within a second, a provider may count each failed
#: login against the account, and each try reads the password, which a ``password_cmd`` may
#: prompt for.
UNAVAILABLE_BACKOFF = 30.0

#: One message whose flags a folder sync changed, as sync's ``flags_changed`` tells it
#: (:data:`~mail_archive.core.sync.FlagsChanged`): the folder as the server lists it, its
#: UIDVALIDITY, the message's UID, and its flags now.
type FlagChange = tuple[str, int, int, frozenset[str]]

#: Told by a watcher of the flag changes each of its folder syncs read, in the order sync told
#: them, none included, with the account's sync lock still held (#400, #420).
type FlagChanges = Callable[[Sequence[FlagChange]], object]

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Watching:
    """The watcher is in ``IDLE``: new mail in its folder is synced as it arrives.

    Attributes:
        account: The account id.
        folder: The folder it watches, as the server names it. Untrusted text (D20).
    """

    account: str
    folder: str


@dataclass(frozen=True, slots=True)
class Offline:
    """The connection dropped, or couldn't be made; the watcher tries again after a wait.

    Attributes:
        account: The account id.
        reason: Why. Untrusted text, since it can quote the server.
        retry_in: Seconds until it tries again.
    """

    account: str
    reason: str
    retry_in: float


@dataclass(frozen=True, slots=True)
class Refused:
    """The server refused the login, now or before: the watcher waits, logging in no more on
    its own, until a sweep that borrows the connection logs in (#112). A login that the server
    fails only for now isn't refused: that is :class:`LoginsDown` (#326).

    Attributes:
        account: The account id.
        reason: Why. Untrusted text, since it can quote the server.
    """

    account: str
    reason: str


@dataclass(frozen=True, slots=True)
class LoginsDown:
    """The server failed the watcher's login only for now, with RFC 5530's ``[UNAVAILABLE]``, as
    when its check of logins is down: that isn't a refusal, so the watcher logs in again on its
    own after a wait, unless a sweep's login that works lends it a connection first (#326).

    Attributes:
        account: The account id.
        reason: What the server said, from its ``[UNAVAILABLE]`` on. Untrusted text (D20).
        retry_in: Seconds until it logs in again.
    """

    account: str
    reason: str
    retry_in: float


@dataclass(frozen=True, slots=True)
class NoPassword:
    """The account's password can't be had, as when the keychain has none for it, or its
    ``password_cmd`` fails: the watcher waits, reading it no more on its own, until a sweep that
    borrows the connection logs in (#126), or another login of the account works (#221).

    Attributes:
        account: The account id.
        reason: Why, as reading the password said. Untrusted text.
    """

    account: str
    reason: str


@dataclass(frozen=True, slots=True)
class FolderSynced:
    """The watcher synced the folder it watches.

    Attributes:
        account: The account id.
        result: What the sync did.
        sweep_wanted: Whether it found mail gone, so that only a sweep of the account can tell
            again what is only in the vault (D9, invariant 3).
    """

    account: str
    result: AccountResult
    sweep_wanted: bool


@dataclass(frozen=True, slots=True)
class Ended:
    """The watcher has stopped: as asked, or because watching can't go on.

    Attributes:
        account: The account id.
        reason: Why it can't go on, such as a server without ``IDLE``; None when it was asked
            to stop.
            Untrusted text.
    """

    account: str
    reason: str | None


#: What a watcher reports.
type LiveEvent = Watching | Offline | Refused | LoginsDown | NoPassword | FolderSynced | Ended


class _Stopping(Exception):
    """The watcher was asked to stop."""


class _CantWatch(Exception):
    """Watching can't go on, for the reason the message gives."""


class AccountWatcher:
    """One account's background connection: in ``IDLE`` while no sweep borrows it.

    :meth:`run` is the body of the watcher's own thread; :meth:`lend`, :meth:`login_worked` and
    :meth:`stop` may be called from any other thread. Every event goes to ``report``, and each
    folder sync's flag changes to ``flags_changed`` (#400), on the watcher's thread.

    Attributes:
        account: The account id.
    """

    def __init__(
        self,
        account: str,
        open_session: Callable[[], ImapSession],
        data_dir: Path,
        report: Callable[[LiveEvent], object],
        *,
        no_password: tuple[type[Exception], ...] = (),
        login_stop: LoginStop | None = None,
        flags_changed: FlagChanges | None = None,
        idle_seconds: float = IDLE_SECONDS,
        retry_seconds: float = RETRY_SECONDS,
        first_backoff: float = FIRST_BACKOFF,
        unavailable_backoff: float = UNAVAILABLE_BACKOFF,
        max_backoff: float = MAX_BACKOFF,
    ) -> None:
        """Describe a watcher, which hasn't started.

        Args:
            account: The account id.
            open_session: Logs in to the account's server, read-only. It raises
                ``ImapError`` when it can't, one of ``no_password`` when the account's
                password can't be had, and may raise others. A session it returns that can
                write is closed unused, and ends the watching.
            data_dir: The app data dir, which holds ``cache.db`` and the lock files.
            report: Told each event.
            no_password: What ``open_session`` raises when the account's password can't be
                had, as the TUI's ``CredentialError``, which core doesn't import: after one,
                the watcher waits for a sweep's login, as after a refused one (#126), or for
                :meth:`login_worked` (#221). Any other error but ``ImapError`` ends the
                watching.
            login_stop: Set as the watcher is asked to stop, on :meth:`stop`'s thread: the
                stop that the caller hands the logins ``open_session`` makes, as
                :meth:`~mail_archive.core.logins.RefusedLogins.log_in` takes it, so that one
                waiting for its account's turn stops waiting at once, and one not yet sent
                isn't (#239). None for an ``open_session`` that heeds none.
            flags_changed: Told, on the watcher's thread, of the flag changes each folder sync
                read, once the sync has ended, while the watcher still holds the account's sync
                lock and before it reports :class:`FolderSynced` (#400): each message whose
                flags the sync changed, in the order sync told them. A sync that changed none
                tells it so, with none, since the caller may owe renames from before (#420).
                The TUI renames their vault files with it, as its sync job renames those a
                sweep reads (D2). Like every argument here, it must reach no write to a server
                (D9, invariant 7). An error it raises is the folder sync's, so one that isn't a
                server's ends the watching, saying why. None asks sync for nothing, which costs
                nothing.
            idle_seconds: How long one ``IDLE`` lasts.
            retry_seconds: How soon a folder sync that a lock kept out tries again.
            first_backoff: The first wait before reconnecting.
            unavailable_backoff: The first wait before logging in again after the server failed
                the login only for now (#326).
            max_backoff: The longest wait before reconnecting, or logging in again.
        """
        self.account = account
        self._open_session = open_session
        self._no_password = no_password
        self._login_stop = login_stop
        self._flags_changed = flags_changed
        self._cache_path = data_dir / CACHE_FILE
        self._lock_dir = data_dir / LOCK_DIR
        self._report = report
        self._idle_seconds = idle_seconds
        self._retry_seconds = retry_seconds
        self._first_backoff = first_backoff
        self._unavailable_backoff = unavailable_backoff
        self._max_backoff = max_backoff
        # Who may use the session, and whether a sweep waits for it, under the condition's lock.
        self._condition = threading.Condition()
        self._session: ImapSession | None = None
        self._held = False
        self._waiting = 0
        self._lent = False  # Whether a sweep has had the connection since the watcher had it.
        # Whether a login of the account has worked, whoever made it, since the watcher's own
        # last began: it ends a wait for the password (#221).
        self._worked = False
        self._stopping = False
        # Why watching can't go on, once a login on any thread returned a session that can
        # write: the watcher's thread then ends, saying so.
        self._cant_watch: str | None = None
        # Whether the watcher will take the connection back after a sweep: true until it ends.
        self._running = True
        self._watching = False  # Whether it last reported Watching.

    # --- Any thread ------------------------------------------------------------------------

    def stop(self) -> None:
        """Ask the watcher to stop, and close the background connection, from any thread.

        An ``IDLE`` ends within a second, without a ``DONE``; a login of the watcher's own that
        waits for its account's turn stops waiting at once, through ``login_stop``, and one not
        yet sent isn't (#239). The thread then reports :class:`Ended`.
        """
        with self._condition:
            self._stopping = True
            session = self._session
            self._condition.notify_all()
        if self._login_stop is not None:
            self._login_stop.set()
        if session is not None:
            session.abort()

    def login_worked(self) -> None:
        """Note that a login of the account worked, whoever made it, from any thread (#221).

        A watcher that waits for its password, as it can't be had (``no_password``), then logs
        in on its own, rather than wait for a sweep's login: as the reader's login, or an
        archive's, keeps its session, and the next sweep may be minutes away. Nothing else
        changes: a watcher that has a connection keeps it, one that waits after a refused login
        waits on, and one that waits to reconnect, or to log in again after its server couldn't
        check logins (#326), waits its time out. Only a login that worked after the watcher's
        own last began counts, so one from before can't end the wait that a failure of its own
        login starts.
        """
        with self._condition:
            self._worked = True
            self._condition.notify_all()

    @contextmanager
    def lend(self, open_session: Callable[[], ImapSession] | None = None) -> Iterator[ImapSession]:
        """Lend the background connection to a sweep, with the account's sync lock held.

        It waits for the watcher to end its ``IDLE``, or its folder sync, then takes the lock,
        and opens a connection if there is none, as when the last one dropped, or the server
        refused the watcher's login. Once the block ends, the watcher takes the connection
        back; if it has ended, the connection is closed.

        Args:
            open_session: How this sweep logs in, if it must; by default as the watcher does.

        Yields:
            The session, which only the block may use.

        Raises:
            SyncAlreadyRunning: If another sync holds the account's lock.
            ImapConnectionError: If the watcher is stopping, or a connection can't be made.
            TypeError: If the session opened can write. It was closed unused, and the watching
                ends.
            Exception: Whatever opening a session raises.
        """
        with self._condition:
            self._waiting += 1
            try:
                while self._held and not self._stopping:
                    self._condition.wait()
            finally:
                self._waiting -= 1
            if self._stopping:
                raise ImapConnectionError("live updates are stopping")
            self._held = True
            self._lent = True
            session = self._session
        try:
            with account_lock(self._lock_dir, self.account):
                if session is None:
                    session = self._connect(open_session)
                yield session
        finally:
            with self._condition:
                keep = self._running and not self._stopping
                self._session = session if keep else None
                self._held = False
                self._condition.notify_all()
            if session is not None and not keep:
                _close(session)

    # --- The watcher's thread --------------------------------------------------------------

    def run(self) -> None:
        """Watch until stopped, or until watching can't go on: the watcher thread's body.

        It never raises: what stops it is reported as :class:`Ended`.
        """
        reason: str | None = None
        try:
            with closing(connect_database(self._cache_path, CACHE)) as cache:
                self._watch(cache)
        except _Stopping:
            pass
        except (_CantWatch, ImapError) as error:
            reason = str(error)
            logger.warning("watching %s stopped: %s", self.account, safe_line(reason))
        except Exception as error:  # Reported, never raised: the thread has no one to tell.
            # Only the kind in the log: what it says could quote mail (D16).
            logger.warning("watching %s stopped: %s", self.account, type(error).__name__)
            reason = str(error) or type(error).__name__
        finally:
            with self._condition:
                self._running = False
                session = None if self._held else self._session
                if session is not None:
                    self._session = None
            if session is not None:
                _close(session)
        self._report(Ended(self.account, reason))

    def _watch(self, cache: sqlite3.Connection) -> None:
        """Watch the account's folder, reconnecting after drops, and logging in again after a
        login the server failed only for now (#326), until stopped.

        Args:
            cache: The watcher's own connection to the cache.

        Raises:
            _Stopping: When asked to stop.
            _CantWatch: If the server can't be watched.
        """
        backoff = 0.0
        due = True  # Sync the folder first: mail may have come while nothing watched it.
        after_sweep = False  # Whether a sweep has had the connection since the last EXAMINE.
        folder: str | None = None
        while True:
            session, lent = self._take()
            after_sweep = after_sweep or lent
            wait: float | None = backoff  # Before connecting again; None until a sweep has.
            password = False  # Whether it waits for its password, as any login that works ends.
            try:
                if session is None:
                    session = self._connect()
                    folder = None
                if folder is None:
                    folder = _folder_to_watch(session)
                if self._wanted():
                    continue
                opened = session.examine(folder)
                if after_sweep:
                    # Mail that came after the sweep's STATUS of the folder, and before this
                    # EXAMINE, is in the folder as opened, which IDLE never reports; the
                    # EXAMINE's counters show it, against what the sweep left in the cache.
                    due = due or not _matches_cache(cache, self.account, folder, opened)
                    after_sweep = False
                if due and not self._wanted():
                    due = not self._sync(session, cache, folder)
                if self._wanted():
                    continue
                if not self._watching:
                    self._watching = True
                    self._report(Watching(self.account, folder))
                seconds = self._retry_seconds if due else self._idle_seconds
                changed = session.idle(seconds, interrupt=self._wanted)
                backoff = 0.0
                due = due or changed
            except ImapLoginError as error:
                if self._stopping:
                    raise _Stopping from None
                self._watching = False
                reason = str(error)
                said = for_now(reason)  # As RefusedLogins tells it apart, recording nothing.
                if said is None:
                    # Refused, now or before. Logging in again from here could lock the account,
                    # so the watcher waits for a sweep's login, whose connection it then takes.
                    wait = None
                    logger.info(
                        "watching %s waits for a login: %s", self.account, safe_line(reason)
                    )
                    self._report(Refused(self.account, reason))
                else:
                    # Not refused: the server can't check logins just now (RFC 5530). The
                    # watcher logs in again on its own, after a wait that each failure in a row
                    # doubles, unless a sweep's login that works lends it a connection first.
                    backoff = wait = min(
                        max(backoff * 2, self._unavailable_backoff), self._max_backoff
                    )
                    logger.info(
                        "watching %s: the server can't check logins just now; it logs in again "
                        "in %gs: %s",
                        self.account,
                        wait,
                        safe_line(said),
                    )
                    self._report(LoginsDown(self.account, said, wait))
            except self._no_password as error:
                # The password can't be had (#126). Each sweep reads it anyway, so the watcher
                # reads it no more, and waits for a sweep's login, whose connection it then takes,
                # or for another login of the account to work, then logs in itself (#221).
                if self._stopping:
                    raise _Stopping from None
                wait, password = None, True
                self._watching = False
                # Only the kind in the log, as run() logs an error it doesn't know (D16).
                kind = type(error).__name__
                logger.info(
                    "watching %s waits for a login, without a password: %s", self.account, kind
                )
                self._report(NoPassword(self.account, str(error) or kind))
            except (ImapConnectionError, ImapCommandError) as error:
                # Gone, timed out, or a refused EXAMINE or IDLE: start over on a new connection.
                if self._stopping:
                    raise _Stopping from None
                _close(session)
                session = None
                backoff = wait = min(max(backoff * 2, self._first_backoff), self._max_backoff)
                due = True
                self._watching = False
                logger.info("watching %s: %s", self.account, safe_line(str(error)))
                self._report(Offline(self.account, str(error), backoff))
            finally:
                self._give_back(session)
            if session is None:
                self._pause(wait, password=password)

    def _take(self) -> tuple[ImapSession | None, bool]:
        """Take the connection, once no sweep holds it or waits for it.

        Returns:
            The session, or None when there is none, and whether a sweep has had it since the
            watcher last did. With none, the watcher logs in on its own next, so the logins
            that worked before are forgotten: only one after it ends the wait for the password
            that a failure of it starts (#221).

        Raises:
            _Stopping: When asked to stop.
            _CantWatch: If a sweep's login returned a session that can write.
        """
        with self._condition:
            while not self._stopping and (self._held or self._waiting):
                self._condition.wait()
            if self._stopping:
                raise _Stopping
            if self._cant_watch is not None:
                raise _CantWatch(self._cant_watch)
            self._held = True
            lent, self._lent = self._lent, False
            if self._session is None:
                self._worked = False
            return self._session, lent

    def _give_back(self, session: ImapSession | None) -> None:
        """Let a waiting sweep have the connection.

        Args:
            session: The session, or None if it was closed.
        """
        with self._condition:
            self._session = session
            self._held = False
            self._condition.notify_all()

    def _wanted(self) -> bool:
        """Whether a sweep waits for the connection, or the watcher should stop.

        Returns:
            True if the watcher should let go of the connection now.
        """
        return self._stopping or self._waiting > 0

    def _pause(self, seconds: float | None, *, password: bool = False) -> None:
        """Wait before reconnecting, or logging in again (#326), unless stopped, or a sweep opened
        a connection meanwhile, or its login ended the watching; or, while the watcher waits for
        its password, until a login of the account works, whoever makes it (#221).

        Args:
            seconds: How long; None to wait until one of those.
            password: Whether the watcher waits for its password, which it can't have.
        """
        with self._condition:
            self._condition.wait_for(
                lambda: (
                    self._stopping
                    or self._cant_watch is not None
                    or (self._session is not None and not self._held)
                    or (password and self._worked)
                ),
                timeout=seconds,
            )
            # Its own login is next, unless a sweep has a connection for it, or holds one, or the
            # watching is over.
            again = password and self._worked and self._session is None
            again = again and not (self._stopping or self._held) and self._cant_watch is None
        if again:
            logger.info("a login of %s worked, so watching it logs in again", self.account)

    def _connect(self, open_session: Callable[[], ImapSession] | None = None) -> ImapSession:
        """Open a connection, for this watcher or a sweep that borrows it.

        A session that can write is refused before it is used or kept (D9, invariants 1 and
        7): it is closed, and the watching ends, whichever thread logged in.

        Args:
            open_session: How to log in; by default as the watcher does.

        Returns:
            The session, which :meth:`stop` can now abort.

        Raises:
            TypeError: If the session can write.
            ImapError: If the server can't be reached or refuses the login.
            Exception: Whatever else opening a session raises.
        """
        session = (open_session or self._open_session)()
        try:
            refuse_writable(session, "watching for new mail")
        except TypeError as error:
            with self._condition:  # Set first, so the watcher ends even if the close fails.
                self._cant_watch = str(error)
                self._condition.notify_all()
            _close(session)
            raise
        with self._condition:
            stopping = self._stopping
            if not stopping:
                self._session = session
        if stopping:
            _close(session)
            raise ImapConnectionError("live updates are stopping")
        return session

    def _sync(self, session: ImapSession, cache: sqlite3.Connection, folder: str) -> bool:
        """Sync the watched folder, unless another sync holds the account's lock; and, still
        holding it, tell ``flags_changed`` of the flag changes the sync read, none included
        (#400, #420).

        Args:
            session: The session.
            cache: The cache.
            folder: The folder.

        Returns:
            True if it synced; False if another sync held the lock, so it is still due.
        """
        changes: list[FlagChange] = []
        # Asked for only by a caller that wants them: sync then reads each batch's rows again.
        noted = None if self._flags_changed is None else partial(_note, changes)
        try:
            with account_lock(self._lock_dir, self.account):
                result = sync_account(
                    session, cache, self.account, folder=folder, flags_changed=noted
                )
                if self._flags_changed is not None:
                    # Before the lock goes, as the sync job renames (#400); with no changes too,
                    # so that the renames a busy vault left owed are made once it is free (#420).
                    self._flags_changed(changes)
        except SyncAlreadyRunning:
            logger.info("another sync of %s is running; watching yields to it", self.account)
            return False
        wanted = any(one.removed for one in result.folders)
        self._report(FolderSynced(self.account, result, wanted))
        return True


def _note(
    changes: list[FlagChange], folder: str, uidvalidity: int, uid: int, flags: frozenset[str]
) -> None:
    """Note a flag change a folder sync made, for ``flags_changed`` once the sync has ended.

    Args:
        changes: Where to note it.
        folder: The folder, as the server lists it.
        uidvalidity: Its UIDVALIDITY.
        uid: The message's UID there.
        flags: Its flags now.
    """
    changes.append((folder, uidvalidity, uid, flags))


def _folder_to_watch(session: ImapSession) -> str:
    """Pick the folder new mail arrives in: INBOX, or All Mail on Gmail (D2).

    Args:
        session: The session.

    Returns:
        The folder's name.

    Raises:
        _CantWatch: If the server doesn't offer IDLE, or Gmail doesn't show All Mail.
    """
    capabilities = session.capabilities()
    if "IDLE" not in capabilities:
        raise _CantWatch("the server doesn't offer IDLE, so new mail shows at each sync instead")
    if "X-GM-EXT-1" not in capabilities:
        return "INBOX"
    for folder in session.list_folders():
        if folder.selectable and folder.special_use == "\\All":
            return folder.name
    raise _CantWatch(
        "Gmail's All Mail isn't shown over IMAP; turn on 'Show in IMAP' for it in Gmail's "
        "settings, under Labels"
    )


def _matches_cache(
    cache: sqlite3.Connection, account: str, folder: str, opened: SelectInfo
) -> bool:
    """Whether a folder, as ``EXAMINE`` just opened it, holds what the cache has for it.

    The folder's row holds what its last complete sync found (:mod:`mail_archive.core.sync`):
    the UIDVALIDITY of its rows, UIDNEXT and HIGHESTMODSEQ from the ``STATUS`` that began it,
    and how many of its messages are present. When the ``EXAMINE`` reports the same, no mail
    has arrived or left since, nor, with CONDSTORE, have flags changed, as a sync's own
    ``STATUS`` would find. A HIGHESTMODSEQ of 0, or none, means the folder keeps no mod-sequences,
    or the server lacks CONDSTORE; then neither command can see a flag change. A HIGHESTMODSEQ
    on one side only, as from a server whose ``EXAMINE`` leaves it out, is a difference.

    Args:
        cache: The watcher's connection to the cache.
        account: The account id.
        folder: The folder's name.
        opened: What the ``EXAMINE`` reported.

    Returns:
        True if every counter matches; False if one differs, the ``EXAMINE`` left UIDNEXT out,
        or the cache holds none for the folder, as before its first complete sync.
    """
    row = cache.execute(
        "SELECT uidvalidity, uidnext, messages, highest_modseq FROM folders "
        "WHERE account = ? AND name = ?",
        (account, folder),
    ).fetchone()
    if row is None or opened.uidnext is None:
        return False
    uidvalidity, uidnext, messages, highest_modseq = row
    # A NULL counter, as after a UIDVALIDITY change, never matches what EXAMINE reports.
    examined = (opened.uidvalidity, opened.uidnext, opened.exists, opened.highest_modseq or None)
    return examined == (uidvalidity, uidnext, messages, highest_modseq or None)


def _close(session: ImapSession | None) -> None:
    """Log a session out, ignoring any error: it is over either way.

    Args:
        session: The session, or None.
    """
    if session is None:
        return
    try:
        session.logout()
    except ImapError as error:
        logger.debug("logging out failed: %s", safe_line(str(error)))
