"""Opening a message for the reader: its vault copy, else the On Demand cache, else the server.

**Archived mail** opens straight from its vault file, so it opens offline. A server row opens
from the vault copy that state counts for it (:func:`~mail_archive.core.state.message_state`
finds it by the same rules: identity, provenance, the archive journal, or Message-ID and
size), so a row that reads "in your vault" opens without a server.

**Other mail** is fetched on demand, through a foreground connection per account
(:class:`Foreground`): a second read-only session beside sync's, so that opening mail never
waits behind a sync batch (D6, docs/PLAN.md §5.7). It fetches ``BODY.PEEK[]``, so nothing
changes on the server, not even ``\\Seen``: in Phase 1 opening mail doesn't mark it read
(D21). What it fetched is kept in the On Demand cache
(:class:`~mail_archive.core.body_cache.BodyCache`), which is never a vault copy. Without a
connection, a message that is neither archived nor cached isn't available offline
(:class:`Unavailable`, with ``offline`` set).

**Search.** Opening a message also indexes it, its HTML parts' text included
(:func:`index_opened`), unless it is indexed so already, so that a search finds the words of
an HTML part of any message opened once.

Nothing here imports Textual: the TUI calls :func:`locate` and :func:`index_opened` on its
data thread, and :func:`open_message` on a thread worker (D6).

Typical usage example:

    where = locate(cache, row.kind, row.id)
    opened = open_message(where, maildir=vault.maildir, bodies=bodies, fetch=foreground.fetch)
    index_opened(cache, where, opened.raw)
"""

import logging
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from mail_archive.core.body_cache import BodyCache
from mail_archive.core.imap import ImapConnectionError, ImapError, ImapLoginError, ImapSession
from mail_archive.core.listing import SERVER, VAULT
from mail_archive.core.logins import LoginRefused
from mail_archive.core.mime import read_document
from mail_archive.core.search import BodyKey, BodyText, index_body
from mail_archive.core.state import VAULT_SCHEMA
from mail_archive.core.vault import read_file

logger = logging.getLogger(__name__)


class Origin(StrEnum):
    """Where an opened message's bytes came from."""

    VAULT = "vault"  # its vault file
    CACHE = "cache"  # the On Demand cache, from an earlier fetch
    SERVER = "server"  # fetched now, through the foreground connection


@dataclass(frozen=True, slots=True)
class Where:
    """Where a row's message can be read from.

    Attributes:
        account: The account id.
        vault_file: Its vault copy's file, under the vault's ``Maildir/``, or None when no
            copy whose file is there counts for it.
        folder: The server folder it can be fetched from, as sync lists it, or None.
        uidvalidity: That folder's UIDVALIDITY, or None.
        uid: Its UID there, or None.
        key: What its body is indexed under, or None when nothing is known to key it by.
        indexed: Whether its body is indexed with its HTML parts' text already.
    """

    account: str
    vault_file: str | None
    folder: str | None
    uidvalidity: int | None
    uid: int | None
    key: BodyKey | None
    indexed: bool = False


@dataclass(frozen=True, slots=True)
class Opened:
    """A message opened.

    Attributes:
        raw: Its bytes, exactly as the server sent them.
        origin: Where they came from.
    """

    raw: bytes
    origin: Origin


class Unavailable(Exception):
    """A message can't be opened. The message says why, for the user; it can quote a server,
    so it is untrusted text (D20).

    Attributes:
        offline: Whether that is because the server can't be reached.
        refused: Whether that is because the account's server refused its login, now or with
            the same password before, so that it isn't tried again on its own
            (:class:`~mail_archive.core.logins.LoginRefused`, #125).
        no_password: Whether that is because the account's password can't be had, as when the
            keychain has none for it, or its ``password_cmd`` fails: the opener raised one of
            the errors that :class:`Foreground` was told say so (#266).
    """

    def __init__(
        self,
        message: str,
        *,
        offline: bool = False,
        refused: bool = False,
        no_password: bool = False,
    ) -> None:
        super().__init__(message)
        self.offline = offline
        self.refused = refused
        self.no_password = no_password


class Skipped(Exception):
    """A fetch was no longer wanted by the time its turn came, so it wasn't made."""


# --- Locating -----------------------------------------------------------------------------------

#: A vault file as the vault's Maildir holds it: ``<account>/<folder path>/cur/<file>``.
_FILE = "v.account || '/' || vf.path || '/cur/' || v.file_name"

#: The vault copies that count for a server row's message, as state counts them
#: (state._server_copy_in_vault): by identity, by provenance, by the archive journal, and for a
#: copy without an identity by Message-ID and size. Each needs its file.
_COPIES = (
    f"""SELECT {_FILE} FROM {VAULT_SCHEMA}.messages v
        JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id
    WHERE :identity IS NOT NULL AND v.account = :account AND v.identity = :identity
        AND v.missing_since IS NULL ORDER BY v.id LIMIT 1""",  # noqa: S608 - built from constants
    f"""SELECT {_FILE} FROM {VAULT_SCHEMA}.folders vf
        JOIN {VAULT_SCHEMA}.messages v ON v.folder_id = vf.id
    WHERE vf.account = :account AND vf.name = :folder AND v.uidvalidity = :uidvalidity
        AND v.uid = :uid AND v.missing_since IS NULL ORDER BY v.id LIMIT 1""",  # noqa: S608 - built from constants
    f"""SELECT {_FILE} FROM {VAULT_SCHEMA}.job_items i
        JOIN {VAULT_SCHEMA}.jobs j ON j.id = i.job_id
        JOIN {VAULT_SCHEMA}.messages v ON v.id = i.message
        JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id
    WHERE i.folder = :folder AND i.uidvalidity = :uidvalidity AND i.uid = :uid
        AND i.state = 'done' AND j.account = :account AND v.missing_since IS NULL
    ORDER BY v.id LIMIT 1""",  # noqa: S608 - built from constants
    f"""SELECT {_FILE} FROM {VAULT_SCHEMA}.messages v
        JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id
    WHERE :message_id IS NOT NULL AND v.account = :account AND v.message_id = :message_id
        AND v.identity IS NULL AND v.size = :size AND v.missing_since IS NULL
    ORDER BY v.id LIMIT 1""",  # noqa: S608 - built from constants
)


def locate(cache: sqlite3.Connection, kind: int, row_id: int) -> Where | None:
    """Find where a row's message can be read from: its vault file, and where to fetch it.

    Args:
        cache: The header cache, with ``vault.db`` attached
            (:func:`~mail_archive.core.state.attach_vault`).
        kind: :data:`~mail_archive.core.listing.SERVER` or
            :data:`~mail_archive.core.listing.VAULT`.
        row_id: The row.

    Returns:
        Where it is, or None when the row is gone.
    """
    if kind == SERVER:
        row = cache.execute(
            "SELECT s.account, f.name, s.uidvalidity, s.uid, s.identity, s.message_id, s.size "
            "FROM server_messages s JOIN folders f ON f.id = s.folder_id WHERE s.id = ?",
            (row_id,),
        ).fetchone()
        if row is None:
            return None
        account, folder, uidvalidity, uid, identity, message_id, size = row
        found = {
            "account": account,
            "folder": folder,
            "uidvalidity": uidvalidity,
            "uid": uid,
            "identity": identity,
            "message_id": message_id,
            "size": size,
        }
        vault_file = None
        for statement in _COPIES:
            copy = cache.execute(statement, found).fetchone()
            if copy is not None:
                vault_file = copy[0]
                break
        key = BodyKey.of(identity=identity, folder=folder, uidvalidity=uidvalidity, uid=uid)
    elif kind == VAULT:
        row = cache.execute(
            f"""SELECT v.account, CASE WHEN v.missing_since IS NULL THEN {_FILE} END, vf.name,
                v.uidvalidity, v.uid, v.identity, v.sha256
            FROM {VAULT_SCHEMA}.messages v JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id
            WHERE v.id = ?""",  # noqa: S608 - built from constants
            (row_id,),
        ).fetchone()
        if row is None:
            return None
        account, vault_file, folder, uidvalidity, uid, identity, sha256 = row
        key = BodyKey.of(
            identity=identity, folder=folder, uidvalidity=uidvalidity, uid=uid, sha256=sha256
        )
    else:
        raise ValueError(f"a row is SERVER or VAULT, not {kind!r}")
    indexed = False
    if key is not None:
        condition, params = key.condition("b")
        indexed = (
            cache.execute(
                f"SELECT 1 FROM bodies b WHERE b.account = ? AND {condition} "  # noqa: S608
                "AND b.source >= ?",
                (account, *params, int(BodyText.HTML)),
            ).fetchone()
            is not None
        )
    if folder is None or uidvalidity is None or uid is None:
        folder = uidvalidity = uid = None
    return Where(account, vault_file, folder, uidvalidity, uid, key, indexed)


# --- Opening ------------------------------------------------------------------------------------

#: Fetches a message's bytes: account id, folder, UIDVALIDITY and UID. :meth:`Foreground.fetch`.
type Fetch = Callable[[str, str, int, int], bytes]


def open_message(
    where: Where, *, maildir: Path | None, bodies: BodyCache, fetch: Fetch | None
) -> Opened:
    """Read a message's bytes: from its vault file, else the On Demand cache, else the server.

    Args:
        where: Where it is, from :func:`locate`.
        maildir: The vault's ``Maildir/``, or None when there is no vault.
        bodies: The On Demand cache, which keeps what is fetched.
        fetch: Fetches it from the server, as :meth:`Foreground.fetch` does; None to fetch
            nothing.

    Returns:
        Its bytes, and where they came from.

    Raises:
        Unavailable: If it can be had from none of them: offline, for one that is neither
            archived nor cached while the server can't be reached.
    """
    problem = None
    if where.vault_file is not None and maildir is not None:
        try:
            return Opened(read_file(maildir / where.vault_file), Origin.VAULT)
        except OSError as error:
            problem = f"its vault file can't be read ({error.strerror or error})"
            logger.warning("a vault file couldn't be opened: %s", error.strerror or error)
    if where.folder is None or where.uidvalidity is None or where.uid is None:
        raise Unavailable(problem or "it's in no folder on the server, and not in the vault")
    cached = bodies.get(where.account, where.folder, where.uidvalidity, where.uid)
    if cached is not None:
        return Opened(cached, Origin.CACHE)
    if fetch is None:  # Offline, unless it is archived: then its file is what went wrong.
        raise Unavailable(problem or "it's only on the server", offline=problem is None)
    raw = fetch(where.account, where.folder, where.uidvalidity, where.uid)
    bodies.put(where.account, where.folder, where.uidvalidity, where.uid, raw)
    return Opened(raw, Origin.SERVER)


def index_opened(cache: sqlite3.Connection, where: Where, raw: bytes) -> bool:
    """Index an opened message for search, its HTML parts' text included, unless it is so
    indexed already.

    Args:
        cache: The header cache.
        where: Where it was, from :func:`locate`.
        raw: Its bytes.

    Returns:
        Whether it was indexed now.
    """
    if where.indexed or where.key is None:
        return False
    return index_body(cache, where.account, where.key, read_document(raw), source=BodyText.HTML)


# --- The foreground connections -----------------------------------------------------------------


class Foreground:
    """The foreground IMAP connections: one read-only session per account, for opening mail.

    Each is opened at its first fetch and kept for the next, apart from any session sync uses,
    so a fetch never waits behind a sync batch (D6). One fetch at a time uses an account's
    session. A kept session that the server has closed meanwhile is opened again, once. A login
    the server refuses leaves no session, so the next fetch logs in afresh; an opener that
    passes over a password the server refused before, as the TUI's does (#125), raises
    :class:`~mail_archive.core.logins.LoginRefused` without logging in, and either way the
    fetch is :class:`Unavailable`, with ``refused`` set. An opener that raises one of the errors
    it is told say a password can't be had, as the TUI names its ``CredentialError``, which core
    doesn't import, leaves no session either: the fetch is :class:`Unavailable`, with
    ``no_password`` set, in the words of any other error the opener raises, so that the TUI can
    open the message again once the password can be had (#266).

    Attributes:
        open_session: Opens a read-only session on an account's server, by its id, as
            :attr:`mail_archive.backends.Backends.open_session` does for its account.
    """

    def __init__(
        self,
        open_session: Callable[[str], ImapSession],
        *,
        no_password: tuple[type[Exception], ...] = (),
    ) -> None:
        """Describe the connections. None is opened until a fetch needs it.

        Args:
            open_session: Opens a session for an account id.
            no_password: What ``open_session`` raises when the account's password can't be had,
                as the TUI's ``CredentialError``: a fetch one stops is :class:`Unavailable` with
                ``no_password`` set (#266).
        """
        self.open_session = open_session
        self._no_password = no_password
        self._sessions: dict[str, ImapSession] = {}
        self._examined: dict[str, tuple[str, int]] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def _lock(self, account: str) -> threading.Lock:
        """The lock that one fetch at a time of an account holds."""
        with self._guard:
            return self._locks.setdefault(account, threading.Lock())

    def fetch(
        self,
        account: str,
        folder: str,
        uidvalidity: int,
        uid: int,
        *,
        wanted: Callable[[], bool] | None = None,
    ) -> bytes:
        """Fetch a message's bytes, ``BODY.PEEK[]``, which changes nothing on the server.

        Args:
            account: The account id.
            folder: The folder, as sync lists it.
            uidvalidity: The UIDVALIDITY the UID belongs to: if the folder's has changed,
                the UID may name another message, so nothing is fetched.
            uid: The UID.
            wanted: Asked once the account's session is free: False skips the fetch.

        Returns:
            The bytes, exactly as the server sent them.

        Raises:
            Unavailable: If it can't be had, saying why; ``offline`` when the server can't be
                reached, ``refused`` when it refused the login, now or before. The message can
                quote the server: untrusted text (D20).
            Skipped: If ``wanted`` said it no longer was.
        """
        with self._lock(account):
            if wanted is not None and not wanted():
                raise Skipped
            kept = account in self._sessions
            try:
                return self._attempt(account, folder, uidvalidity, uid)
            except _Lost as lost:
                if not kept:
                    raise Unavailable(str(lost), offline=True) from None
            try:  # The kept session was closed meanwhile, as an idle one can be.
                return self._attempt(account, folder, uidvalidity, uid)
            except _Lost as lost:
                raise Unavailable(str(lost), offline=True) from None

    def _attempt(self, account: str, folder: str, uidvalidity: int, uid: int) -> bytes:
        """Fetch once, through the kept session or a new one.

        Raises:
            _Lost: If the connection is lost, or can't be made.
            Unavailable: For anything else that stops the fetch.
        """
        session = self._sessions.get(account)
        try:
            if session is None:
                try:
                    session = self.open_session(account)
                except ImapError, OSError:
                    raise
                except self._no_password as error:  # The password can't be had (#266).
                    raise Unavailable(f"can't log in: {error}", no_password=True) from None
                except Exception as error:  # Such as an account the config no longer lists.
                    raise Unavailable(f"can't log in: {error}") from None
                self._sessions[account] = session
            return self._fetch(session, account, folder, uidvalidity, uid)
        except ImapConnectionError as error:
            self._drop(account)
            raise _Lost(f"the server can't be reached: {error}") from None
        except ImapLoginError as error:
            self._drop(account)
            if isinstance(error, LoginRefused):  # Now, or with the same password before (#125).
                raise Unavailable(str(error), refused=True) from None
            raise Unavailable(f"the server refused the login: {error}") from None
        except ImapError as error:
            raise Unavailable(f"the server refused: {error}") from None
        except OSError as error:  # A connection that fails below IMAP.
            self._drop(account)
            raise _Lost(f"the server can't be reached: {error.strerror or error}") from None

    def _fetch(
        self, session: ImapSession, account: str, folder: str, uidvalidity: int, uid: int
    ) -> bytes:
        """Fetch through a session, opening the folder first unless it is open already."""
        examined = self._examined.get(account)
        if examined is None or examined[0] != folder:
            self._examined.pop(account, None)
            info = session.examine(folder)
            examined = self._examined[account] = (folder, info.uidvalidity)
        if examined[1] != uidvalidity:
            raise Unavailable(
                "the server renumbered its folder since the last sync, so this message may "
                "have another UID now; sync, then open it again"
            )
        messages = session.fetch_messages([uid])
        if not messages:
            raise Unavailable("it isn't on the server any more; the next sync will say so")
        return messages[0].data

    def _drop(self, account: str) -> None:
        """Forget an account's session, logging it out as best it can."""
        session = self._sessions.pop(account, None)
        self._examined.pop(account, None)
        if session is not None:
            try:
                session.logout()
            except Exception:  # Gone already: it is over either way.
                logger.debug("a foreground session's logout failed")

    def close(self) -> None:
        """Log out of every session, as the app ends."""
        with self._guard:
            accounts = list(self._sessions)
        for account in accounts:
            with self._lock(account):
                self._drop(account)


class _Lost(Exception):
    """A connection was lost, or couldn't be made: the message says why."""
