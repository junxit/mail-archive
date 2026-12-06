"""Refused logins (#112): an account whose login a server refused isn't logged in to again on its
own with the same password, since a server may lock an account that fails again and again.

docs/PLAN.md §5.5 (step 9) describes the design.

**Logging in.** :meth:`RefusedLogins.log_in` reads the account's password, then logs in with it,
unless the server refused that same password before: then it raises :class:`LoginRefused`
without logging in, unless it is asked to try ``again``, as ``ctrl+r`` does. Reading the
password, from the keychain or a ``password_cmd``, logs in to nothing, so telling that it has
changed costs no login. A login the server refuses is recorded; one that works ends the
account's refusal. A failure that the server says is only for now, with RFC 5530's
``[UNAVAILABLE]``, as when its check of logins is down, hasn't refused the password: it is
raised as it is, and nothing is recorded, so the next login tries again.

**A login mail-archive can't send (#153)**, as the server offers no way to send it, such as no
``AUTH=PLAIN`` for a password outside ASCII
(:class:`~mail_archive.core.imap.ImapLoginNotOffered`), sends nothing, so the server refused
nothing. It is recorded as a refusal all the same, so that the logins that don't try ``again``
pass the account over, and ``again`` tries it, since a server's configuration can change. Its
report, and :meth:`RefusedLogins.needs` while it stands, say what the server would have to
offer, so that the TUI can say the server's configuration is in the way, not a wrong password.
A login whose username or password holds a character that mail-archive can't send, such as a
control character or a NUL (:class:`~mail_archive.core.imap.ImapLoginUnsendable`, #271), sends
nothing either, and is recorded and passed over the same way; but it names nothing for the
server to offer, since a changed password mends it, as it mends a refusal by the server.
:meth:`RefusedLogins.unsent` says, while a refusal stands, whether it is one of these two,
mail-archive's own; and a login passed over after one says :data:`UNSENT_BEFORE`, in the log
too, not that the server refused it (:data:`REFUSED_BEFORE`).

**One login in flight (#156).** Of an account's logins, one at a time goes to its server. One
that begins while another is on its way waits, on its own thread, for that one's answer. If the
server refused the same password, it takes the refusal for its own, even when asked to try
``again``, since the refusal came after it began: it raises the same :class:`LoginRefused`
without logging in, and only the login that was refused reports it. Otherwise it logs in, with a
session of its own. So a wrong password goes to the server once, however many logins of the
account begin at the same moment, as the TUI's reader and an account's watcher do as the app
starts. Three things are never part of the wait:

- reading the password, which each login does before it waits, so that a keychain prompt nobody
  answers holds up only the login that asked for it;
- this module's lock, which the wait lets go of, so that asking whether an account is refused,
  as the TUI's status bar does on its UI thread, never waits for a login;
- reading mail: the turn ends as the login does.

A login waits at most :attr:`RefusedLogins.wait` seconds, a login's own timeout: then it raises
:class:`~mail_archive.core.imap.ImapConnectionError`, as a server that doesn't answer does, and
isn't sent.

**A stopped login (#239).** A login given a :class:`LoginStop` sends nothing once the stop is
set, from any thread: one waiting for its account's turn stops waiting at once, as the stop
tells the condition it waits on, and one whose turn has come, or that hasn't begun, isn't sent
either; one that hasn't begun doesn't read the password. It raises
:class:`~mail_archive.core.imap.ImapConnectionError`, and nothing is recorded: no server
answered it. An account's watcher has its own logins given one, which it sets as it is asked
to stop, so that its thread, which the app's end waits for, waits for no other login's answer.
The other logins wait as before, and a login already sent goes on until its answer.

**A login that doesn't wait (#320).** A login asked not to wait for its account's turn
(``waits=False``), as the TUI's writes and archive make theirs under the vault's lock, raises
:class:`LoginInFlight` at once while another login of the account is on its way: it has sent
nothing, and nothing is recorded, so that its caller can let the lock go and wait for that
login's answer without it, as :meth:`RefusedLogins.refuses` waits. It has read the password, as
every login does before it looks at the turn. Every other login waits as before.

**Asking first.** :meth:`RefusedLogins.refuses` says whether :meth:`RefusedLogins.log_in` would
raise without logging in, for work that writes before it connects, such as the TUI's archive
(#151). It reads the password only where an account's refusal is recorded, and tells no server
anything either way. It first waits, on the caller's thread, for the answer to a login of the
account on its way, as long as a login waits for its turn at most, so that a refusal which that
login brings stops the work before it writes too (#239). That login read the password before
the question was asked, as every login reads it before it waits; so once a login of the account
is refused after the question was asked, by the server or by mail-archive (#153, #271), the
question reads the password itself, once, and answers from that read, as a login begun as it
was asked would answer from its own: a password changed meanwhile, as in the keychain, goes
ahead (#346). A login answered otherwise, taken, failed only for now or not reaching the
server, and one not sent, as one stopped, bring no such read.

**One read while refused (#152).** A read that finds an account's password to be the one its
server refused stands for :attr:`RefusedLogins.reread_after` seconds: until then, a login that
doesn't try ``again``, and :meth:`RefusedLogins.refuses`, answer from what is recorded without
reading the password, so that a burst of logins, as the TUI's reader makes opening a
conversation's messages one after another, reads it once, not once each. Each read that finds
the refused password again starts the wait over; one that finds another ends it, so the next
login reads again too. What reads it before the wait is over:

- a login that tries ``again``, as ``ctrl+r``'s sweep does, which always reads, and tries;
- :meth:`RefusedLogins.refuses`, once a login of the account is refused after it was asked, as
  the one on its way that it waited for may be, which read the password before it (#346);
- :meth:`RefusedLogins.forget_reads`, which the TUI calls as it reads its config again, as an
  account added, or added again, has it do: either can change where a password comes from; and
  as ``ctrl+r`` starts its sync, whose sweep can borrow a watcher's connection without logging
  in, and so read nothing (#236).

So a password changed outside the app is tried by the first login once the wait is over, with
no login in between. The time is on :attr:`RefusedLogins.clock`, the process's monotonic clock,
which a test can set.

**One read while it can't be read (#236).** A read that raises one of the errors that say a
password can't be had, which the caller names as ``no_password``, as the TUI names its
``CredentialError`` for a keychain with no password for the account, or a ``password_cmd`` that
fails or times out, stands for :attr:`RefusedLogins.reread_after` seconds too, refused or not:
until then, a login that doesn't try ``again``, and :meth:`RefusedLogins.refuses` where it would
read, raise an error of the same kind with the same words, without reading. So a burst of
logins runs a failing ``password_cmd`` once, not once each, and whatever tells a missing
password apart by its kind, as a watcher does (#126), still does. Each read that fails starts
the wait over. The same three things read sooner: a login that tries ``again``,
:meth:`RefusedLogins.forget_reads`, and the wait running out. The last read is the one that
answers: one that works ends the wait, and so does one that finds the refused password, which
starts its own (#152), as a read that fails ends that one's. A read that raises anything else
is kept nowhere, as before. Whether the last read raised so, :meth:`RefusedLogins.last_read_failed`
says from what is kept, reading nothing: the TUI asks before its reader opens again what such
a read kept from opening, which it opens only once a read has worked since, or the reads were
forgotten (#266).

**What is kept (D16).** For each account whose login was refused, a digest of the password
refused, and nothing else of it: HMAC-SHA256, keyed with random bytes that each
:class:`RefusedLogins` makes for itself, in memory. Neither the key nor a digest is written to
disk or the log, or shown in a repr, and digests are compared with
:func:`hmac.compare_digest`. The password itself is held only for the call that reads it. Of
each account's logins, the one on its way to the server and the last one answered are kept too,
each as whether it was sent and what the server said if it refused it: no password and no
digest. Whether a refusal that stands is mail-archive's own is kept as the account's id alone
(#271), which says no more of the password than the refusal's own words, the IMAP adapter's,
say. While a refusal stands, the moment of the last read that found its password is kept
too, as a number on the clock, and shown nowhere: not in a repr, the log, or the frames that a
traceback keeps. Of a read that raised one of ``no_password``, only what raising it again needs
is kept, while it stands: the error's class, its words (``str()`` of it), and the moment, shown
nowhere as the other is. Not the error, its traceback, or a frame of the read, which could hold
what the read had got before it failed. A :class:`LoginStop` holds whether it is set and, while
a login given it waits for its turn, the condition it waits on: no password and no digest.

Typical usage example, on a worker thread:

    def open_session(password: str) -> ImapSession:
        try:
            return backends.open_session(account, password=password)
        finally:
            del password  # Out of the frame that a failed login's traceback keeps.

    refused = RefusedLogins(report, no_password=(CredentialError,))
    session = refused.log_in(account.id, partial(backends.read_password, account), open_session)
"""

import hmac
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass

from mail_archive.core.imap import (
    ImapConnectionError,
    ImapLoginError,
    ImapLoginNotOffered,
    ImapLoginUnsendable,
    ImapSession,
)
from mail_archive.core.text import safe_line

#: How many random bytes key each run's digests.
KEY_BYTES = 32

#: How long a login waits, at most, for the answer to another of its account's logins, in
#: seconds (#156): as long as a login waits for its server, the IMAP adapter's
#: ``DEFAULT_TIMEOUT``, so that one that hangs holds the other up no longer than its own would.
LOGIN_WAIT = 30.0

#: How long a read that finds a refused account's password stands for it, in seconds (#152):
#: until then, logins that don't try ``again`` answer from what is recorded, without reading the
#: password. Half a minute: opening a conversation's messages, or a few in a row, reads it once,
#: and a password changed outside the app is tried by the first login once half a minute has
#: passed since the last read; yet each automatic sync, a minute apart at the least
#: (``sync_minutes``), still reads it, unless another login read it in the half-minute before.
REREAD_AFTER = 30.0

#: What a login passed over says: the server refused its password before it began.
REFUSED_BEFORE = "the server refused this password before, so it isn't tried again on its own"

#: What a login passed over says where mail-archive refused the login itself, sending nothing,
#: as the server offers no way to send it (#153), or the username or password holds a character
#: that mail-archive can't send: no server refused it (#271).
UNSENT_BEFORE = "mail-archive couldn't send this login before, so it isn't tried again on its own"

#: What a login says that was stopped before it was sent (#239), as a watcher's is once the
#: watcher is asked to stop.
STOPPED = "the login was stopped before it was sent"

#: RFC 5530's response code for a failure only for now, as when the server's check of logins is
#: down: a login it fails isn't refused. Like IMAP's other atoms, the code ignores case.
UNAVAILABLE = re.compile(r"\[UNAVAILABLE\]", re.IGNORECASE)

logger = logging.getLogger(__name__)


class LoginRefused(ImapLoginError):
    """The server refused an account's login, or mail-archive did, sending nothing of it (#153,
    #271): now; or the same password before, or as another login tried it meanwhile (#156), so
    that this one wasn't tried. The message never holds the password; it can quote the server.

    Attributes:
        tried: Whether the login was tried, and refused now; False when nothing logged in.
    """

    def __init__(self, message: str, *, tried: bool) -> None:
        """Make the error.

        Args:
            message: Why, as the server said, or that it said so before.
            tried: Whether the login was tried now.
        """
        super().__init__(message)
        self.tried = tried


class LoginInFlight(ImapConnectionError):
    """A login asked not to wait for its account's turn (``waits=False``) found another login of
    the account on its way to the server, so it wasn't sent (#320): as a write's or an archive's,
    made under the vault's lock, which then lets the lock go to wait for that login's answer.
    Nothing is recorded, as no server answered it, and the message holds no password. It is a
    connection error, so that one no caller expects is said as a login that wasn't sent."""


@dataclass(frozen=True, slots=True)
class Refusal:
    """A change to the accounts whose login was refused.

    Attributes:
        account: The account id.
        reason: What the server said as it refused the login now, or why mail-archive couldn't
            send it, untrusted text (D20); None once the refusal is over, as a login worked.
        needs: What the server would have to offer for mail-archive to send the login, such as
            ``AUTH=PLAIN``, where it sent none because the server offers no way to (#153): the
            server's configuration is in the way, not a wrong password. None where the server
            refused the login, or the username or password holds a character that no login can
            carry, which a changed password mends; and once the refusal is over.
    """

    account: str
    reason: str | None
    needs: str | None = None


class LoginStop:
    """Stops the logins it is given that haven't been sent, once it is set, from any thread
    (#239), as a watcher stops its own as it is asked to stop: one waiting for its account's
    turn stops waiting at once, and one whose turn has come, or that hasn't begun, isn't sent.
    Each raises :class:`~mail_archive.core.imap.ImapConnectionError` with :data:`STOPPED`. Once
    set, it stays set.

    It holds no password and no digest (D16): whether it is set and, while a login given it
    waits for its turn, the condition it waits on.
    """

    __slots__ = ("_lock", "_set", "_waits")

    def __init__(self) -> None:
        """Make the stop, not set."""
        self._lock = threading.Lock()
        self._set = False
        # The conditions that logins given it wait on for their turn, under the lock: setting
        # it tells each, so that the wait ends at once rather than at its timeout.
        self._waits: list[threading.Condition] = []

    def is_set(self) -> bool:
        """Whether the stop is set.

        Returns:
            True once :meth:`set` has been called.
        """
        with self._lock:
            return self._set

    def set(self) -> None:
        """Set the stop, from any thread: a login given it that waits for its turn stops waiting
        at once. It takes the lock of each condition waited on for a moment only, as a wait lets
        it go."""
        with self._lock:
            self._set = True
            waits = list(self._waits)
        for wait in waits:  # Outside the lock: a wait looks at the stop with its own lock held.
            with wait:
                wait.notify_all()

    @contextmanager
    def _telling(self, wait: threading.Condition) -> Iterator[None]:
        """Have :meth:`set` tell a condition while the block runs, as a login given this waits
        on it for its turn.

        Args:
            wait: The condition.

        Yields:
            Nothing: the block waits.
        """
        with self._lock:
            self._waits.append(wait)
        try:
            yield
        finally:
            with self._lock:
                self._waits.remove(wait)


class _Turn:
    """One login's turn at its account's server: while it lasts, no other login of the account
    goes there (#156). It holds no password and no digest (D16).

    Attributes:
        sent: Whether the login went to the server: one answered by another's refusal didn't.
        refusal: What the server said as it refused the login, untrusted text (D20); None
            unless it did.
    """

    __slots__ = ("refusal", "sent")

    def __init__(self) -> None:
        """Begin a turn, which nothing has been sent in yet."""
        self.sent = False
        self.refusal: str | None = None


@dataclass(frozen=True, slots=True, repr=False)
class _Unread:
    """A read of an account's password that raised one of the errors that say it can't be had,
    as kept for the logins after it (#236): what raising that error again needs, and nothing
    else of it (D16). Its repr is the default one, which shows none of it.

    Attributes:
        kind: The error's class.
        words: What the error said, ``str()`` of it.
        moment: When the read raised it, on :attr:`RefusedLogins.clock`.
    """

    kind: type[Exception]
    words: str
    moment: float


class RefusedLogins:
    """The accounts whose login a server refused, or mail-archive couldn't send (#153, #271), each
    with a keyed digest of the password refused, in memory only; and the turns that let one login
    per account go to its server at a time (#156). Any thread may use it.

    Attributes:
        wait: How long a login waits, at most, for another of its account's to be answered, in
            seconds (:data:`LOGIN_WAIT`).
        reread_after: How long a read that finds a refused account's password stands for it, in
            seconds (:data:`REREAD_AFTER`, #152), and a read that raises one of the errors that
            say a password can't be had (#236).
        clock: Says the time, in seconds, for :attr:`reread_after`: :func:`time.monotonic`.
    """

    __slots__ = (
        "_answered",
        "_digests",
        "_ended",
        "_key",
        "_lock",
        "_needs",
        "_no_password",
        "_read",
        "_report",
        "_turns",
        "_unread",
        "_unsent",
        "clock",
        "reread_after",
        "wait",
    )

    def __init__(
        self,
        report: Callable[[Refusal], object] = lambda change: None,
        *,
        wait: float = LOGIN_WAIT,
        reread_after: float = REREAD_AFTER,
        clock: Callable[[], float] = time.monotonic,
        no_password: tuple[type[Exception], ...] = (),
    ) -> None:
        """Start with none refused, and no login under way.

        Args:
            report: Told each change, on the thread of the login that made it.
            wait: How long a login waits, at most, for another of its account's to be answered.
            reread_after: How long a read that finds a refused account's password stands, and
                one that raises one of ``no_password``.
            clock: Says the time, in seconds.
            no_password: What reading a password raises when it can't be had, as the TUI's
                ``CredentialError``, which core doesn't import: a read that raises one stands
                for the logins after it, which raise one of its kind with its words (#236).
                Each must be made again from its words alone, as ``CredentialError`` is.
        """
        self._key = secrets.token_bytes(KEY_BYTES)
        self._lock = threading.Lock()
        self._digests: dict[str, bytes] = {}
        # What each refused account's server would have to offer, where mail-archive couldn't
        # send the login (#153), under the lock: only while the refusal stands.
        self._needs: dict[str, str] = {}
        # The refused accounts whose refusal is mail-archive's own, which sent nothing of the
        # login: those of _needs, and those whose username or password holds a character that
        # mail-archive can't send (#271). Under the lock, only while the refusal stands.
        self._unsent: set[str] = set()
        # When each refused account's password was last read and found to be the one refused,
        # on the clock, under the lock (#152): only while the refusal stands.
        self._read: dict[str, float] = {}
        self._no_password = no_password
        # Each account's last read that raised one of no_password, under the lock (#236): until
        # a read that works, or another that finds the refused password, or a look once its
        # wait is over, drops it.
        self._unread: dict[str, _Unread] = {}
        self._report = report
        self.wait = wait
        self.reread_after = reread_after
        self.clock = clock
        # Each account's login whose turn it is, and the last one the server answered, under the
        # lock; a turn's end is told through the condition, which lets the lock go as it waits.
        self._turns: dict[str, _Turn] = {}
        self._answered: dict[str, _Turn] = {}
        self._ended = threading.Condition(self._lock)

    def __repr__(self) -> str:
        """Say how many accounts are refused: never the key or a digest."""
        with self._lock:
            return f"<RefusedLogins: {len(self._digests)} refused>"

    def __contains__(self, account: object) -> bool:
        """Whether a server refused an account's login, and no login has worked since.

        Args:
            account: The account id.
        """
        with self._lock:
            return account in self._digests

    def refuses(self, account: str, read_password: Callable[[], str]) -> bool:
        """Whether :meth:`log_in` would raise :class:`LoginRefused` without logging in: the
        server refused the password the account would log in with now.

        Work that writes before it connects asks first, so that a refusal stops it before it
        has written anything: the TUI's archive does (#151). It tells no server anything, and
        reads the password only where the account has a refusal recorded, and no read in the
        last :attr:`reread_after` seconds found it (#152), or raised one of ``no_password``
        (#236), as :meth:`log_in` would answer then; a read logs in to nothing, so a password
        changed since is seen as :meth:`log_in` sees it. While a login of the account is on its
        way to the server, it waits for that login's answer first, on the caller's thread, at
        most :attr:`wait` seconds, as a login waits for its turn, so that a refusal which that
        login brings answers this too (#239).

        That login read the password before this was asked. So once a login of the account is
        refused after this was asked, by the server or by mail-archive (#153, #271), as the one
        it waited for may be, it reads the password itself, once, though the read that found
        the refused one stands, and answers from its own read, as a login begun as this was
        asked would answer from its own: a password changed meanwhile is the one it answers for
        (#346). A read that raised one of ``no_password``, and stands, answers first, as it
        would for that login. A login answered otherwise, taken, failed only for now or not
        reaching the server, and one not sent, as one stopped, have it read no more than before.

        Args:
            account: The account id.
            read_password: Reads the account's password, logging in to nothing.

        Returns:
            True if the refusal recorded for the account is of the password read now; or read
            lately, unless a login of the account was refused after this was asked (#346).

        Raises:
            ImapConnectionError: If a login of the account on its way had no answer within
                :attr:`wait` seconds, as a login waiting for its turn raises then (#239).
            Exception: Whatever reading the password raises, such as a ``CredentialError``;
                or, where it would read while a read that raised one of ``no_password``
                stands, an error of that one's kind with its words, with nothing read (#236).
        """
        begun = self._last_answered(account)  # The last answer before this was asked (#346).
        self._await_answer(account)  # A login on its way may bring a refusal (#239).
        if account not in self:  # No refusal recorded: no password is read at all.
            return False
        self._raise_unread(account)  # Read lately, and it raised: not read again (#236).
        answered = self._last_answered(account)
        if answered is not None and answered is not begun and answered.refusal is not None:
            # Refused after this was asked, by a login that read the password before: so this
            # reads it, as a login begun as this was asked would have read it itself (#346).
            logger.debug(
                "asking whether a login to %s would be refused: one was refused meanwhile, so "
                "the password is read again",
                account,
            )
        elif self._read_lately(account):  # Read lately, and refused: not read again (#152).
            return True
        password = self._read_password(account, read_password)
        digest, read = b"", 0.0
        try:
            read = self.clock()
            digest = self._digest(password)
            return self._refused_before(account, digest, read)
        finally:
            del password, digest, read  # Out of tracebacks that show local variables (D16).

    def log_in[S: ImapSession](
        self,
        account: str,
        read_password: Callable[[], str],
        open_session: Callable[[str], S],
        *,
        again: bool = False,
        stop: LoginStop | None = None,
        waits: bool = True,
    ) -> S:
        """Log in to an account's server, unless it refused the same password before; and only
        once no other login of the account is on its way there (#156).

        It reads the password first, then waits, on the caller's thread, for the turn of the
        account's logins: so a second login begun with the same password waits for the first's
        answer, and takes a refusal for its own, which only the first reports. Unless it tries
        ``again``, it reads nothing while a read in the last :attr:`reread_after` seconds found
        the password refused: it raises at once, as for that password (#152); nor while the
        last read in that time raised one of ``no_password``: it raises an error of that one's
        kind, with its words, at once (#236). Once ``stop`` is set, it sends nothing: its wait
        for the turn ends at once, a turn that has come is given back unused, and a login that
        hasn't begun reads nothing (#239). Without ``waits``, it doesn't wait for the turn at
        all: another login of the account on its way has it raise :class:`LoginInFlight`, having
        sent nothing (#320).

        Args:
            account: The account id.
            read_password: Reads the account's password, logging in to nothing.
            open_session: Logs in with a password, which it deletes from its frame however
                the login ends, as this does, so that no traceback holds it.
            again: Read the password, and log in even with the one the server refused, as
                ``ctrl+r`` does, unless it was refused again since this began, by another login.
            stop: Stops the login, from any thread, unless it has been sent, as a watcher stops
                its own as it is asked to stop (#239); None for a login that nothing stops.
            waits: Wait for the account's turn while another login of the account is on its
                way, as every login does but one made under the vault's lock, as a write's or
                an archive's is: False raises :class:`LoginInFlight` then, so that the caller
                can let the lock go and wait without it (#320).

        Returns:
            The session, of the kind ``open_session`` opens: the TUI's writes log in through
            here too (#238).

        Raises:
            LoginRefused: If the server refuses the login, or mail-archive can't send it as the
                server offers no way to (#153), or as the username or password holds a character
                it can't send (#271); or either refused the same password before, as read now or
                lately, unless ``again``, or as another login tried it since this one began, so
                that this one didn't log in: then in :meth:`passed_over`'s words, or that
                login's.
            ImapLoginError: If the server fails the login only for now (:data:`UNAVAILABLE`),
                which isn't recorded, so the next login tries again.
            LoginInFlight: If it doesn't wait, and another login of the account is on its way,
                so that this one wasn't sent (#320).
            ImapConnectionError: If another login of the account had no answer within
                :attr:`wait` seconds, so that this one wasn't sent; or ``stop`` was set before
                it was sent, with :data:`STOPPED` (#239); or as logging in raises it.
            Exception: Whatever reading the password raises, such as a ``CredentialError``,
                and whatever else logging in does; or, unless ``again``, while a read that
                raised one of ``no_password`` stands, an error of that one's kind with its
                words, with nothing read (#236).
        """
        if _is_set(stop):  # Stopped before it began: nothing is read, and nothing sent (#239).
            raise _stopped(account)
        if not again:
            self._raise_unread(account)  # Nothing is read (#236).
            if self._read_lately(account):  # Nothing is read (#152).
                raise self._pass_over(account, lately=True)
        begun = self._last_answered(account)  # The last answer before this began.
        password = self._read_password(account, read_password)
        digest, read = b"", 0.0
        try:
            read = self.clock()  # The moment of this read, which a refusal's record keeps.
            digest = self._digest(password)
            if self._refused_before(account, digest, read) and not again:
                raise self._pass_over(account)
            turn = self._take_turn(account, stop, waits=waits)
            try:
                answered = self._last_answered(account)
                if (
                    answered is not None
                    and answered is not begun
                    and answered.refusal is not None
                    and self._refused_before(account, digest, read)
                ):
                    # Refused since this began, by a login of the same password: its answer is
                    # this one's too, which it has reported, so that the password goes once. Its
                    # words are that login's, mail-archive's own where it sent nothing (#271).
                    if self.unsent(account):
                        logger.debug(
                            "mail-archive couldn't send %s's login just now; no login", account
                        )
                    else:
                        logger.debug(
                            "%s's server refused this password just now; no login", account
                        )
                    raise LoginRefused(answered.refusal, tried=False)
                if not again and self._refused_before(account, digest, read):  # Since it looked.
                    raise self._pass_over(account)
                if _is_set(stop):  # Its turn came, but it was stopped before it went (#239).
                    raise _stopped(account)
                turn.sent = True
                try:
                    session = open_session(password)
                except ImapLoginError as error:
                    reason = str(error)
                    if UNAVAILABLE.search(reason):
                        # Not the password: the server can't check logins just now. Nothing is
                        # recorded, so the automatic syncs go on trying, as they would offline.
                        logger.info(
                            "logging in to %s failed for now: %s", account, safe_line(reason)
                        )
                        raise
                    # Sent nothing, as the server offers no way to (#153), or as the username or
                    # password holds a character mail-archive can't send (#271); else the
                    # server's.
                    needs = error.needs if isinstance(error, ImapLoginNotOffered) else None
                    unsent = isinstance(error, ImapLoginNotOffered | ImapLoginUnsendable)
                    turn.refusal = reason
                    with self._lock:
                        self._digests[account] = digest
                        self._read[account] = read  # As read, so its wait starts there (#152).
                        if needs is None:
                            self._needs.pop(account, None)
                        else:
                            self._needs[account] = needs
                        if unsent:
                            self._unsent.add(account)
                        else:
                            self._unsent.discard(account)
                    if needs is not None:
                        logger.info(
                            "mail-archive can't send %s's login, as its server doesn't offer %s, "
                            "and doesn't try again on its own: %s",
                            account,
                            safe_line(needs),
                            safe_line(reason),
                        )
                    elif unsent:
                        logger.info(
                            "mail-archive can't send %s's login, and doesn't try again on its own "
                            "until its password changes: %s",
                            account,
                            safe_line(reason),
                        )
                    else:
                        logger.info(
                            "logging in to %s was refused, and isn't tried again on its own until "
                            "its password changes: %s",
                            account,
                            safe_line(reason),
                        )
                    self._report(Refusal(account, reason, needs))
                    raise LoginRefused(reason, tried=True) from None
                with self._lock:
                    ended = self._digests.pop(account, None) is not None
                    self._read.pop(account, None)
                    self._needs.pop(account, None)
                    self._unsent.discard(account)
                if ended:
                    logger.info("logged in to %s, whose login was refused before", account)
                    self._report(Refusal(account, None))
                return session
            finally:
                self._end_turn(account, turn)
        finally:
            # Out of tracebacks that show local variables, a crash report's (D16): the password,
            # its digest, and the moment of the read, which only the record keeps (#152).
            del password, digest, read

    def needs(self, account: str) -> str | None:
        """What an account's server would have to offer for mail-archive to send its login,
        while the account's refusal stands and is one where mail-archive sent nothing, as the
        server offers no way to (#153).

        Args:
            account: The account id.

        Returns:
            Such as ``"AUTH=PLAIN"``; None if the account's login isn't refused, or the refusal
            is the server's, or of a username or password that no login can carry.
        """
        with self._lock:
            return self._needs.get(account)

    def unsent(self, account: str) -> bool:
        """Whether an account's refusal stands and is mail-archive's own, which sent nothing of
        the login: as the server offers no way to send it (#153), or as the username or
        password holds a character that mail-archive can't send (#271). No server refused it,
        so that the TUI says neither as the server's.

        Args:
            account: The account id.

        Returns:
            True while such a refusal stands; False if the account's login isn't refused, or
            the server refused it.
        """
        with self._lock:
            return account in self._unsent

    def passed_over(self, account: str) -> LoginRefused:
        """What a login of an account raises as it is passed over without being tried, while
        its refusal stands for the password it would send: :data:`UNSENT_BEFORE` where the
        refusal is mail-archive's own, which sent nothing (:meth:`unsent`), so that the server
        isn't said to have refused it (#271); else :data:`REFUSED_BEFORE`. Work that asks
        :meth:`refuses` first, and so makes no login, raises it too, as the login would (#238).

        Args:
            account: The account id.

        Returns:
            The error, not tried, to raise.
        """
        return _passed_over(self.unsent(account))

    def forget_reads(self) -> None:
        """Have each account's next login, or question, read its password again, before
        :attr:`reread_after` is over: a refused account's whose last read found the refused
        password (#152), and an account's whose last read raised one of ``no_password``
        (#236). As when the config has been read again, which can change where a password comes
        from, as an account added again with its id, and a password of its own, does; or as the
        user asks for a sync, whose sweep can borrow a connection without logging in. The
        refusals stand."""
        with self._lock:
            self._read.clear()
            self._unread.clear()

    def last_read_failed(self, account: str) -> bool:
        """Whether the last read of an account's password raised one of ``no_password``, as kept
        for the logins after it (#236): until a read works, whatever its login then meets, or
        :meth:`forget_reads`. One whose :attr:`reread_after` seconds are over counts until a
        login, or a question, looks at it, as each does before it reads again: so this says
        whether the password could be had at the last read (#266).

        It reads nothing, keeps nothing more of the read, and waits for no login, as the TUI
        asks on its UI thread before its reader opens again what such a read kept from opening:
        so that, while the password can't be had, nothing reads it more often than before.

        Args:
            account: The account id.

        Returns:
            True while such a read is kept.
        """
        with self._lock:
            return account in self._unread

    def _read_password(self, account: str, read_password: Callable[[], str]) -> str:
        """Read an account's password, keeping a read that raises one of ``no_password`` as its
        last, for the logins after it (#236).

        Args:
            account: The account id.
            read_password: Reads the account's password, logging in to nothing.

        Returns:
            The password.

        Raises:
            Exception: Whatever reading the password raises.
        """
        try:
            return read_password()
        except self._no_password as error:
            # Its kind, its words and the moment: never the error, which holds the frames of the
            # read, and they whatever it had got before it failed (D16).
            unread = _Unread(type(error), str(error), self.clock())
            with self._lock:
                kept = self._unread.get(account)
                found = self._read.get(account)
                if (kept is None or kept.moment <= unread.moment) and (
                    found is None or found <= unread.moment
                ):  # Unless a later read is recorded already, this is the last one.
                    self._unread[account] = unread
                    self._read.pop(account, None)
            del unread, kept, found  # Out of the frame, which the error's traceback keeps.
            raise

    def _raise_unread(self, account: str) -> None:
        """Raise again what the last read of an account's password raised, of the same kind and
        with the same words, if it was one of ``no_password`` less than :attr:`reread_after`
        seconds ago, so that a login, or a question, can answer from it without reading (#236).
        Once its time is over, it is dropped, so that the next read is the one that answers.

        Args:
            account: The account id.

        Raises:
            Exception: Of the kind that read raised, made again from its words.
        """
        now = self.clock()
        with self._lock:
            unread = self._unread.get(account)
            if unread is None:
                return
            if now - unread.moment >= self.reread_after:
                del self._unread[account]
                return
            kind, words = unread.kind, unread.words
        del now, unread  # Only the kind and the words go on, in a frame its traceback keeps.
        # Only the kind in the log, as the watchers log one (D16): the words are the caller's.
        logger.debug(
            "%s's password couldn't be read lately (%s); not read again", account, kind.__name__
        )
        raise kind(words)

    def _pass_over(self, account: str, *, lately: bool = False) -> LoginRefused:
        """Say in the log that a login of an account is passed over, as its password, read now
        or lately (#152), is the one refused: in the words of the error it raises where the
        refusal is mail-archive's own, which sent nothing (#271), and as ever where the server
        refused it; and make that error, :meth:`passed_over`'s.

        Args:
            account: The account id.
            lately: Whether a read that stands answered for the password, with none now.

        Returns:
            The error, to raise.
        """
        unsent = self.unsent(account)
        if unsent:  # Not the server's refusal: never said as one (#271).
            read = "lately" if lately else "now"
            logger.debug(
                "%s's login, its password as read %s, is passed over: %s",
                account,
                read,
                UNSENT_BEFORE,
            )
        elif lately:
            logger.debug("%s's password, as read lately, is the one refused; no login", account)
        else:
            logger.debug("%s's password is the one its server refused; no login", account)
        return _passed_over(unsent)

    def _take_turn(
        self, account: str, stop: LoginStop | None = None, *, waits: bool = True
    ) -> _Turn:
        """Wait until no other login of an account is on its way to the server, then take the
        account's turn, which :meth:`_end_turn` gives back (#156); unless the login is stopped
        first, which ends the wait at once (#239), or doesn't wait at all (#320).

        It waits on the condition, which lets the lock go meanwhile, so that nothing that only
        asks about the refusals, as ``in`` does, waits for a login; the stop tells the condition
        as it is set. It is given no password and no digest, so that its frame, which a
        traceback of its timeout, of its stop, or of a login that doesn't wait, keeps, holds
        neither.

        Args:
            account: The account id.
            stop: Ends the wait at once, once set, from any thread; None for a wait that only
                the other login's answer, or the timeout, ends.
            waits: Whether to wait for the turn; False takes it only if it is free, looking
                once, under the lock, so that no login can take it in between (#320).

        Returns:
            The turn.

        Raises:
            LoginInFlight: If it doesn't wait, and another login of the account has the turn:
                then this one isn't sent (#320).
            ImapConnectionError: If the other login had no answer within :attr:`wait` seconds:
                then this one isn't sent, as if the server hadn't answered it; or if this one
                was stopped, which isn't sent either (:data:`STOPPED`, #239).
        """
        if not waits:  # One made under the vault's lock: it never waits there (#320).
            with self._lock:
                if account not in self._turns:
                    turn = self._turns[account] = _Turn()
                    return turn
            logger.debug("a login to %s found another on its way, and wasn't sent", account)
            raise LoginInFlight(
                "another login of the account is on its way to the server, so this one wasn't sent"
            )
        wait = self.wait
        telling = nullcontext() if stop is None else stop._telling(self._ended)
        with telling, self._ended:
            free = self._ended.wait_for(
                lambda: account not in self._turns or _is_set(stop), timeout=wait
            )
            if free and not _is_set(stop):
                turn = self._turns[account] = _Turn()
                return turn
        if _is_set(stop):
            raise _stopped(account)
        logger.info("a login to %s waited %gs for another's answer, and wasn't sent", account, wait)
        raise ImapConnectionError(f"the server hasn't answered another login in {wait:g} seconds")

    def _await_answer(self, account: str) -> None:
        """Wait until no login of an account is on its way to the server, as :meth:`_take_turn`
        does, but without taking the turn: so that :meth:`refuses` answers from what that login
        brings (#239). It returns at once while none is.

        Args:
            account: The account id.

        Raises:
            ImapConnectionError: If the login on its way had no answer within :attr:`wait`
                seconds, as a login waiting for its turn raises then.
        """
        wait = self.wait
        with self._ended:
            if self._ended.wait_for(lambda: account not in self._turns, timeout=wait):
                return
        logger.info(
            "asking whether a login to %s would be refused waited %gs for another's answer",
            account,
            wait,
        )
        raise ImapConnectionError(f"the server hasn't answered another login in {wait:g} seconds")

    def _end_turn(self, account: str, turn: _Turn) -> None:
        """Give an account's turn back, so that the next login can go; a turn whose login was
        sent becomes the account's last answered, which the logins that waited read.

        Args:
            account: The account id.
            turn: The turn.
        """
        with self._ended:
            del self._turns[account]
            if turn.sent:
                self._answered[account] = turn
            self._ended.notify_all()

    def _last_answered(self, account: str) -> _Turn | None:
        """The last of an account's logins that went to its server and has ended, refused,
        taken, or failed.

        Args:
            account: The account id.

        Returns:
            Its turn, or None if none has yet.
        """
        with self._lock:
            return self._answered.get(account)

    def _digest(self, password: str) -> bytes:
        """This run's keyed digest of a password, which is all that is kept of it, and all that
        is ever compared (D16).

        Args:
            password: The password.

        Returns:
            Its HMAC-SHA256 under this :class:`RefusedLogins`'s own key.
        """
        try:
            return hmac.digest(self._key, password.encode("utf-8", "surrogatepass"), "sha256")
        finally:
            del password  # Out of tracebacks that show local variables (D16).

    def _refused_before(self, account: str, digest: bytes, read: float | None = None) -> bool:
        """Whether the server refused an account's login with the password of a digest; and,
        given when the password was read, the record of that read (#152): one that finds the
        refused password is the last read until a later one, and one that finds another leaves
        none, so that the next login reads again. Either ends the record of a read before it
        that raised (#236): the password could be read since.

        Args:
            account: The account id.
            digest: The password's digest.
            read: When the password was read, on the clock; None to leave the record alone.

        Returns:
            True if the refused password's digest is the same.
        """
        with self._lock:
            refused = self._digests.get(account)
            found = refused is not None and hmac.compare_digest(refused, digest)
            if read is not None:
                if account in self._unread and self._unread[account].moment <= read:
                    del self._unread[account]
                if found:
                    self._read[account] = max(read, self._read.get(account, read))
                else:
                    self._read.pop(account, None)
            return found

    def _read_lately(self, account: str) -> bool:
        """Whether a read of an account's password found it to be the one its server refused
        less than :attr:`reread_after` seconds ago, so that a login, or a question, can answer
        from the record without reading it again (#152).

        Args:
            account: The account id.

        Returns:
            True while that read stands.
        """
        now = self.clock()
        with self._lock:
            read = self._read.get(account)
            return read is not None and now - read < self.reread_after


def _is_set(stop: LoginStop | None) -> bool:
    """Whether a login's stop is set (#239).

    Args:
        stop: The login's stop; None for a login that nothing stops.

    Returns:
        True once it is set; False for a login with none.
    """
    return stop is not None and stop.is_set()


def _passed_over(unsent: bool) -> LoginRefused:
    """The error that a login passed over raises, while its account's refusal stands for the
    password it would send: in mail-archive's own words where the refusal is one it made itself,
    sending nothing (#271), else in the server's.

    Args:
        unsent: Whether the refusal is mail-archive's own (:meth:`RefusedLogins.unsent`).

    Returns:
        The error, not tried, to raise.
    """
    return LoginRefused(UNSENT_BEFORE if unsent else REFUSED_BEFORE, tried=False)


def _stopped(account: str) -> ImapConnectionError:
    """The error that a login stopped before it was sent raises (#239), said in the log.

    Args:
        account: The account id.

    Returns:
        The error, to raise.
    """
    logger.debug("a login to %s was stopped before it was sent", account)
    return ImapConnectionError(STOPPED)


def for_now(reason: str) -> str | None:
    """What a server said as it failed a login only for now, with RFC 5530's ``[UNAVAILABLE]``
    (:data:`UNAVAILABLE`): from that code on, so that the words before it, which say the server
    refused the login, as the IMAP adapter words every failed one, don't make it read as a
    refusal. The TUI quotes it (#154), and an account's watcher reports it (#326).

    Args:
        reason: Why the login failed, untrusted text (D20).

    Returns:
        The server's words, from the code on; None if they hold no ``[UNAVAILABLE]``, as the
        words of a login that :meth:`RefusedLogins.log_in` records as refused never do.
    """
    found = UNAVAILABLE.search(reason)
    return None if found is None else reason[found.start() :]
