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

**Asking first.** :meth:`RefusedLogins.refuses` says whether :meth:`RefusedLogins.log_in` would
raise without logging in, for work that writes before it connects, such as the TUI's archive
(#151). It reads the password only where an account's refusal is recorded, and tells no server
anything either way.

**What is kept (D16).** For each account whose login was refused, a digest of the password
refused, and nothing else: HMAC-SHA256, keyed with random bytes that each
:class:`RefusedLogins` makes for itself, in memory. Neither the key nor a digest is written to
disk or the log, or shown in a repr, and digests are compared with
:func:`hmac.compare_digest`. The password itself is held only for the call that reads it.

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

from mail_archive.core.imap import ImapLoginError, ImapSession
from mail_archive.core.text import safe_line

#: How many random bytes key each run's digests.
KEY_BYTES = 32

#: RFC 5530's response code for a failure only for now, as when the server's check of logins is
#: down: a login it fails isn't refused. Like IMAP's other atoms, the code ignores case.
UNAVAILABLE = re.compile(r"\[UNAVAILABLE\]", re.IGNORECASE)

logger = logging.getLogger(__name__)


class LoginRefused(ImapLoginError):
    """The server refused an account's login: now, or before with the same password, which
    then wasn't tried again. The message never holds the password; it can quote the server.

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


class RefusedLogins:
    """The accounts whose login a server refused, each with a keyed digest of the password it
    refused, in memory only. Any thread may use it.
    """

    __slots__ = ("_digests", "_key", "_lock", "_report")

    def __init__(self, report: Callable[[Refusal], object] = lambda change: None) -> None:
        """Start with none refused.

        Args:
            report: Told each change, on the thread of the login that made it.
        """
        self._key = secrets.token_bytes(KEY_BYTES)
        self._lock = threading.Lock()
        self._digests: dict[str, bytes] = {}
        self._report = report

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
        """Log in to an account's server, unless it refused the same password before.

        Args:
            account: The account id.
            read_password: Reads the account's password, logging in to nothing.
            open_session: Logs in with a password, which it deletes from its frame however
                the login ends, as this does, so that no traceback holds it.
            again: Log in even with the password the server refused, as ``ctrl+r`` does.

        Returns:
            The session.

        Raises:
            LoginRefused: If the server refuses the login, or, unless ``again``, refused the
                same password before, so that nothing logged in.
            ImapLoginError: If the server fails the login only for now (:data:`UNAVAILABLE`),
                which isn't recorded, so the next login tries again.
            Exception: Whatever reading the password raises, such as a ``CredentialError``,
                and whatever else logging in does.
        """
        password = read_password()
        digest = b""
        try:
            digest = self._digest(password)
            if not again and self._refused_before(account, digest):
                logger.debug("%s's password is the one its server refused; no login", account)
                raise LoginRefused(
                    "the server refused this password before, so it isn't tried again on its own",
                    tried=False,
                )
            try:
                session = open_session(password)
            except ImapLoginError as error:
                reason = str(error)
                if UNAVAILABLE.search(reason):
                    # Not the password: the server can't check logins just now. Nothing is
                    # recorded, so the automatic syncs go on trying, as they would offline.
                    logger.info("logging in to %s failed for now: %s", account, safe_line(reason))
                    raise
                with self._lock:
                    self._digests[account] = digest
                logger.info(
                    "logging in to %s was refused, and isn't tried again on its own until its "
                    "password changes: %s",
                    account,
                    safe_line(reason),
                )
                self._report(Refusal(account, reason))
                raise LoginRefused(reason, tried=True) from None
        finally:
            del password, digest  # Out of tracebacks that show local variables (D16).
        with self._lock:
            ended = self._digests.pop(account, None) is not None
        if ended:
            logger.info("logged in to %s, whose login was refused before", account)
            self._report(Refusal(account, None))
        return session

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
