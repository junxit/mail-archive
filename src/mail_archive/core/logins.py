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

**Asking first.** :meth:`RefusedLogins.refuses` says whether :meth:`RefusedLogins.log_in` would
raise without logging in, for work that writes before it connects, such as the TUI's archive
(#151). It reads the password only where an account's refusal is recorded, and tells no server
anything either way.

**What is kept (D16).** For each account whose login was refused, a digest of the password
refused, and nothing else of it: HMAC-SHA256, keyed with random bytes that each
:class:`RefusedLogins` makes for itself, in memory. Neither the key nor a digest is written to
disk or the log, or shown in a repr, and digests are compared with
:func:`hmac.compare_digest`. The password itself is held only for the call that reads it. Of
each account's logins, the one on its way to the server and the last one answered are kept too,
each as whether it was sent and what the server said if it refused it: no password and no
digest.

Typical usage example, on a worker thread:

    def open_session(password: str) -> ImapSession:
        try:
            return backends.open_session(account, password=password)
        finally:
            del password  # Out of the frame that a failed login's traceback keeps.

    refused = RefusedLogins(report)
    session = refused.log_in(account.id, partial(backends.read_password, account), open_session)
"""

import hmac
import logging
import re
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass

from mail_archive.core.imap import ImapConnectionError, ImapLoginError, ImapSession
from mail_archive.core.text import safe_line

#: How many random bytes key each run's digests.
KEY_BYTES = 32

#: How long a login waits, at most, for the answer to another of its account's logins, in
#: seconds (#156): as long as a login waits for its server, the IMAP adapter's
#: ``DEFAULT_TIMEOUT``, so that one that hangs holds the other up no longer than its own would.
LOGIN_WAIT = 30.0

#: What a login passed over says: the server refused its password before it began.
REFUSED_BEFORE = "the server refused this password before, so it isn't tried again on its own"

#: RFC 5530's response code for a failure only for now, as when the server's check of logins is
#: down: a login it fails isn't refused. Like IMAP's other atoms, the code ignores case.
UNAVAILABLE = re.compile(r"\[UNAVAILABLE\]", re.IGNORECASE)

logger = logging.getLogger(__name__)


class LoginRefused(ImapLoginError):
    """The server refused an account's login: now; or the same password before, or as another
    login tried it meanwhile (#156), so that this one wasn't tried. The message never holds the
    password; it can quote the server.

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


@dataclass(frozen=True, slots=True)
class Refusal:
    """A change to the accounts whose login was refused.

    Attributes:
        account: The account id.
        reason: What the server said as it refused the login now, untrusted text (D20); None
            once the refusal is over, as a login worked.
    """

    account: str
    reason: str | None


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


class RefusedLogins:
    """The accounts whose login a server refused, each with a keyed digest of the password it
    refused, in memory only; and the turns that let one login per account go to its server at a
    time (#156). Any thread may use it.

    Attributes:
        wait: How long a login waits, at most, for another of its account's to be answered, in
            seconds (:data:`LOGIN_WAIT`).
    """

    __slots__ = ("_answered", "_digests", "_ended", "_key", "_lock", "_report", "_turns", "wait")

    def __init__(
        self, report: Callable[[Refusal], object] = lambda change: None, *, wait: float = LOGIN_WAIT
    ) -> None:
        """Start with none refused, and no login under way.

        Args:
            report: Told each change, on the thread of the login that made it.
            wait: How long a login waits, at most, for another of its account's to be answered.
        """
        self._key = secrets.token_bytes(KEY_BYTES)
        self._lock = threading.Lock()
        self._digests: dict[str, bytes] = {}
        self._report = report
        self.wait = wait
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
        reads the password only where the account has a refusal recorded, which logs in to
        nothing, so a password changed since is seen as :meth:`log_in` sees it.

        Args:
            account: The account id.
            read_password: Reads the account's password, logging in to nothing.

        Returns:
            True if the refusal recorded for the account is of the password read now.

        Raises:
            Exception: Whatever reading the password raises, such as a ``CredentialError``.
        """
        if account not in self:  # No refusal recorded: no password is read at all.
            return False
        password = read_password()
        digest = b""
        try:
            digest = self._digest(password)
            return self._refused_before(account, digest)
        finally:
            del password, digest  # Out of tracebacks that show local variables (D16).

    def log_in(
        self,
        account: str,
        read_password: Callable[[], str],
        open_session: Callable[[str], ImapSession],
        *,
        again: bool = False,
    ) -> ImapSession:
        """Log in to an account's server, unless it refused the same password before; and only
        once no other login of the account is on its way there (#156).

        It reads the password first, then waits, on the caller's thread, for the turn of the
        account's logins: so a second login begun with the same password waits for the first's
        answer, and takes a refusal for its own, which only the first reports.

        Args:
            account: The account id.
            read_password: Reads the account's password, logging in to nothing.
            open_session: Logs in with a password, which it deletes from its frame however
                the login ends, as this does, so that no traceback holds it.
            again: Log in even with the password the server refused, as ``ctrl+r`` does,
                unless it was refused again since this began, by another login.

        Returns:
            The session.

        Raises:
            LoginRefused: If the server refuses the login, or refused the same password before,
                unless ``again``, or as another login tried it since this one began, so that
                this one didn't log in.
            ImapLoginError: If the server fails the login only for now (:data:`UNAVAILABLE`),
                which isn't recorded, so the next login tries again.
            ImapConnectionError: If another login of the account had no answer within
                :attr:`wait` seconds, so that this one wasn't sent; or as logging in raises it.
            Exception: Whatever reading the password raises, such as a ``CredentialError``,
                and whatever else logging in does.
        """
        begun = self._last_answered(account)  # The last answer before this began.
        password = read_password()
        digest = b""
        try:
            digest = self._digest(password)
            if not again and self._refused_before(account, digest):
                logger.debug("%s's password is the one its server refused; no login", account)
                raise LoginRefused(REFUSED_BEFORE, tried=False)
            turn = self._take_turn(account)
            try:
                answered = self._last_answered(account)
                if (
                    answered is not None
                    and answered is not begun
                    and answered.refusal is not None
                    and self._refused_before(account, digest)
                ):
                    # Refused since this began, by a login of the same password: its answer is
                    # this one's too, which it has reported, so that the password goes once.
                    logger.debug("%s's server refused this password just now; no login", account)
                    raise LoginRefused(answered.refusal, tried=False)
                if not again and self._refused_before(account, digest):  # Since it looked.
                    logger.debug("%s's password is the one its server refused; no login", account)
                    raise LoginRefused(REFUSED_BEFORE, tried=False)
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
                    turn.refusal = reason
                    with self._lock:
                        self._digests[account] = digest
                    logger.info(
                        "logging in to %s was refused, and isn't tried again on its own until "
                        "its password changes: %s",
                        account,
                        safe_line(reason),
                    )
                    self._report(Refusal(account, reason))
                    raise LoginRefused(reason, tried=True) from None
                with self._lock:
                    ended = self._digests.pop(account, None) is not None
                if ended:
                    logger.info("logged in to %s, whose login was refused before", account)
                    self._report(Refusal(account, None))
                return session
            finally:
                self._end_turn(account, turn)
        finally:
            del password, digest  # Out of tracebacks that show local variables (D16).

    def _take_turn(self, account: str) -> _Turn:
        """Wait until no other login of an account is on its way to the server, then take the
        account's turn, which :meth:`_end_turn` gives back (#156).

        It waits on the condition, which lets the lock go meanwhile, so that nothing that only
        asks about the refusals, as ``in`` does, waits for a login. It is given no password and
        no digest, so that its frame, which a traceback of its timeout keeps, holds neither.

        Args:
            account: The account id.

        Returns:
            The turn.

        Raises:
            ImapConnectionError: If the other login had no answer within :attr:`wait` seconds:
                then this one isn't sent, as if the server hadn't answered it.
        """
        wait = self.wait
        with self._ended:
            if self._ended.wait_for(lambda: account not in self._turns, timeout=wait):
                turn = self._turns[account] = _Turn()
                return turn
        logger.info("a login to %s waited %gs for another's answer, and wasn't sent", account, wait)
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

    def _refused_before(self, account: str, digest: bytes) -> bool:
        """Whether the server refused an account's login with the password of a digest.

        Args:
            account: The account id.
            digest: The password's digest.

        Returns:
            True if the refused password's digest is the same.
        """
        with self._lock:
            refused = self._digests.get(account)
            return refused is not None and hmac.compare_digest(refused, digest)
