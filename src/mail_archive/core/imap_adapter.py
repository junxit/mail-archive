"""The session for real IMAP servers: IMAPClient, behind the wire guard.

:func:`connect` opens a :class:`ReadOnlyImapSession`, the
:class:`~mail_archive.core.imap.ImapSession` that sync and archive use on real servers. It talks
to the server through IMAPClient, on an imaplib connection whose send path holds a
:class:`~mail_archive.core.imap_guard.WireGuard`, so it can't send a command that changes
anything (docs/decisions.md, D9, invariant 7).

**TLS, always.** A session uses implicit TLS (IMAPS, usually port 993), or STARTTLS (usually port
143) before it sends anything else. If the server doesn't offer STARTTLS, the session doesn't log
in: there is no plain-text mode. Certificates are always verified, host name included.
:func:`verified_context` makes the TLS context, and a context passed in that skips either check
is refused. The Dovecot test harness trusts its own CA through ``verified_context(cafile)``.

**Logging in** takes a :class:`PasswordLogin` or a :class:`SaslLogin`. A password goes with
``LOGIN`` when the username and the password are both ASCII. ``LOGIN`` can't carry a character
outside ASCII, so otherwise both go with ``AUTHENTICATE PLAIN`` (RFC 4616), in UTF-8, if the
server offers ``AUTH=PLAIN``. They go that way too when the server announces ``LOGINDISABLED``
once TLS is up, because a client must not send ``LOGIN`` then (RFC 9051, section 6.2.3). A
:class:`SaslLogin` goes with ``AUTHENTICATE``, and OAuth's XOAUTH2 plugs into it (#26). A login
the server offers no way to send, such as one that needs ``AUTH=PLAIN`` from a server without
it, sends nothing, and raises :class:`~mail_archive.core.imap.ImapLoginNotOffered`, which names
what the server would have to offer: its configuration is in the way, not a wrong password
(#153). A username or password holding a character that mail-archive can't send, such as a
control character or a NUL, sends nothing either, and raises
:class:`~mail_archive.core.imap.ImapLoginUnsendable`: the server refused nothing, and a changed
password mends it (#271). The password, or a SASL response, goes only to a verified server, and
never into a log, a message, or an error's context. An exception the login doesn't expect, such
as a refusal by the guard or another bug, would carry it in its traceback, so it is replaced by
a fresh :class:`RuntimeError` that names only its type. Control flow, such as Ctrl-C's
:class:`KeyboardInterrupt` or a :class:`SystemExit`, is replaced by a fresh one of the same kind.

**Commands.** After login the session enables CONDSTORE where the server offers it, so that
``EXAMINE`` reports HIGHESTMODSEQ. It searches with ESEARCH where offered, so a folder's UIDs come
back as ranges, not one long line. A fetch sends its UIDs as ranges too, and when they can't be
joined into a set short enough for one command line, it sends several commands. It never sends a
non-synchronizing literal (LITERAL+), which the guard would refuse.

**Replies** are parsed with IMAPClient's parser, then decoded with the helpers in
:mod:`mail_archive.core.imap` that the fake server uses too. FETCH replies are matched to their
UIDs, so an unsolicited FETCH for another message can't pass for one that was asked for. A message
whose reply can't be read is left out of the result, with a warning in the log.

**IDLE** waits for each reply to begin a second at a time, through imaplib, which keeps what it
has read of a line across a timeout, then reads the rest with the session's timeout. So a server
that stops answering mid-reply, or never answers ``DONE``, ends the session after the timeout
rather than hanging it, and :meth:`ReadOnlyImapSession.abort`, from another thread, ends an
``IDLE`` within the second, without a ``DONE``.

Typical usage example:

    login = PasswordLogin(account.username, get_password(account))
    with connect(account.host, account.port, tls=account.tls, login=login) as session:
        for folder in session.list_folders():
            print(folder.name, session.status(folder.name).messages)
"""

import binascii
import contextlib
import functools
import imaplib
import logging
import operator
import os
import re
import ssl
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import TracebackType
from typing import Literal, Self

import imapclient
from imapclient import imap4, imap_utf7
from imapclient import tls as imapclient_tls
from imapclient.exceptions import LoginError, ProtocolError
from imapclient.response_parser import parse_message_list, parse_response

from mail_archive.core.imap import (
    HEADER_FIELDS,
    IDLE_CHECK_SECONDS,
    NO_UID_EXPUNGE,
    NO_UIDPLUS,
    ImapCommandError,
    ImapConnectionError,
    ImapError,
    ImapLoginError,
    ImapLoginNotOffered,
    ImapLoginUnsendable,
    check_appended,
    check_flag,
    check_label,
    decode_text,
    first_message_id,
    is_atom,
    parse_date,
    parse_header_fields,
    threading_fields,
    unfold,
)
from mail_archive.core.imap_guard import WRITE_COMMANDS, GuardedConnection
from mail_archive.core.models import (
    Address,
    AppendResult,
    BodyPart,
    CopiedUids,
    Envelope,
    FlagRow,
    FolderInfo,
    FolderStatus,
    HeaderRow,
    IdentityRow,
    MoveResult,
    RawMessage,
    SelectInfo,
    StoreResult,
    normalize_flags,
)
from mail_archive.core.text import safe_line

#: How a session encrypts its connection, spelled as the config's ``tls`` key spells it.
type TlsMode = Literal["implicit", "starttls"]

#: The usual port for each TLS mode.
DEFAULT_PORTS: dict[TlsMode, int] = {"implicit": 993, "starttls": 143}

#: Seconds to wait to connect, and then for each read or write on the connection.
DEFAULT_TIMEOUT = 30.0

#: The most UIDs a search reply may list. A reply that claims more is refused, rather than
#: expanded into a list that could exhaust memory.
MAX_SEARCH_UIDS = 10_000_000

#: The deepest MIME tree a header row may describe. Real mail nests a few levels; a message
#: whose tree goes deeper is left out as unreadable, so it can't exhaust the stack.
MAX_MIME_DEPTH = 100

#: The longest UID set one ``UID FETCH`` carries, in octets. RFC 7162, section 4, advises
#: clients to keep a command line to about 8,192 octets; this leaves room for the rest of the
#: line. A longer set, as UIDs that can't be joined into ranges make, goes in several commands.
MAX_UID_SET_LENGTH = 7_000

logger = logging.getLogger(__name__)

# The start of an untagged FETCH reply in imaplib's data: its sequence number. The rest of a
# reply that holds literals comes in further items, which start with a space or ")".
_REPLY_START = re.compile(rb"[0-9]+(?: |\Z)")
# Control characters that a folder name, a username or a password can't carry to the server in
# a quoted string, since the guard passes only printable ASCII and tab outside a literal; a tab
# can.
_CONTROL = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")
_UNSENDABLE = (
    "the username or password holds a control character other than tab, which LOGIN can't "
    "send safely"
)
# What AUTHENTICATE PLAIN's message can't hold (RFC 4616): a NUL, which ends each of its parts,
# or a lone surrogate, which isn't a character, so UTF-8 can't encode it.
_NOT_PLAIN = re.compile(r"[\x00\ud800-\udfff]")
_UNSENDABLE_PLAIN = (
    "the username or password holds a NUL or invalid Unicode, which mail-archive can't send in "
    "any login"
)
_HEADER_FIELDS_ITEM = f"BODY.PEEK[HEADER.FIELDS ({' '.join(HEADER_FIELDS)})]"
# The minimal fetch's header: all of it, so no server's choice of fields decides what it holds.
_HEADER_ITEM = "BODY.PEEK[HEADER]"
_GMAIL_ITEMS = ("X-GM-MSGID", "X-GM-THRID", "X-GM-LABELS")
# The untagged replies, as imaplib files them, that report a change to the open folder.
_CHANGES = ("EXISTS", "EXPUNGE", "FETCH", "VANISHED")
# What Dovecot and UW-IMAP put in an envelope for an address that has no domain.
_NO_DOMAIN = frozenset({b"MISSING_DOMAIN", b".MISSING-HOST-NAME."})
_MONTHS = {
    name: number
    for number, name in enumerate(
        ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"),
        start=1,
    )
}
# INTERNALDATE (RFC 3501): " 4-Sep-2026 09:30:00 +0200" or "24-Sep-2026 09:30:00 +0200".
_INTERNALDATE = re.compile(
    rb" ?([0-9]{1,2})-([A-Za-z]{3})-([0-9]{4})"
    rb" ([0-9]{2}):([0-9]{2}):([0-9]{2}) ([+-])([0-9]{2})([0-9]{2})"
)


@dataclass(frozen=True, slots=True)
class PasswordLogin:
    """Log in with a username and a password.

    They go with ``LOGIN`` when both are ASCII and the server doesn't announce
    ``LOGINDISABLED``. Otherwise they go with ``AUTHENTICATE PLAIN``, in UTF-8, which the server
    must then offer.

    Attributes:
        username: The login name.
        password: The password, which the repr leaves out.
    """

    username: str
    password: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class SaslLogin:
    """Log in with ``AUTHENTICATE`` and a SASL mechanism, such as XOAUTH2 for OAuth (#26).

    Attributes:
        mechanism: The mechanism, such as ``"XOAUTH2"``. The server must offer it as
            ``AUTH=<mechanism>``.
        respond: Called with each challenge the server sends, decoded from base64. It returns
            the response, which is base64-encoded for it, or None to cancel. It shouldn't
            raise, because the login can't tell what it raises from imaplib's own errors: a
            ``ValueError`` reads as a reply that couldn't be read, and an ``OSError`` or an
            imaplib error as the connection failing or the server refusing the login. Anything
            else is replaced as any unexpected exception during the login is: an ``Exception``
            by a :class:`RuntimeError` that names only its type, and control flow, such as a
            ``KeyboardInterrupt``, by a fresh one of its kind. The repr leaves it out.
    """

    mechanism: str
    respond: Callable[[bytes], bytes | str | None] = field(repr=False)


def verified_context(cafile: str | os.PathLike[str] | None = None) -> ssl.SSLContext:
    """Make a TLS context that verifies the server's certificate and host name.

    Args:
        cafile: A file of CA certificates to trust instead of the system's, such as the Dovecot
            test harness's own CA. None trusts the system's.

    Returns:
        The context: TLS 1.2 or later, with the certificate and the host name checked.
    """
    return ssl.create_default_context(cafile=cafile)


def _verifies(context: object) -> bool:
    """Say whether a TLS context checks the server's certificate and host name.

    Only an ``ssl.SSLContext`` itself counts: a subclass or another object could report both
    checks and make neither.

    Args:
        context: The context.

    Returns:
        Whether it is an ``ssl.SSLContext`` that requires a valid certificate and checks the
        host name.
    """
    return (
        type(context) is ssl.SSLContext
        and context.verify_mode == ssl.CERT_REQUIRED
        and context.check_hostname
    )


class _Unrecorded:
    """A mixin for an imaplib connection that keeps no record of the lines it sends and reads.

    imaplib keeps the last ten, for ``print_log()`` to show at a debug level this app never sets.
    The ``LOGIN`` line among them holds the password in clear, and imaplib records it before
    sending it, so even a line the guard refuses would stay, while the connection lasts, where
    anything holding the client could reach it (D16). Other lines can hold mail.
    """

    def _log(self, line: str) -> None:
        """Keep nothing, where imaplib would keep the line.

        Args:
            line: The line, which is dropped.
        """


class _PlainConnection(GuardedConnection, _Unrecorded, imap4.IMAP4WithTimeout):
    """A guarded connection that starts in plain text, to be upgraded with STARTTLS."""

    def _simple_command(self, name: str, *args: object) -> tuple[str, list[object]]:
        """Run a command as imaplib does, and leave nothing from before TLS to be read after it.

        A man in the middle can write anything into the plain-text part of the connection
        (RFC 7457). So once STARTTLS succeeds, and before TLS begins:

        - plain text still waiting to be read, which would be read as if it came over TLS,
          ends the connection;
        - untagged replies that came in plain text, such as a forged LIST or FETCH, which
          imaplib would hand to the next command that asks for that kind, are forgotten.

        Args:
            name: The command.
            *args: Its arguments.

        Returns:
            imaplib's reply type and data.

        Raises:
            imaplib.IMAP4.abort: If plain text followed STARTTLS's OK.
        """
        reply = super()._simple_command(name, *args)
        if name == "STARTTLS" and reply[0] == "OK":
            # Read directly, so that if imaplib renamed its buffer this fails rather than
            # passing.
            if any(self._readbuf):
                raise self.abort(
                    "the server sent more after agreeing to STARTTLS, before TLS began"
                )
            self.untagged_responses.clear()
        return reply


class _TLSConnection(GuardedConnection, _Unrecorded, imapclient_tls.IMAP4_TLS):
    """A guarded connection that speaks TLS from the first byte."""


class _WritablePlainConnection(_PlainConnection):
    """A writable connection that starts in plain text, to be upgraded with STARTTLS (#9)."""

    commands = WRITE_COMMANDS


class _WritableTLSConnection(_TLSConnection):
    """A writable connection that speaks TLS from the first byte (#9)."""

    commands = WRITE_COMMANDS


class GuardedIMAPClient(imapclient.IMAPClient):
    """An IMAPClient on a guarded connection, so it can send only what its allowlist names.

    Its connection has a :class:`~mail_archive.core.imap_guard.WireGuard` from the first byte.
    By default that is the read-only allowlist: every IMAPClient method that writes, such as
    ``add_flags``, ``move``, ``expunge``, ``append`` or ``create_folder``, raises
    :class:`~mail_archive.core.imap_guard.ReadOnlyViolation` before anything reaches the server,
    and so does ``select_folder`` unless ``readonly`` is true. It never sends a
    non-synchronizing literal.

    ``writable=True`` gives it the write allowlist instead (#9), for
    :class:`WritableImapSession`. A plain ``EXPUNGE``, ``CLOSE``, and a ``STORE``, ``COPY`` or
    ``MOVE`` by sequence number stay refused, so ``client.expunge()`` and
    ``client.close_folder()`` still raise.

    It accepts IMAPClient's arguments, but :func:`connect` and :func:`connect_writable` are the
    ways to get one, because only they insist on verified TLS before logging in.
    """

    def __init__(self, *args: object, writable: bool = False, **kwargs: object) -> None:
        """Connect as IMAPClient does, on a guarded connection.

        Args:
            *args: IMAPClient's arguments.
            writable: Whether the connection takes the write allowlist (#9).
            **kwargs: Its keyword arguments.

        Raises:
            TypeError: If IMAPClient opened its connection without calling
                :meth:`_create_IMAP4`, so that it has no guard. The connection is closed
                unused, before any command but the opening CAPABILITY.
        """
        self._writable = writable
        super().__init__(*args, **kwargs)
        if not isinstance(self._imap, GuardedConnection):
            # IMAPClient builds its connection through a private method this class overrides.
            # Should a release rename it, fail here rather than carry on unguarded.
            with contextlib.suppress(OSError, imaplib.IMAP4.error):
                self._imap.shutdown()
            raise TypeError("IMAPClient opened a connection without the wire guard")
        # IMAPClient sets imaplib's debug level to 5, which makes imaplib format a repr of each
        # reply it reads, whole messages included, only for the logger to drop it.
        self._imap.debug = 0

    def _create_IMAP4(self) -> imaplib.IMAP4:  # noqa: N802 - IMAPClient's name
        """Open the guarded connection that IMAPClient drives.

        Returns:
            A connection with TLS from the start, or in plain text for STARTTLS, guarded by
            the read-only allowlist or, for a writable client, the write one.

        Raises:
            ValueError: If IMAPClient was asked to run a command instead of opening a socket.
        """
        if self.stream:
            raise ValueError("a guarded client connects over a socket, not through a command")
        timeout = self._timeout.connect
        if self.ssl:
            kind = _WritableTLSConnection if self._writable else _TLSConnection
            return kind(self.host, self.port, self.ssl_context, timeout)
        plain = _WritablePlainConnection if self._writable else _PlainConnection
        return plain(self.host, self.port, timeout)

    def has_capability(self, capability: str | bytes) -> bool:
        """Whether the server has a capability, except that LITERAL+ and LITERAL- never count.

        IMAPClient sends a non-synchronizing literal when the server offers LITERAL+. Hiding it
        makes IMAPClient wait for the server to ask for each literal, which the guard requires.

        Args:
            capability: The capability, such as ``"IDLE"``.

        Returns:
            True if the server announced it, and it isn't LITERAL+ or LITERAL-.
        """
        name = capability.encode() if isinstance(capability, str) else capability
        if name.upper() in (b"LITERAL+", b"LITERAL-"):
            return False
        return super().has_capability(capability)


def connect(
    host: str,
    port: int | None = None,
    *,
    login: PasswordLogin | SaslLogin,
    tls: TlsMode = "implicit",
    ssl_context: ssl.SSLContext | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> ReadOnlyImapSession:
    """Connect to an IMAP server over verified TLS, log in, and open a read-only session.

    Args:
        host: The server.
        port: Its port. None means the usual one for ``tls``: 993, or 143 for STARTTLS.
        login: How to log in.
        tls: ``"implicit"`` for TLS from the first byte, or ``"starttls"`` to start TLS on a
            plain connection before logging in.
        ssl_context: How to verify the server. None means :func:`verified_context`, which
            trusts the system's CAs.
        timeout: Seconds to wait to connect, and then for each read or write.

    Returns:
        The logged-in session.

    Raises:
        ValueError: If ``tls`` isn't one of the two modes, or ``ssl_context`` isn't an
            ``ssl.SSLContext`` that verifies the certificate and the host name.
        ImapConnectionError: If the server can't be reached, its certificate doesn't verify, it
            doesn't offer STARTTLS, the connection isn't TLS that verified the server when the
            time comes to log in, or the connection drops. Also if, while logging in, the server
            sends a challenge that isn't base64 or a reply that can't be read, or asks for more
            than PLAIN's one message.
        ImapLoginError: If the server refuses the login, or the login can't be sent: the
            username or password holds a character that no login can carry, which is an
            :class:`~mail_archive.core.imap.ImapLoginUnsendable` (#271); or the login needs
            ``AUTHENTICATE PLAIN`` and the server doesn't offer ``AUTH=PLAIN``, which is an
            :class:`~mail_archive.core.imap.ImapLoginNotOffered` (#153). A login needs it
            when the username or password holds a character outside ASCII, or the server
            announces ``LOGINDISABLED``.
        RuntimeError: If any other ``Exception`` is raised while the login is sent, which is a
            bug, such as a refusal by the guard. It names only the type of what was raised,
            whose traceback holds the login. Control flow, such as Ctrl-C's
            ``KeyboardInterrupt`` or a ``SystemExit``, is raised afresh as its own kind instead.
    """
    return _connect(
        ReadOnlyImapSession,
        host,
        port,
        login=login,
        tls=tls,
        ssl_context=ssl_context,
        timeout=timeout,
        writable=False,
    )


def connect_writable(
    host: str,
    port: int | None = None,
    *,
    login: PasswordLogin | SaslLogin,
    tls: TlsMode = "implicit",
    ssl_context: ssl.SSLContext | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> WritableImapSession:
    """Connect as :func:`connect` does, but open a session that may also change mail (#9).

    This is the separate factory D9 asks for: only the TUI's write actions call it, and sync
    and archive can't reach it, so nothing automatic writes to a server. Its connection is
    guarded by the write allowlist
    (:data:`~mail_archive.core.imap_guard.WRITE_COMMANDS`), which still refuses a plain
    ``EXPUNGE``, ``CLOSE``, and any ``STORE``, ``COPY`` or ``MOVE`` by sequence number.

    Args:
        host: The server.
        port: Its port. None means the usual one for ``tls``.
        login: How to log in.
        tls: ``"implicit"`` or ``"starttls"``.
        ssl_context: How to verify the server. None means :func:`verified_context`.
        timeout: Seconds to wait to connect, and then for each read or write.

    Returns:
        The logged-in writable session.

    Raises:
        ValueError: As :func:`connect` raises it.
        ImapConnectionError: As :func:`connect` raises it.
        ImapLoginError: As :func:`connect` raises it.
        RuntimeError: As :func:`connect` raises it.
    """
    return _connect(
        WritableImapSession,
        host,
        port,
        login=login,
        tls=tls,
        ssl_context=ssl_context,
        timeout=timeout,
        writable=True,
    )


def _connect[S: ReadOnlyImapSession](
    kind: Callable[[GuardedIMAPClient], S],
    host: str,
    port: int | None,
    *,
    login: PasswordLogin | SaslLogin,
    tls: TlsMode,
    ssl_context: ssl.SSLContext | None,
    timeout: float,
    writable: bool,
) -> S:
    """Connect over verified TLS, log in, and hand the client to a session class.

    Args:
        kind: The session class to build, which takes the logged-in client.
        host: The server.
        port: Its port, or None for the usual one for ``tls``.
        login: How to log in.
        tls: How the connection is encrypted.
        ssl_context: How to verify the server, or None for :func:`verified_context`.
        timeout: Seconds to wait to connect, and then for each read or write.
        writable: Whether the connection takes the write allowlist.

    Returns:
        The session.

    Raises:
        ValueError: If ``tls`` or ``ssl_context`` is refused.
        ImapError: As :func:`connect` documents.
    """
    if tls not in DEFAULT_PORTS:
        raise ValueError(f"tls must be 'implicit' or 'starttls', not {tls!r}")
    if ssl_context is None:
        ssl_context = verified_context()
    elif not _verifies(ssl_context):
        raise ValueError(
            "the TLS context must be an ssl.SSLContext that verifies the server's certificate "
            "and host name; mail-archive never skips either check"
        )
    if port is None:
        port = DEFAULT_PORTS[tls]
    where = f"{host}:{port}"
    try:
        client = GuardedIMAPClient(
            host,
            port,
            ssl=tls == "implicit",
            ssl_context=ssl_context,
            timeout=imapclient.SocketTimeout(connect=timeout, read=timeout),
            writable=writable,
        )
    except (OSError, imaplib.IMAP4.error) as error:
        raise ImapConnectionError(f"couldn't connect to {where}: {_reason(error)}") from error
    try:
        if tls == "starttls":
            _start_tls(client, ssl_context, where)
        sock = client.socket()
        if not (isinstance(sock, ssl.SSLSocket) and _verifies(sock.context)):
            # Checked, not assumed: the login goes only over TLS that checked the server, and
            # what counts is the context that wrapped the socket, not the one passed in.
            raise ImapConnectionError(
                f"the connection to {where} isn't TLS that verified the server's certificate "
                "and host name, so no login is sent"
            )
        _log_in(client, login, where)
        session = kind(client)
    except BaseException:
        _close(client)
        raise
    logger.info(
        "logged in to %s, with %s%s",
        where,
        "TLS" if tls == "implicit" else "STARTTLS",
        ", for writing" if writable else "",
    )
    return session


def _start_tls(client: GuardedIMAPClient, ssl_context: ssl.SSLContext, where: str) -> None:
    """Upgrade a plain connection with STARTTLS, or refuse to go on without it.

    Args:
        client: The client, connected in plain text.
        ssl_context: How to verify the server.
        where: ``host:port``, for messages.

    Raises:
        ImapConnectionError: If the server doesn't offer STARTTLS, or TLS fails.
    """
    try:
        offered = client.has_capability("STARTTLS")
        if offered:
            client.starttls(ssl_context)
    except (OSError, imaplib.IMAP4.error) as error:
        raise ImapConnectionError(f"couldn't start TLS with {where}: {_reason(error)}") from error
    if not offered:
        raise ImapConnectionError(
            f"{where} doesn't offer STARTTLS, so mail-archive won't log in: the password would "
            "cross the network unencrypted"
        )


def _log_in(client: GuardedIMAPClient, login: PasswordLogin | SaslLogin, where: str) -> None:
    """Log in with a password or a SASL mechanism.

    A password goes with ``LOGIN`` when the username and the password are both ASCII, and the
    server doesn't announce ``LOGINDISABLED``: a client must not send ``LOGIN`` then (RFC 9051,
    section 6.2.3). Otherwise it goes as a :class:`SaslLogin` with ``AUTHENTICATE PLAIN``
    (:class:`_Plain`), so the guard passes its message only after the server's challenge, and only
    as base64. What counts is what the server announces once TLS is up: a server can announce
    ``LOGINDISABLED`` in plain text and drop it after STARTTLS.

    IMAPClient reports every imaplib error from the login as a refused login. The server refused
    it only if the error came before imaplib moved from NONAUTH to AUTH, which it does once the
    server accepts the login. After that, if the reply carried no capabilities, imaplib asks for
    them, and an answer it can't use, such as only the tagged OK, is a reply that couldn't be
    read. A dropped connection is a failed one, before or after.

    The errors are raised outside the ``except`` blocks, so none of them chains an exception
    whose traceback saw the password. An exception this doesn't expect while the login is sent,
    such as a refusal by the guard, comes up through imaplib's frames, and their locals hold the
    login: for ``LOGIN``, the password itself, which Textual's crash screen would show. So a fresh
    exception is raised in its place, from which none of those frames can be reached
    (:func:`_replacement`): for a bug, a ``RuntimeError`` that names only its type; for control
    flow, a fresh one of the same kind, so that Ctrl-C still stops the program, and an exit
    still exits. So is anything raised while an error from the login is handled, such as Ctrl-C
    as its message is read, which would chain that error.

    Args:
        client: The client, connected over TLS.
        login: How to log in.
        where: ``host:port``, for messages.

    Raises:
        ImapLoginNotOffered: If the server doesn't offer the mechanism the login needs, so that
            nothing of it is sent (#153).
        ImapLoginUnsendable: If the username or password holds a character that mail-archive
            can't send, so that nothing of it is sent either (#271).
        ImapLoginError: If the server refuses.
        ImapConnectionError: If the connection fails while logging in, or the server sends a
            challenge that isn't base64 or a reply that can't be read, or asks for more than
            PLAIN's one message.
        RuntimeError: If any other ``Exception`` is raised while the login is sent, which is a
            bug.
        KeyboardInterrupt: If Ctrl-C interrupts the login while it is sent.
        SystemExit: If something asks to exit while the login is sent, such as a signal
            handler. Only an int status is kept.
    """
    offered = _announced(client, where)
    plain: _Plain | None = None
    why = ""  # Why a password can't go with LOGIN, for the error if the server lacks PLAIN.
    if isinstance(login, PasswordLogin):
        if not (login.username.isascii() and login.password.isascii()):
            why = "the username or password holds a character outside ASCII, which LOGIN can't send"
        elif b"LOGINDISABLED" in offered:
            why = (
                "it disables LOGIN (LOGINDISABLED), the only other way mail-archive can send a "
                "password"
            )
        elif _CONTROL.search(login.username.encode("ascii")) or _CONTROL.search(
            login.password.encode("ascii")
        ):
            # IMAP allows other control characters in a quoted string, but the guard passes only
            # printable ASCII and tab, and would end the session halfway through the login.
            raise ImapLoginUnsendable(_UNSENDABLE)
        if why:
            if _NOT_PLAIN.search(login.username) or _NOT_PLAIN.search(login.password):
                raise ImapLoginUnsendable(_UNSENDABLE_PLAIN)
            plain = _Plain(login)
            login = SaslLogin("PLAIN", plain)
    if isinstance(login, SaslLogin):
        mechanism = login.mechanism.upper()
        needs = f"AUTH={mechanism}"
        if needs.encode() not in offered:
            # The server's configuration, not the password: nothing is sent (#153).
            if plain is not None:
                raise ImapLoginNotOffered(
                    f"{where} doesn't offer AUTH=PLAIN, so mail-archive can't log in: {why}",
                    needs=needs,
                )
            raise ImapLoginNotOffered(f"{where} doesn't offer the {mechanism} login", needs=needs)
    refused = garbled = unreadable = failed = None
    unexpected: type[BaseException] | None = None
    status: int | None = None  # An exit's status.
    # imaplib's state before the login. A server that greets with PREAUTH puts it in AUTH
    # already, and imaplib then won't send the login.
    before = client._imap.state
    try:
        try:
            if isinstance(login, PasswordLogin):
                client.login(login.username, login.password)
            else:
                client.sasl_login(login.mechanism, login.respond)
        except LoginError as error:
            if isinstance(error.__context__, imaplib.IMAP4.abort):
                # IMAPClient reports every imaplib error as a refused login, a dropped
                # connection included. Only the reason is kept: the abort's traceback holds
                # imaplib's frames, and with them the login.
                failed = _reason(error.__context__)
            elif before == "NONAUTH" and client._imap.state == "AUTH":
                # imaplib moves to AUTH only once the server accepts the login. Then, if the
                # reply carried no capabilities, it asks for them, so this is an answer to that
                # it couldn't use, such as only the tagged OK.
                unreadable = True
            else:
                refused = str(error)
        except binascii.Error:
            # imaplib decodes each challenge before the mechanism sees it.
            garbled = True
        except ValueError:
            # For a password, which was checked before anything was sent, this can only be
            # imaplib failing to read a reply, such as a literal whose size has too many digits
            # for int().
            unreadable = True
        except (OSError, imaplib.IMAP4.error) as error:
            failed = _reason(error)
    except BaseException as error:
        # A refusal by the guard, another bug, Ctrl-C, or an exit, from the login; or one raised
        # in a handler above, such as Ctrl-C while it reads an error, which chains that error.
        # Only the type is kept, and an exit's status, since the traceback, or the chained
        # error's, holds imaplib's frames, and with them the login.
        unexpected = type(error)
        if isinstance(error, SystemExit) and error.code is not None:
            # A code that isn't an int is a message, which could hold anything; it exits with 1.
            status = int(error.code) if isinstance(error.code, int) else 1
    if unexpected is not None:
        raise _replacement(unexpected, status, where)
    if plain is not None and plain.canceled:
        # The server broke PLAIN's one-message rule, so the login failed, whatever the server
        # said after the cancel.
        raise ImapConnectionError(
            f"{where} asked for more than PLAIN's one message, so mail-archive canceled the login"
        )
    if refused is not None:
        raise ImapLoginError(f"{where} refused the login: {refused}")
    if garbled:
        raise ImapConnectionError(f"{where} sent a login challenge that isn't base64")
    if unreadable:
        raise ImapConnectionError(f"couldn't read a reply from {where} while logging in")
    if failed is not None:
        raise ImapConnectionError(f"the connection to {where} failed while logging in: {failed}")


def _replacement(kind: type[BaseException], status: int | None, where: str) -> BaseException:
    """Make what the login raises in place of an exception it didn't expect.

    That exception's traceback holds imaplib's frames, and with them the login, so nothing of it
    is kept but its type, and an exit's status.

    Args:
        kind: The type of what was raised.
        status: For a ``SystemExit``, its code if that was an int or None, else 1, the status a
            message exits with.
        where: ``host:port``, for messages.

    Returns:
        For an ``Exception``, which is a bug, a ``RuntimeError`` that names the type. Anything
        else is control flow, so it gets a fresh one of the same kind: a ``KeyboardInterrupt``
        that says the login was interrupted, a ``SystemExit`` with the status, or, such as for
        asyncio's ``CancelledError``, one built with no arguments.
    """
    if issubclass(kind, Exception):
        return RuntimeError(
            f"logging in to {where} failed with {kind.__qualname__}, a bug in mail-archive; its "
            "details are left out, because its traceback holds the login"
        )
    if issubclass(kind, KeyboardInterrupt):
        return KeyboardInterrupt(f"interrupted while logging in to {where}")
    if issubclass(kind, SystemExit):
        return SystemExit(status)
    return kind()


class _Plain:
    """Answers ``AUTHENTICATE PLAIN``'s challenge with its one message (RFC 4616).

    The message is an empty authorization identity, a NUL, the username, a NUL and the password,
    all in UTF-8. It is made only when the server asks for it, and goes straight to imaplib,
    which sends it in base64. PLAIN has one step, so a second challenge is answered with None,
    which imaplib sends as ``*`` to cancel the login.

    Attributes:
        canceled: Whether a second challenge came, so the login was canceled.
    """

    def __init__(self, login: PasswordLogin) -> None:
        """Answer for a username and password.

        Args:
            login: The username and password, neither holding a NUL or a lone surrogate.
        """
        self._login = login
        self._answered = False
        self.canceled = False

    def __call__(self, challenge: bytes) -> bytes | None:
        """Answer a challenge from the server.

        Args:
            challenge: The challenge, decoded from base64, which PLAIN doesn't read.

        Returns:
            The message the first time, and None after that, which cancels the login.
        """
        if self._answered:
            self.canceled = True
            return None
        self._answered = True
        return b"\0" + self._login.username.encode() + b"\0" + self._login.password.encode()


def _announced(client: GuardedIMAPClient, where: str) -> frozenset[bytes]:
    """Return what the server announces before login, such as ``AUTH=PLAIN``.

    After STARTTLS, IMAPClient asks the server again, over TLS, so this can fail like any
    command. With implicit TLS, the greeting's list counts.

    Args:
        client: The client, connected over TLS and not logged in.
        where: ``host:port``, for messages.

    Returns:
        The capabilities, in uppercase.

    Raises:
        ImapConnectionError: If the connection fails while asking, or the reply can't be read.
        AttributeError: If anything but IMAPClient's own code raises one, such as a bug in the
            guard. One that IMAPClient raises reading the reply is an ``ImapConnectionError``.
    """
    try:
        return frozenset(client.capabilities())
    except (OSError, imaplib.IMAP4.error) as error:
        raise ImapConnectionError(
            f"the connection to {where} failed while logging in: {_reason(error)}"
        ) from error
    except ValueError, LookupError, TypeError:
        pass  # IMAPClient couldn't read the reply.
    except AttributeError as error:
        if not _raised_by_imapclient(error):
            raise  # Not a reply IMAPClient couldn't read: a bug, such as in the guard.
        # IMAPClient couldn't read the reply, such as a tagged OK without the CAPABILITY line.
    raise ImapConnectionError(f"couldn't read the capabilities {where} announced while logging in")


def _reason(error: BaseException) -> str:
    """Say why a connection failed, in a few words.

    Args:
        error: What was raised.

    Returns:
        The reason, such as "its certificate didn't verify: Hostname mismatch".
    """
    if isinstance(error, ssl.SSLCertVerificationError):
        return f"its certificate didn't verify: {error.verify_message}"
    if isinstance(error, TimeoutError):
        return "it timed out"
    return str(error) or type(error).__name__


def _raised_by_imapclient(error: BaseException) -> bool:
    """Tell whether IMAPClient's own code raised an exception, rather than code it ran.

    IMAPClient raises ``AttributeError`` for some replies it can't read: given a CAPABILITY
    reply of only the tagged OK, it calls ``upper()`` on None. The frame that raised the
    exception tells whose it is, so one from mail-archive's code, the guard's included, which
    runs inside IMAPClient's commands, isn't taken for the server's fault.

    Args:
        error: The exception, as caught.

    Returns:
        True if the innermost frame of its traceback runs code from the ``imapclient`` package.
    """
    trace = error.__traceback__
    if trace is None:
        return False
    while trace.tb_next is not None:
        trace = trace.tb_next
    module = trace.tb_frame.f_globals.get("__name__", "")
    return module.partition(".")[0] == "imapclient"


def _close(client: GuardedIMAPClient) -> None:
    """Close a client's connection without logging out, ignoring any error.

    Args:
        client: The client.
    """
    with contextlib.suppress(OSError, imaplib.IMAP4.error):
        client.shutdown()


def _tagged(connection: imaplib.IMAP4, tag: bytes) -> tuple[str, list[object]] | None:
    """Take a command's tagged reply, once it has come.

    Args:
        connection: The connection.
        tag: The command's tag.

    Returns:
        Its kind and data, or None while it hasn't come; imaplib keeps waiting for it then.
    """
    reply = connection.tagged_commands.get(tag)
    if reply is not None:
        del connection.tagged_commands[tag]
    return reply


def _changed(connection: imaplib.IMAP4) -> bool:
    """Whether the server has reported a change to the open folder since it was opened.

    Args:
        connection: The connection.

    Returns:
        True if imaplib holds an untagged EXISTS, EXPUNGE, FETCH or VANISHED.
    """
    return any(kind in connection.untagged_responses for kind in _CHANGES)


def _consume_changes(connection: imaplib.IMAP4) -> bool:
    """Say whether the server reported a change, and forget the reports, so the next IDLE
    waits for a new one.

    Args:
        connection: The connection.

    Returns:
        True if it reported one.
    """
    changed = _changed(connection)
    for kind in _CHANGES:
        connection.untagged_responses.pop(kind, None)
    return changed


class _Unreadable(ValueError):
    """A reply from the server doesn't have the shape IMAP gives it."""


class ReadOnlyImapSession:
    """An :class:`~mail_archive.core.imap.ImapSession` on a real server, which can't change it.

    It implements the protocol, which documents each method, over a
    :class:`GuardedIMAPClient`. Open one with :func:`connect`.
    """

    def __init__(self, client: GuardedIMAPClient) -> None:
        """Take over a logged-in client. Use :func:`connect` instead.

        It reads the server's capabilities, and enables CONDSTORE if the server offers it.

        Args:
            client: The client, logged in.

        Raises:
            TypeError: If the client isn't a :class:`GuardedIMAPClient`, or its connection has
                no guard.
            ImapConnectionError: If the connection fails.
            ImapCommandError: If the server refuses ``ENABLE``.
        """
        if not isinstance(client, GuardedIMAPClient) or not isinstance(
            client._imap, GuardedConnection
        ):
            raise TypeError("a read-only session needs a GuardedIMAPClient on a guarded connection")
        self._client = client
        self._closed = False
        self._aborted = False  # Set by abort(), from any thread.
        self._selected: str | None = None
        # Each folder's name as the server sent it in LIST, so commands spell it the same way.
        self._wire_names: dict[str, bytes] = {}
        # Names that the last LIST gave to more than one folder, so commands can't use them.
        self._ambiguous: set[str] = set()
        # Folder names pass through IMAPClient as the server spells them; this class decodes.
        client.folder_encode = False
        names = self._call(client.capabilities)
        self._capabilities = frozenset(_text(name).upper() for name in names)
        self._condstore = "CONDSTORE" in self._capabilities
        self._gmail = "X-GM-EXT-1" in self._capabilities
        if self._condstore and "ENABLE" in self._capabilities:
            self._call(lambda: client.enable("CONDSTORE"))

    def capabilities(self) -> frozenset[str]:
        """Return what the server announced after login, sending nothing.

        Returns:
            Capability names in uppercase.
        """
        self._require_open()
        return self._capabilities

    def list_folders(self) -> list[FolderInfo]:
        """List every folder, with ``LIST "" "*"``.

        A folder listed twice under the same name, byte for byte, is one folder, and listed
        once. But two folders can have names that decode alike, such as ``&2AA-``, which isn't
        valid modified UTF-7 and so is read as written, and ``&-2AA-``. Both are listed, with a
        warning, and until a LIST no longer shows both, a command naming them raises
        :class:`ImapCommandError` rather than pick one.

        INBOX in two spellings, such as ``INBOX`` and ``Inbox``, is listed twice too, with a
        warning. INBOX still opens, since any spelling of it names INBOX (RFC 3501, section
        5.1). But a server that breaks that rule can keep a folder ``Inbox`` apart from INBOX,
        which nothing here could open, so both reach sync, whose check for repeated names then
        completes no sweep.

        Returns:
            The folders, as the server listed them.
        """
        rows = self._call(self._client.list_folders)
        folders = []
        listed: dict[str, bytes] = {}
        sent: set[bytes] = set()
        ambiguous: set[str] = set()
        inboxes: list[bytes] = []
        for attributes, delimiter, wire in rows:
            raw = wire.encode() if isinstance(wire, str) else wire
            if raw in sent:
                continue  # The same folder, listed again.
            sent.add(raw)
            name = _folder_name(wire)
            if name == "INBOX":
                inboxes.append(raw)  # Commands send INBOX however LIST spells it (_wire_name).
            elif listed.setdefault(name, raw) != raw:
                ambiguous.add(name)
            folders.append(
                FolderInfo(
                    name=name,
                    delimiter=None if delimiter is None else _text(delimiter),
                    attributes=frozenset(_text(attribute) for attribute in attributes or ()),
                )
            )
        if len(inboxes) > 1:
            logger.warning(
                "the server lists INBOX under %d spellings, %s; INBOX opens, but no sweep can "
                "complete while the server lists more than one, so rename the folder that isn't "
                "INBOX in another mail client",
                len(inboxes),
                ", ".join(safe_line(_text(raw)) for raw in inboxes),
            )
        for name in sorted(ambiguous):
            logger.warning(
                "the server lists more than one folder named %s; they can't be told apart, so "
                "neither can be opened until one is renamed in another mail client",
                safe_line(name),
            )
        self._wire_names.update(listed)
        self._ambiguous = ambiguous
        return folders

    def status(self, folder: str) -> FolderStatus:
        """Read a folder's counters with ``STATUS``.

        Only the reply that names this folder counts, so an unsolicited STATUS for another one
        can't stand in for it.

        Args:
            folder: The folder's name.

        Returns:
            The counters.
        """
        self._require_open()
        wire = self._wire_name(folder)
        items = ["MESSAGES", "UIDNEXT", "UIDVALIDITY"]
        if self._condstore:
            items.append("HIGHESTMODSEQ")
        reply = self._call(
            lambda: _status_reply(
                self._command("STATUS", _quoted(wire), f"({' '.join(items)})", reply="STATUS"),
                wire,
            )
        )
        return FolderStatus(
            messages=_count(reply, b"MESSAGES"),
            uidnext=_count(reply, b"UIDNEXT"),
            uidvalidity=_count(reply, b"UIDVALIDITY"),
            highest_modseq=_count(reply, b"HIGHESTMODSEQ") if self._condstore else None,
        )

    def examine(self, folder: str) -> SelectInfo:
        """Open a folder read-only with ``EXAMINE``.

        Under CONDSTORE a server must report the folder's HIGHESTMODSEQ, or NOMODSEQ. If it
        reports neither, the folder is opened once more, and that answer stands.

        Args:
            folder: The folder's name.

        Returns:
            What the server said about it.
        """
        self._require_open()
        wire = self._wire_name(folder)
        self._selected = None
        reply = self._call(lambda: self._client.select_folder(wire, readonly=True))
        if self._condstore and not {b"HIGHESTMODSEQ", b"NOMODSEQ"} & reply.keys():
            # Dovecot starts keeping a folder's mod-sequences the first time it is opened with
            # CONDSTORE, but that first reply leaves them out. The next one reports them.
            reply = self._call(lambda: self._client.select_folder(wire, readonly=True))
        info = SelectInfo(
            exists=_count(reply, b"EXISTS"),
            uidvalidity=_count(reply, b"UIDVALIDITY"),
            uidnext=_count(reply, b"UIDNEXT", required=False),
            highest_modseq=(
                None if b"NOMODSEQ" in reply else _count(reply, b"HIGHESTMODSEQ", required=False)
            ),
            read_only=b"READ-ONLY" in reply,
        )
        # The folder's state as it opened, which no later IDLE may take for a change.
        for kind in _CHANGES:
            self._client._imap.untagged_responses.pop(kind, None)
        self._selected = folder
        return info

    def search_all_uids(self) -> list[int]:
        """List every UID in the open folder, with ``UID SEARCH ALL``.

        With ESEARCH the reply holds ranges, which stay short for a big folder.

        Returns:
            The UIDs, ascending.
        """
        self._require_open()
        self._require_selected()
        if "ESEARCH" in self._capabilities:
            data = self._call(
                lambda: self._command("UID", "SEARCH", "RETURN", "(ALL)", "ALL", reply="ESEARCH")
            )
            return _esearch_uids(data)
        data = self._call(lambda: self._command("UID", "SEARCH", "ALL", reply="SEARCH"))
        return sorted(_search_uids(data))

    def search_uids(self, uids: Iterable[int]) -> list[int]:
        """Say which of some UIDs the open folder holds, with ``UID SEARCH UID <set>``.

        A long set is searched in batches, as a fetch is; with ESEARCH the reply holds ranges.

        Args:
            uids: The UIDs.

        Returns:
            Those the folder holds, ascending. A UID the reply names that wasn't asked about is
            left out.
        """
        wanted = _wanted(uids)
        self._require_open()
        if not wanted:
            return []
        self._require_selected()
        found: set[int] = set()
        for batch in _uid_batches(wanted):
            if "ESEARCH" in self._capabilities:
                data = self._call(
                    functools.partial(
                        self._command,
                        "UID",
                        "SEARCH",
                        "RETURN",
                        "(ALL)",
                        "UID",
                        _uid_set(batch),
                        reply="ESEARCH",
                    )
                )
                found.update(_esearch_uids(data))
            else:
                data = self._call(
                    functools.partial(
                        self._command, "UID", "SEARCH", "UID", _uid_set(batch), reply="SEARCH"
                    )
                )
                found.update(_search_uids(data))
        return sorted(found.intersection(wanted))

    def fetch_headers(self, uids: Iterable[int]) -> list[HeaderRow]:
        """Fetch what sync caches about some messages in the open folder.

        Args:
            uids: The UIDs.

        Returns:
            One row per message found, ascending by UID.
        """
        items = [
            "FLAGS",
            "INTERNALDATE",
            "RFC822.SIZE",
            "ENVELOPE",
            "BODYSTRUCTURE",
            _HEADER_FIELDS_ITEM,
        ]
        if self._gmail:
            items += _GMAIL_ITEMS
        return self._rows(_wanted(uids), items, self._header_row)

    def fetch_identities(self, uids: Iterable[int]) -> list[IdentityRow]:
        """Fetch only what identifies some messages in the open folder: the minimal fetch.

        Args:
            uids: The UIDs.

        Returns:
            One row per message found, ascending by UID.
        """
        items = ["RFC822.SIZE", _HEADER_ITEM]
        if self._gmail:
            items += ["X-GM-MSGID", "X-GM-THRID"]
        return self._rows(_wanted(uids), items, self._identity_row)

    def fetch_flags(self, uids: Iterable[int]) -> list[FlagRow]:
        """Fetch some messages' flags in the open folder.

        Args:
            uids: The UIDs.

        Returns:
            One row per message found, ascending by UID.
        """
        return self._rows(_wanted(uids), self._flag_items(), self._flag_row)

    def fetch_changed_since(self, modseq: int) -> list[FlagRow]:
        """Fetch the flags of messages that changed after a mod-sequence (CONDSTORE).

        Args:
            modseq: The mod-sequence; 0 or more.

        Returns:
            One row per changed message, ascending by UID.

        Raises:
            ValueError: If ``modseq`` is negative.
            ImapCommandError: If the server lacks CONDSTORE, or no folder is open.
        """
        if modseq < 0:
            raise ValueError(f"a mod-sequence can't be negative: {modseq}")
        self._require_open()
        if not self._condstore:
            raise ImapCommandError("CHANGEDSINCE needs CONDSTORE, which this server lacks")
        return self._rows(None, self._flag_items(), self._flag_row, f"CHANGEDSINCE {modseq}")

    def fetch_messages(self, uids: Iterable[int]) -> list[RawMessage]:
        """Fetch whole messages from the open folder, byte for byte, with ``BODY.PEEK[]``.

        Args:
            uids: The UIDs.

        Returns:
            One message per UID found, ascending.
        """
        return self._rows(_wanted(uids), ["FLAGS", "RFC822.SIZE", "BODY.PEEK[]"], _raw_message)

    def idle(self, seconds: float, *, interrupt: Callable[[], bool] | None = None) -> bool:
        """Wait for the open folder to change, with ``IDLE``, for at most some time.

        A change the server reported during an earlier command, since the folder was opened,
        returns at once, with no ``IDLE``. A server that ends the ``IDLE`` itself, with its
        tagged reply, gets no ``DONE``.

        Args:
            seconds: The most time to wait.
            interrupt: Asked, about once a second, whether to end the wait early.

        Returns:
            True if the server reported a change.
        """
        self._require_open()
        self._require_selected()
        if "IDLE" not in self._capabilities:
            raise ImapCommandError("the server doesn't offer IDLE")
        return self._call(lambda: self._idle(time.monotonic() + seconds, interrupt))

    def abort(self) -> None:
        """Have the session close its connection, without logging out; any thread may ask.

        Only the thread using the session closes the connection, so nothing touches the socket
        while another thread reads it: an ``IDLE`` ends within :data:`IDLE_CHECK_SECONDS`, a
        command waiting on the server ends once its reply comes or its timeout passes, and every
        later call closes the connection and raises, :meth:`logout` without sending ``LOGOUT``.
        """
        self._aborted = True

    def logout(self) -> None:
        """Send ``LOGOUT`` and close the connection; again, it does nothing.

        Raises:
            ImapConnectionError: If ``LOGOUT`` fails. The connection is closed either way.
        """
        if self._closed:
            return
        if self._aborted:
            self._drop()
            return
        self._closed = True
        self._selected = None
        try:
            self._client.logout()
        except (OSError, imaplib.IMAP4.error) as error:
            _close(self._client)
            raise ImapConnectionError(f"LOGOUT failed: {_reason(error)}") from error

    def __enter__(self) -> Self:
        """Use the session in a ``with`` block, which logs out at the end.

        Returns:
            The session.
        """
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Log out, ignoring any IMAP error, since the session is over either way.

        Args:
            exc_type: The type of the exception that ended the block, if any.
            exc: That exception, if any.
            traceback: Its traceback, if any.
        """
        with contextlib.suppress(ImapError):
            self.logout()

    def _require_open(self) -> None:
        """Refuse to go on once the session is over.

        Raises:
            ImapConnectionError: If the session logged out, or its connection is gone.
        """
        if self._closed:
            raise ImapConnectionError("the session has logged out, or its connection is gone")

    def _require_selected(self) -> None:
        """Refuse a search or fetch when no folder is open, without asking the server.

        Raises:
            ImapCommandError: If no folder is open.
        """
        if self._selected is None:
            raise ImapCommandError("no folder is open: examine() one first")

    def _call[T](self, action: Callable[[], T]) -> T:
        """Run something that talks to the server, turning its errors into session errors.

        An ``AttributeError`` counts as a reply that can't be read only when IMAPClient's own
        code raised it (:func:`_raised_by_imapclient`), as it does for a CAPABILITY reply of
        only the tagged OK. One raised anywhere else stays an ``AttributeError``: from this
        module, or from the guard, which runs inside IMAPClient's commands, it is a bug in
        mail-archive, and isn't taken for the server's fault.

        Args:
            action: What to run.

        Returns:
            What it returns.

        Raises:
            ImapConnectionError: If the connection fails, the server breaks the protocol, or a
                reply can't be read. The session is over.
            ImapCommandError: If the server refuses a command with a tagged ``NO`` or ``BAD``,
                or a command can't be sent. The session goes on.
            ReadOnlyViolation: If the guard refuses something. The session is over.
            AttributeError: If anything but IMAPClient's own code raises one, such as a bug in
                mail-archive. The session is over.
        """
        self._require_open()
        if self._aborted:
            self._drop()
            raise ImapConnectionError("the connection was closed, as asked")
        try:
            return action()
        except ProtocolError as error:
            self._drop()
            raise ImapConnectionError(f"the server broke the IMAP protocol: {error}") from error
        except imaplib.IMAP4.abort as error:
            self._drop()
            raise ImapConnectionError(str(error)) from error
        except imaplib.IMAP4.error as error:
            if self._unanswered():
                # The command never got its tagged reply, as when a line was too long to
                # read: whatever is left of the reply would be read as the next one's.
                self._drop()
                raise ImapConnectionError(str(error)) from error
            raise ImapCommandError(str(error)) from error
        except OSError as error:
            self._drop()
            raise ImapConnectionError(_reason(error)) from error
        except ImapError:
            raise  # This class's own check, already the right kind of error.
        except ValueError, LookupError, TypeError:
            # IMAPClient couldn't read a reply, such as [UIDVALIDITY abc].
            self._drop()
            raise ImapConnectionError("the server sent a reply that couldn't be read") from None
        except AttributeError as error:
            self._drop()
            if not _raised_by_imapclient(error):
                raise  # Not a reply IMAPClient couldn't read: a bug, such as in the guard.
            # IMAPClient couldn't read a reply, such as a CAPABILITY reply of only the tagged OK.
            raise ImapConnectionError("the server sent a reply that couldn't be read") from None
        except BaseException:
            # The guard refused something, the user interrupted, or a bug: either way the
            # connection may be out of step with the server, so it isn't used again.
            self._drop()
            raise

    def _unanswered(self) -> bool:
        """Whether a command sent on the connection is still waiting for its tagged reply.

        Returns:
            True if imaplib holds a tag with no reply.
        """
        return any(reply is None for reply in self._client._imap.tagged_commands.values())

    def _drop(self) -> None:
        """End the session and close its connection, without logging out."""
        self._closed = True
        self._selected = None
        _close(self._client)

    def _command(self, name: str, *args: str, reply: str) -> list[object]:
        """Send a command through imaplib, and collect its untagged replies.

        Args:
            name: The command, such as ``"UID"``.
            *args: Its arguments.
            reply: The kind of untagged reply to collect, such as ``"FETCH"``.

        Returns:
            The replies' data, as imaplib holds it.

        Raises:
            imaplib.IMAP4.error: If the server refuses the command.
        """
        connection = self._client._imap
        kind, data = connection._simple_command(name, *args)
        if kind != "OK":
            said = _text(data[-1]) if data else ""
            raise connection.error(f"{name} {args[0] if args else ''} failed: {kind} {said}")
        return connection._untagged_response(kind, data, reply)[1]

    def _idle(self, deadline: float, interrupt: Callable[[], bool] | None) -> bool:
        """Run an ``IDLE`` through imaplib until a change, the deadline or an interruption.

        Only the wait for a reply to begin is cut into seconds (imaplib's ``start_timeout``),
        so that ``interrupt`` and :meth:`abort` are heeded; the rest of a reply, and the reply
        to ``DONE``, are read with the session's timeout.

        Args:
            deadline: When to end it, by :func:`time.monotonic`.
            interrupt: Asked whether to end it early.

        Returns:
            True if the server reported a change.

        Raises:
            imaplib.IMAP4.error: If the server refuses ``IDLE``, or its ``DONE``.
            imaplib.IMAP4.abort: If the server says ``BYE``, the connection ends, or
                :meth:`abort` was called.
        """
        connection = self._client._imap
        if _changed(connection):
            return _consume_changes(connection)
        tag = connection._command("IDLE")
        while connection._get_response() is not None:  # Until "+ idling", or a refusal.
            connection._check_bye()
            ended = _tagged(connection, tag)
            if ended is not None:
                said = _text(ended[1][-1]) if ended[1] else ""
                raise connection.error(f"IDLE failed: {ended[0]} {said}")
        while not _changed(connection):
            if self._aborted:
                raise connection.abort("the connection was closed, as asked")
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (interrupt is not None and interrupt()):
                break
            try:
                connection._get_response(start_timeout=min(remaining, IDLE_CHECK_SECONDS))
            except connection._responsetimeout:
                continue
            connection._check_bye()
            ended = _tagged(connection, tag)
            if ended is not None:  # The server ended the IDLE itself: no DONE.
                if ended[0] != "OK":
                    raise connection.error(f"IDLE ended: {ended[0]}")
                return _consume_changes(connection)
        if self._aborted:
            raise connection.abort("the connection was closed, as asked")
        self._client._idle_tag = tag  # IMAPClient's DONE answers the IDLE with this tag.
        self._client.idle_done()
        return _consume_changes(connection)

    def _wire_name(self, folder: str) -> bytes:
        """Spell a folder's name as the server does.

        Args:
            folder: The folder's name, decoded.

        Returns:
            The name as LIST gave it, or else encoded in modified UTF-7.

        Raises:
            ImapCommandError: If the name can't be sent, because the server listed it in raw
                8-bit bytes or with control characters, or under it listed more than one folder.
        """
        if folder.upper() == "INBOX":
            return b"INBOX"
        if folder in self._ambiguous:
            raise ImapCommandError(
                "the server lists more than one folder with this name, so it can't tell which "
                "one is meant; rename one of them in another mail client"
            )
        wire = self._wire_names.get(folder)
        if wire is None:
            wire = imap_utf7.encode(folder)
        if not wire.isascii():
            raise ImapCommandError("the server listed this folder's name in a form it can't take")
        if _CONTROL.search(wire):
            raise ImapCommandError(
                "the server listed this folder's name with control characters, so it can't be "
                "sent back"
            )
        return wire

    def _flag_items(self) -> list[str]:
        """The items a flag fetch asks for.

        Returns:
            ``FLAGS``, with ``MODSEQ`` under CONDSTORE and ``X-GM-LABELS`` on Gmail.
        """
        items = ["FLAGS"]
        if self._condstore:
            items.append("MODSEQ")
        if self._gmail:
            items.append("X-GM-LABELS")
        return items

    def _rows[R](
        self,
        uids: list[int] | None,
        items: list[str],
        build: Callable[[int, dict[bytes, object]], R],
        modifier: str | None = None,
    ) -> list[R]:
        """Fetch items for some messages in the open folder, and build a row for each.

        Args:
            uids: The UIDs, ascending; None for every message, as ``1:*``.
            items: The FETCH items.
            build: Makes a row from a message's UID and its reply.
            modifier: A FETCH modifier, such as ``"CHANGEDSINCE 7"``.

        Returns:
            The rows, ascending by UID. Messages whose reply can't be read are left out.
        """
        self._require_open()
        if uids == []:
            return []
        self._require_selected()
        rows = []
        # One command per batch of UIDs short enough to send (MAX_UID_SET_LENGTH).
        for batch in [None] if uids is None else _uid_batches(uids):
            args = ["1:*" if batch is None else _uid_set(batch), f"({' '.join(items)})"]
            if modifier is not None:
                args.append(f"({modifier})")
            data = self._call(
                functools.partial(self._command, "UID", "FETCH", *args, reply="FETCH")
            )
            for uid, reply in _fetch_replies(data, None if batch is None else set(batch)):
                try:
                    rows.append(build(uid, reply))
                except Exception as error:
                    # Whatever stops one message's reply being read costs only that message. The
                    # log names the problem, never the reply's contents.
                    why = f"no readable {error}" if isinstance(error, _Unreadable) else type(error)
                    logger.warning("left out UID %d, whose reply couldn't be read: %s", uid, why)
        return rows

    def _header_row(self, uid: int, reply: dict[bytes, object]) -> HeaderRow:
        """Build a header row from a FETCH reply.

        Its Message-ID, which its identity uses, is the first Message-ID field in the header
        section, so the section must be whole (:func:`_header_section`). ``ENVELOPE`` reports
        one too, but with two fields the server chooses which, Dovecot the last.

        Args:
            uid: The message's UID.
            reply: Its FETCH items.

        Returns:
            The row.

        Raises:
            _Unreadable: If an item is missing or malformed, the header section included.
        """
        block = _header_section(reply)
        fields = parse_header_fields(block)
        return HeaderRow(
            uid=uid,
            flags=_flags(reply.get(b"FLAGS")),
            internal_date=_internal_date(reply.get(b"INTERNALDATE")),
            size=_size(reply.get(b"RFC822.SIZE")),
            envelope=_envelope(reply.get(b"ENVELOPE")),
            body=_body_part(reply.get(b"BODYSTRUCTURE")),
            message_id=first_message_id(block),
            references=fields.get("references"),
            list_unsubscribe=fields.get("list-unsubscribe"),
            precedence=fields.get("precedence"),
            auto_submitted=fields.get("auto-submitted"),
            gm_msgid=_gmail_id(reply.get(b"X-GM-MSGID")) if self._gmail else None,
            gm_thrid=_gmail_id(reply.get(b"X-GM-THRID")) if self._gmail else None,
            gm_labels=_labels(reply.get(b"X-GM-LABELS")) if self._gmail else None,
        )

    def _identity_row(self, uid: int, reply: dict[bytes, object]) -> IdentityRow:
        """Build an identity row from a FETCH reply.

        The message's header must be whole (:func:`_whole_header`), and its first Message-ID
        field is the row's, read as the vault reads it from the message's bytes: a message with
        two gets the first. The whole header holds every field, so the row doesn't depend on
        which fields a server's ``HEADER.FIELDS`` takes for Message-ID, nor on what it answers
        for a message that has none of the fields asked for. Its In-Reply-To, References and
        Date come from that header too (:func:`~mail_archive.core.imap.threading_fields`). On
        Gmail its X-GM-THRID threads it (#242), but a row can do without it, so one that is
        missing or malformed is left out of the row, rather than the message.

        Args:
            uid: The message's UID.
            reply: Its FETCH items.

        Returns:
            The row.

        Raises:
            _Unreadable: If an item the row needs is missing or malformed, the header included.
        """
        size = _size(reply.get(b"RFC822.SIZE"))
        header = _whole_header(reply, size)
        threading = threading_fields(header)
        thrid = reply.get(b"X-GM-THRID")
        return IdentityRow(
            uid=uid,
            size=size,
            message_id=first_message_id(header),
            gm_msgid=_gmail_id(reply.get(b"X-GM-MSGID")) if self._gmail else None,
            gm_thrid=thrid if self._gmail and isinstance(thrid, int) else None,
            in_reply_to=threading.in_reply_to,
            references=threading.references,
            date=threading.date,
        )

    def _flag_row(self, uid: int, reply: dict[bytes, object]) -> FlagRow:
        """Build a flag row from a FETCH reply.

        Args:
            uid: The message's UID.
            reply: Its FETCH items.

        Returns:
            The row.

        Raises:
            _Unreadable: If an item is missing or malformed.
        """
        return FlagRow(
            uid=uid,
            flags=_flags(reply.get(b"FLAGS")),
            modseq=_modseq(reply.get(b"MODSEQ")) if self._condstore else None,
            gm_labels=_labels(reply.get(b"X-GM-LABELS")) if self._gmail else None,
        )


class WritableImapSession(ReadOnlyImapSession):
    """A :class:`~mail_archive.core.imap.WritableSession` on a real server (#9).

    It reads as :class:`ReadOnlyImapSession` does, and adds the writes that protocol
    documents. Open one with :func:`connect_writable`, never with :func:`connect`: it refuses a
    client whose guard doesn't allow the writes, so a session that can write is never built on
    a read-only connection.
    """

    def __init__(self, client: GuardedIMAPClient) -> None:
        """Take over a logged-in writable client. Use :func:`connect_writable` instead.

        Args:
            client: The client, logged in, on a connection guarded by the write allowlist.

        Raises:
            TypeError: If the client isn't a :class:`GuardedIMAPClient`, its connection has no
                guard, or that guard is the read-only one.
            ImapConnectionError: If the connection fails.
            ImapCommandError: If the server refuses ``ENABLE``.
        """
        if not isinstance(client, GuardedIMAPClient) or not isinstance(
            client._imap, GuardedConnection
        ):
            raise TypeError("a writable session needs a GuardedIMAPClient on a guarded connection")
        if not client._imap.writes_allowed:
            raise TypeError(
                "a writable session needs a connection guarded by the write allowlist; "
                "connect_writable() opens one, connect() doesn't"
            )
        super().__init__(client)
        self._writing: str | None = None  # The folder a read-write SELECT opened.

    def examine(self, folder: str) -> SelectInfo:
        """Open a folder read-only, as the read-only session does, and forget what was writable.

        Args:
            folder: The folder's name.

        Returns:
            What the server said about it.
        """
        self._writing = None
        return super().examine(folder)

    def select(self, folder: str) -> SelectInfo:
        """Open a folder read-write with ``SELECT``.

        Args:
            folder: The folder's name.

        Returns:
            What the server said about it.

        Raises:
            ImapCommandError: If the folder doesn't exist, can't be opened, or the server
                answered ``[READ-ONLY]``, as for a folder this login may only read. Nothing is
                then open, and nothing was written.
        """
        self._require_open()
        wire = self._wire_name(folder)
        self._selected = self._writing = None
        reply = self._call(functools.partial(self._select, wire))
        if self._condstore and not {b"HIGHESTMODSEQ", b"NOMODSEQ"} & reply.keys():
            # As in examine(): Dovecot's first CONDSTORE open of a folder reports neither.
            reply = self._call(functools.partial(self._select, wire))
        info = SelectInfo(
            exists=_count(reply, b"EXISTS"),
            uidvalidity=_count(reply, b"UIDVALIDITY"),
            uidnext=_count(reply, b"UIDNEXT", required=False),
            highest_modseq=(
                None if b"NOMODSEQ" in reply else _count(reply, b"HIGHESTMODSEQ", required=False)
            ),
            read_only=False,
        )
        for kind in _CHANGES:
            self._client._imap.untagged_responses.pop(kind, None)
        self._selected = self._writing = folder
        return info

    def _select(self, wire: bytes) -> dict[bytes, object]:
        """Send one read-write ``SELECT``, turning a read-only folder into a command error.

        imaplib raises its own ``readonly``, which is an ``abort``, when a ``SELECT`` is
        answered ``[READ-ONLY]``. That would end the session, though the connection is fine, so
        it becomes an :class:`~mail_archive.core.imap.ImapCommandError` here, before
        :meth:`_call` sees it.

        Args:
            wire: The folder's name as the server spells it.

        Returns:
            What IMAPClient read from the reply.

        Raises:
            ImapCommandError: If the server opened the folder read-only.
        """
        try:
            return self._client.select_folder(wire, readonly=False)
        except imaplib.IMAP4.readonly as error:
            raise ImapCommandError(
                "the server opened this folder read-only, so nothing can be changed in it: "
                f"{_reason(error)}"
            ) from error

    def store_flags(self, uids: Iterable[int], flags: Iterable[str], *, add: bool) -> StoreResult:
        """Add or take away flags with ``UID STORE ±FLAGS.SILENT``.

        Args:
            uids: The UIDs.
            flags: The flags.
            add: True to add them.

        Returns:
            The MODSEQs the server reported.
        """
        return self._store(uids, [check_flag(flag) for flag in flags], item="FLAGS", add=add)

    def store_labels(self, uids: Iterable[int], labels: Iterable[str], *, add: bool) -> StoreResult:
        """Add or take away Gmail labels with ``UID STORE ±X-GM-LABELS.SILENT``.

        Each label goes as Gmail spells it (:meth:`_label`).

        Args:
            uids: The UIDs.
            labels: The labels, decoded.
            add: True to add them.

        Returns:
            The MODSEQs the server reported.
        """
        if not self._gmail:
            raise ImapCommandError("this server has no X-GM-EXT-1, so it has no Gmail labels")
        written = [self._label(label) for label in labels]
        return self._store(uids, written, item="X-GM-LABELS", add=add)

    def _label(self, label: str) -> str:
        """Spell a Gmail label for a store as Gmail spells it in ``X-GM-LABELS`` (#232).

        Google's IMAP extensions page has ``X-GM-LABELS`` as a list of IMAP astrings, "encoded
        in UTF-7 as appropriate", and shows a label with a space quoted in a ``FETCH``. So a
        system label, such as ``\\Inbox``, goes as the atom it is. Any other is a name, as LIST
        gives a label's folder, and goes as :meth:`_wire_name` spells a folder: as LIST spelled
        it, where this session has listed it, else in modified UTF-7, which :func:`_labels`
        decodes; then as it is when it can go as an atom, else quoted (:func:`_astring`).

        Args:
            label: The label, decoded, as the header cache keeps it.

        Returns:
            Its spelling on the wire, which is printable ASCII, so it needs no literal and the
            guard passes it.

        Raises:
            ValueError: If it can't be sent at all (:func:`~mail_archive.core.imap.check_label`).
            ImapCommandError: If LIST spelled its folder in a form that can't be sent back, or
                gave its name to more than one folder.
        """
        check_label(label)
        if label.startswith("\\") and _plain(label[1:]):
            return label
        return _astring(self._wire_name(label))

    def _store(
        self, uids: Iterable[int], written: Sequence[str], *, item: str, add: bool
    ) -> StoreResult:
        """Send one ``UID STORE`` per batch of UIDs, and gather the MODSEQs it reports.

        Args:
            uids: The UIDs.
            written: The flags or labels, as they go on the wire, checked already.
            item: ``"FLAGS"`` or ``"X-GM-LABELS"``.
            add: True to add them.

        Returns:
            The MODSEQs the server reported.
        """
        wanted = _wanted(uids)
        self._require_open()
        if not wanted or not written:
            return StoreResult()
        self._require_writing()
        modseqs: dict[int, int] = {}
        sign = "+" if add else "-"
        for batch in _uid_batches(wanted):
            data = self._call(
                functools.partial(
                    self._command,
                    "UID",
                    "STORE",
                    _uid_set(batch),
                    f"{sign}{item}.SILENT",
                    f"({' '.join(written)})",
                    reply="FETCH",
                )
            )
            # Under CONDSTORE a .SILENT store still draws each message's MODSEQ in RFC 7162's
            # Example 14 (section 3.1.4), as from Dovecot; without CONDSTORE nothing is reported.
            for uid, reply in _fetch_replies(data, set(batch)):
                if b"MODSEQ" in reply:
                    with contextlib.suppress(_Unreadable):
                        modseqs[uid] = _modseq(reply[b"MODSEQ"])
        return StoreResult(modseqs)

    def move(self, uids: Iterable[int], folder: str) -> MoveResult:
        """Move messages with ``UID MOVE``, or with the ``UID COPY`` fallback.

        Args:
            uids: The UIDs.
            folder: Where to move them.

        Returns:
            What it did.
        """
        wanted = _wanted(uids)
        self._require_open()
        if (why := self.why_no_move()) is not None:
            raise ImapCommandError(why)
        wire = self._wire_name(folder)
        if not wanted:
            return MoveResult("move" if "MOVE" in self._capabilities else "copy", ())
        self._require_writing()
        if "MOVE" in self._capabilities:
            return MoveResult("move", tuple(wanted), self._copy("MOVE", wanted, wire))
        return self._copy_then_expunge(wanted, wire)

    def _copy_then_expunge(self, wanted: list[int], wire: bytes) -> MoveResult:
        """Move messages on a server without MOVE: copy, flag ``\\Deleted``, then UID EXPUNGE.

        Only the messages the server's ``COPYUID`` says it copied are flagged and expunged, so
        one it didn't copy stays where it is rather than being removed with no copy anywhere
        (D9, invariant 1). Without a readable ``COPYUID`` nothing is expunged at all; UIDPLUS,
        which :meth:`why_no_move` has already insisted on, requires the server to send one
        (RFC 4315, section 3), and it is also what makes the expunge UID-scoped.

        Args:
            wanted: The UIDs, ascending.
            wire: The destination folder, as the server spells it.

        Returns:
            What it did, over the messages it moved.

        Raises:
            ImapCommandError: If the server copied nothing it could name.
        """
        copied = self._copy("COPY", wanted, wire)
        if copied is None or not copied.uids:
            raise ImapCommandError(
                "the server's UID COPY didn't say which UIDs the copies got, so nothing was "
                "expunged and the mail is still where it was; its UIDPLUS should have sent a "
                "COPYUID"
            )
        moved = sorted(copied.uids)
        self._store(moved, ("\\Deleted",), item="FLAGS", add=True)
        for batch in _uid_batches(moved):
            self._call(
                functools.partial(self._command, "UID", "EXPUNGE", _uid_set(batch), reply="EXPUNGE")
            )
        return MoveResult("copy", tuple(moved), copied)

    def expunge(self, uids: Iterable[int]) -> None:
        """Remove messages for good: ``UID STORE +FLAGS.SILENT (\\Deleted)``, then ``UID
        EXPUNGE`` of those UIDs alone (RFC 4315), batch by batch. Never a plain ``EXPUNGE``.

        Args:
            uids: The UIDs.

        Raises:
            ImapCommandError: Without UIDPLUS, before anything is sent
                (:data:`~mail_archive.core.imap.NO_UID_EXPUNGE`); or if the server refuses.
        """
        wanted = _wanted(uids)
        self._require_open()
        if "UIDPLUS" not in self._capabilities:
            raise ImapCommandError(NO_UID_EXPUNGE)
        if not wanted:
            return
        self._require_writing()
        self._store(wanted, ("\\Deleted",), item="FLAGS", add=True)
        for batch in _uid_batches(wanted):
            self._call(
                functools.partial(self._command, "UID", "EXPUNGE", _uid_set(batch), reply="EXPUNGE")
            )

    def append(
        self,
        folder: str,
        raw: bytes,
        *,
        flags: Iterable[str] = (),
        internal_date: datetime | None = None,
    ) -> AppendResult:
        """Add a message with ``APPEND``, in a synchronizing literal of its exact bytes.

        Args:
            folder: The folder.
            raw: The message's bytes.
            flags: Its flags.
            internal_date: Its INTERNALDATE.

        Returns:
            The new UID, under UIDPLUS.
        """
        written = [check_flag(flag) for flag in flags]
        data = check_appended(raw)
        if internal_date is not None and internal_date.utcoffset() is None:
            raise ValueError(f"internal_date must have a time zone: {internal_date!r}")
        self._require_open()
        wire = self._wire_name(folder)
        when = None if internal_date is None else imaplib.Time2Internaldate(internal_date)
        arguments = [_quoted(wire), f"({' '.join(written)})" if written else None, when]
        reply = self._call(functools.partial(self._append, data, arguments))
        return _append_result(reply)

    def _append(self, data: bytes, arguments: list[str | None]) -> bytes:
        """Send one APPEND through imaplib, keeping the message's bytes as they are.

        imaplib's own ``append()`` rewrites each bare CR and each bare LF to CRLF before it
        sends the message, so the server would hold other bytes than the caller's. These go
        through ``literal``, which imaplib sends untouched, after
        :func:`~mail_archive.core.imap.check_appended` has
        refused bytes that a server could read as the end of the literal's line.

        Args:
            data: The message's bytes.
            arguments: The quoted folder, the flag list or None, and the date or None.

        Returns:
            The text its ``APPENDUID`` came in, under UIDPLUS (:meth:`_coded`).

        Raises:
            imaplib.IMAP4.error: If the server refuses the append.
        """
        connection = self._client._imap
        connection.untagged_responses.pop("APPENDUID", None)
        connection.literal = data
        kind, reply = connection._simple_command("APPEND", *[a for a in arguments if a is not None])
        if kind != "OK":
            said = _text(reply[-1]) if reply else ""
            raise connection.error(f"APPEND failed: {kind} {said}")
        return self._code("APPENDUID", reply)

    def why_no_move(self) -> str | None:
        """Say why this server can't move or delete mail, if it can't.

        Returns:
            :data:`~mail_archive.core.imap.NO_UIDPLUS`, or None.
        """
        self._require_open()
        if {"MOVE", "UIDPLUS"} & self._capabilities:
            return None
        return NO_UIDPLUS

    def _require_writing(self) -> None:
        """Refuse a write unless :meth:`select` opened the folder that is open now.

        A later :meth:`~ReadOnlyImapSession.examine` replaces it with a folder opened
        read-only, which is never written to.

        Raises:
            ImapCommandError: If no folder is open read-write.
        """
        if self._writing is None or self._writing != self._selected:
            raise ImapCommandError("no folder is open for writing: select() one first")

    def _copy(self, command: str, uids: list[int], wire: bytes) -> CopiedUids | None:
        """Run ``UID MOVE`` or ``UID COPY``, batch by batch, and gather the ``COPYUID`` replies.

        A UID the server named no copy for is left out, rather than taken to have been copied:
        the fallback expunges only what this reports (:meth:`_copy_then_expunge`), and undo can
        only put back what it reports.

        Args:
            command: ``"MOVE"`` or ``"COPY"``.
            uids: The UIDs, ascending.
            wire: The destination folder, as the server spells it.

        Returns:
            Where the messages it named went, under one UIDVALIDITY; None when it named none,
            or when the destination was renumbered between batches, which voids the earlier
            UIDs.
        """
        uidvalidity: int | None = None
        mapped: dict[int, int] = {}
        for batch in _uid_batches(uids):
            reply = self._call(
                functools.partial(
                    self._coded, "COPYUID", "UID", command, _uid_set(batch), _quoted(wire)
                )
            )
            found = _copyuid(reply)
            if found is None:
                continue
            if uidvalidity is not None and found.uidvalidity != uidvalidity:
                return None  # The destination was renumbered: the UIDs read so far are void.
            uidvalidity = found.uidvalidity
            # Made once a batch: made for each UID the reply names, a run of consecutive UIDs,
            # which is one batch however long it is, took time growing with its square (#231).
            asked = set(batch)
            mapped.update({uid: new for uid, new in found.uids.items() if uid in asked})
        if uidvalidity is None or not mapped:
            return None
        return CopiedUids(uidvalidity, mapped)

    def _coded(self, code: str, name: str, *args: str) -> bytes:
        """Send a command and return the text one of its response codes came in.

        A response code can arrive in an untagged ``OK`` before the tagged one, which is where
        RFC 6851, section 4.3, asks a server to put ``UID MOVE``'s ``COPYUID``, as Dovecot
        does; or in the tagged ``OK``, where RFC 4315 puts ``UID COPY``'s and ``APPEND``'s.
        So the tagged reply alone isn't enough to read one.

        Args:
            code: The response code to read, such as ``"COPYUID"``.
            name: The command, such as ``"UID"``.
            *args: Its arguments.

        Returns:
            What :meth:`_code` gives.

        Raises:
            imaplib.IMAP4.error: If the server refuses the command.
        """
        connection = self._client._imap
        # An earlier command's code must not pass for this one's; imaplib clears only OK, NO
        # and BAD itself.
        connection.untagged_responses.pop(code, None)
        kind, data = connection._simple_command(name, *args)
        if kind != "OK":
            said = _text(data[-1]) if data else ""
            raise connection.error(f"{name} {args[0] if args else ''} failed: {kind} {said}")
        return self._code(code, data)

    def _code(self, code: str, data: list[object]) -> bytes:
        """Read a response code the command just sent, from wherever imaplib filed it.

        imaplib files a bracketed response code under its own name, whether it came in an
        untagged reply or the tagged one, so that is read first; the tagged reply's own text
        stands in for a server that sends the code in some other shape.

        Args:
            code: The code's name, such as ``"COPYUID"``.
            data: The tagged reply's data, as imaplib holds it.

        Returns:
            The text to read the code from, such as ``b"[COPYUID 7 5 9]"``.
        """
        connection = self._client._imap
        found = connection.untagged_responses.pop(code, [])
        if found:
            return b"[%s %s]" % (code.encode("ascii"), _raw(found[-1]) or b"")
        return (_raw(data[-1]) or b"") if data else b""


# A UID set as a COPYUID or an APPENDUID names it: numbers and ranges, which may run in any
# order (RFC 4315, section 3).
_SET_PART = re.compile(rb"([0-9]+)(?::([0-9]+))?")
_COPYUID = re.compile(rb"\[COPYUID ([0-9]+) ([0-9,:]+) ([0-9,:]+)\]", re.IGNORECASE)
_APPENDUID = re.compile(rb"\[APPENDUID ([0-9]+) ([0-9]+)\]", re.IGNORECASE)


def _uid_numbers(text: bytes) -> list[int] | None:
    """Read a UID set as a ``COPYUID`` writes it, keeping its order.

    Args:
        text: The set, such as ``b"5,7:9"``.

    Returns:
        The UIDs in the order the set gives them, or None if it can't be read, or names more
        than :data:`MAX_SEARCH_UIDS`.
    """
    uids: list[int] = []
    for part in text.split(b","):
        match = _SET_PART.fullmatch(part)
        if match is None:
            return None
        low = int(match[1])
        high = int(match[2]) if match[2] is not None else low
        if low < 1 or high < low or high - low + 1 > MAX_SEARCH_UIDS - len(uids):
            return None
        uids.extend(range(low, high + 1))
    return uids


def _copyuid(reply: bytes) -> CopiedUids | None:
    """Read the ``COPYUID`` of a ``UID MOVE`` or ``UID COPY`` reply (RFC 4315, RFC 6851).

    Args:
        reply: The tagged reply's text.

    Returns:
        Where the messages went, or None when the server sent no readable ``COPYUID``, as a
        server without UIDPLUS does.
    """
    match = _COPYUID.search(reply)
    if match is None:
        return None
    source = _uid_numbers(match[2])
    target = _uid_numbers(match[3])
    if source is None or target is None or len(source) != len(target):
        logger.warning("left out a COPYUID whose UID sets couldn't be read")
        return None
    return CopiedUids(int(match[1]), dict(zip(source, target, strict=True)))


def _append_result(reply: bytes) -> AppendResult:
    """Read the ``APPENDUID`` of an ``APPEND`` reply (RFC 4315).

    Args:
        reply: The tagged reply's text.

    Returns:
        The new UID, or an empty result without UIDPLUS.
    """
    match = _APPENDUID.search(reply)
    if match is None:
        return AppendResult()
    return AppendResult(int(match[1]), int(match[2]))


def _raw_message(uid: int, reply: dict[bytes, object]) -> RawMessage:
    """Build a whole message from a FETCH reply.

    Args:
        uid: The message's UID.
        reply: Its FETCH items.

    Returns:
        The message, holding exactly the bytes the server sent.

    Raises:
        _Unreadable: If the bytes are missing, as when the message was expunged meanwhile.
    """
    data = reply.get(b"BODY[]")
    if not isinstance(data, bytes):
        raise _Unreadable("BODY[]")
    return RawMessage(
        uid=uid, flags=_flags(reply.get(b"FLAGS")), size=_size(reply.get(b"RFC822.SIZE")), data=data
    )


def _header_section(reply: dict[bytes, object]) -> bytes:
    """Find a FETCH reply's ``BODY[HEADER.FIELDS (...)]`` section, and check that it is whole.

    It must end in the blank line that ends a header (:func:`_ends_header`). Without the
    section, the reply can't say whether the message has a Message-ID. Without the blank line,
    the section may have been cut short, even at the end of a line: before the Message-ID, after
    a folded Message-ID's first line, or inside the ID. Either way, a row that claimed none, or
    an ID cut short, would give the message the wrong identity. A message without a Message-ID
    still has a section, the blank line alone, which RFC 3501, section 6.4.5, includes in every
    header fetch, except for a message with no body and no blank line. A server that leaves it
    out even so, or that sends an empty section for a message with none of the fields asked
    for, as go-imap's issue 774 reports Strato's does, gets no header row for the message,
    which then takes the minimal path: :meth:`ReadOnlyImapSession.fetch_identities` reads the
    whole header instead (:func:`_whole_header`). Dovecot adds the line for a message with no
    body and no blank line, but not when it answers from its cache and the message's last line,
    without a line break, is one of the fields asked for.

    Args:
        reply: The message's FETCH items.

    Returns:
        The section.

    Raises:
        _Unreadable: If the section is missing, NIL, or doesn't end in the blank line.
    """
    block = next(
        (value for key, value in reply.items() if key.startswith(b"BODY[HEADER.FIELDS")),
        None,
    )
    if not isinstance(block, bytes) or not _ends_header(block):
        raise _Unreadable("header fields section")
    return block


def _whole_header(reply: dict[bytes, object], size: int) -> bytes:
    """Find a FETCH reply's ``BODY[HEADER]``, the message's whole header, and check that it is.

    It must end in the blank line that ends a header (:func:`_ends_header`), or be exactly as
    long as the message's RFC822.SIZE, when that isn't 0: then it is the whole message, one with
    no body and no blank line, which RFC 3501, section 6.4.5, returns without that line, on a
    server whose RFC822.SIZE counts the bytes it sends. Either way nothing was cut from it.
    Anything else may have been cut short, and lost the Message-ID or the end of it, so the
    message is left out, which is the safe side. So is one on a server whose RFC822.SIZE
    differs from the bytes it sends (docs/PLAN.md §10), if its header has no blank line. So is
    an empty header with an RFC822.SIZE of 0, which may be all a server sends for a message it
    can't read: a row from it would say the message has no Message-ID, which off Gmail gives it
    no identity, so its vault copy could match no copy on the server. Its folder fails instead,
    as does a real message of no octets, a cost taken for that.

    Args:
        reply: The message's FETCH items.
        size: Its RFC822.SIZE.

    Returns:
        The header.

    Raises:
        _Unreadable: If the header is missing or NIL, or neither ends in the blank line nor is
            the whole message.
    """
    header = reply.get(b"BODY[HEADER]")
    if not isinstance(header, bytes) or not (
        _ends_header(header) or (size > 0 and len(header) == size)
    ):
        raise _Unreadable("whole header")
    return header


def _ends_header(section: bytes) -> bool:
    """Tell whether a header section ends in the blank line that ends a header.

    A header ends at its first empty line, so a whole section ends in one: it is only that line,
    or its last field's line break comes just before it. Any section cut short lacks it, even
    one cut at the end of a line. Lines may end in CRLF or in LF alone.

    Args:
        section: The section, as ``BODY[HEADER.FIELDS (...)]`` or ``BODY[HEADER]`` returned
            it.

    Returns:
        True if it ends in the blank line.
    """
    return section in (b"\n", b"\r\n") or section.endswith((b"\n\n", b"\n\r\n"))


def _wanted(uids: Iterable[int]) -> list[int]:
    """Sort UIDs and drop repeats, as the IMAP set a fetch sends.

    Args:
        uids: The UIDs.

    Returns:
        The UIDs, ascending, without repeats.

    Raises:
        TypeError: If a UID isn't an integer.
        ValueError: If a UID is below 1.
    """
    wanted = sorted({operator.index(uid) for uid in uids})
    if wanted and wanted[0] < 1:
        raise ValueError(f"UIDs start at 1, not {wanted[0]}")
    return wanted


def _uid_set(uids: list[int]) -> str:
    """Write UIDs as an IMAP sequence set, joining runs into ranges.

    Args:
        uids: The UIDs, ascending, without repeats, at least one.

    Returns:
        The set, such as ``"1:3,7"``. A range only ever covers UIDs that were asked for.
    """
    ranges = []
    start = previous = uids[0]
    for uid in uids[1:]:
        if uid != previous + 1:
            ranges.append((start, previous))
            start = uid
        previous = uid
    ranges.append((start, previous))
    return ",".join(str(low) if low == high else f"{low}:{high}" for low, high in ranges)


def _uid_batches(uids: list[int]) -> Iterator[list[int]]:
    """Split UIDs into batches whose sets, as :func:`_uid_set` writes them, fit in one command.

    Args:
        uids: The UIDs, ascending, without repeats, at least one.

    Yields:
        Consecutive runs of ``uids``, in order, each written in at most
        :data:`MAX_UID_SET_LENGTH` octets. A range is never split.
    """
    start = 0  # Where the batch in hand starts.
    length = 0  # How long its set is so far.
    first = 0  # Where the range in hand starts.
    for index in range(1, len(uids) + 1):
        if index < len(uids) and uids[index] == uids[index - 1] + 1:
            continue
        low, high = uids[first], uids[index - 1]
        size = len(str(low)) + (0 if low == high else 1 + len(str(high)))
        if length and length + 1 + size > MAX_UID_SET_LENGTH:
            yield uids[start:first]
            start, length = first, 0
        length += size + (1 if length else 0)
        first = index
    yield uids[start:]


def _fetch_replies(data: list[object], wanted: set[int] | None) -> list[tuple[int, dict]]:
    """Gather the items of FETCH replies, message by message, by the UID each reply carries.

    Replies are joined by UID, never by sequence number: during a UID FETCH the server may send
    EXPUNGE, which renumbers the messages after it (RFC 3501, section 7.4.1). Every reply a UID
    FETCH causes carries its UID (section 6.4.8), so a reply without one is another client's
    change to some message, and is left out. Each reply is parsed on its own, so one that can't
    be read costs only its own message, with a warning.

    Args:
        data: The untagged FETCH data, as imaplib holds it.
        wanted: The UIDs asked for, or None for any.

    Returns:
        ``(uid, items)`` for each message asked for, ascending by UID. The items are keyed by
        name in uppercase, such as ``b"BODY[]"``.
    """
    found: dict[int, dict[bytes, object]] = {}
    for one in _split_replies(data):
        try:
            parsed = parse_response(one)
        except Exception as error:
            # Malformed, or nested deep enough to exhaust the parser's stack.
            logger.warning("left out a FETCH reply that couldn't be read: %s", type(error))
            continue
        for _sequence, items in zip(parsed[::2], parsed[1::2], strict=False):
            if not isinstance(items, tuple):
                continue
            reply = {
                key.upper(): value
                for key, value in zip(items[::2], items[1::2], strict=False)
                if isinstance(key, bytes)
            }
            uid = reply.get(b"UID")
            if isinstance(uid, int) and (wanted is None or uid in wanted):
                found.setdefault(uid, {}).update(reply)
    return sorted(found.items())


def _split_replies(data: list[object]) -> list[list[object]]:
    """Split imaplib's untagged FETCH data into one list of items per reply.

    Args:
        data: The data: a reply's line, or a ``(line, literal)`` pair for each literal it holds,
            followed by the rest of the line.

    Returns:
        The items of each reply, in order.
    """
    replies: list[list[object]] = []
    for item in data:
        if item is None:
            continue
        head = item[0] if isinstance(item, tuple) else item
        if not replies or (isinstance(head, bytes) and _REPLY_START.match(head)):
            replies.append([item])
        else:
            replies[-1].append(item)
    return replies


def _quoted(wire: bytes) -> str:
    """Write a folder name as an IMAP quoted string.

    Args:
        wire: The name, in ASCII without control characters, as :meth:`_wire_name` gives it.

    Returns:
        The quoted string.
    """
    return '"' + wire.decode("ascii").replace("\\", "\\\\").replace('"', '\\"') + '"'


def _plain(text: str) -> bool:
    """Say whether a name can go on the wire unquoted, as an atom.

    ``NIL``, in any case, and a name holding ``[`` can't, though RFC 3501's grammar makes each
    an atom: a parser may read the atom ``NIL`` as nil, and a ``[`` as opening a section that
    runs to a ``]``, as IMAPClient's does.

    Args:
        text: The name.

    Returns:
        True when it is an atom (:func:`~mail_archive.core.imap.is_atom`) that is neither.
    """
    return is_atom(text) and "[" not in text and text.upper() != "NIL"


def _astring(wire: bytes) -> str:
    """Write a name as an IMAP astring: as it is when it can go unquoted (:func:`_plain`), else
    as a quoted string.

    Args:
        wire: The name, in ASCII without control characters, as :meth:`_wire_name` gives it.

    Returns:
        The astring.
    """
    text = wire.decode("ascii")
    return text if _plain(text) else _quoted(wire)


def _status_reply(data: list[object], wire: bytes) -> dict[bytes, object]:
    """Find the STATUS reply about one folder, among any about others.

    Args:
        data: The untagged STATUS data, as imaplib holds it.
        wire: The folder's name as it was sent.

    Returns:
        The reply's items, keyed by name in uppercase.

    Raises:
        ImapCommandError: If no reply names the folder.
        ProtocolError: If the replies can't be parsed.
    """
    parsed = parse_response(data)
    wanted = _folder_name(wire)
    for name, items in zip(parsed[::2], parsed[1::2], strict=False):
        if not isinstance(items, tuple) or not isinstance(name, bytes | str | int):
            continue
        if _folder_name(name if isinstance(name, bytes | str) else str(name)) == wanted:
            return {
                key.upper(): value
                for key, value in zip(items[::2], items[1::2], strict=False)
                if isinstance(key, bytes)
            }
    raise ImapCommandError("the server's STATUS reply was about another folder")


def _search_uids(data: list[object]) -> set[int]:
    """Read the UIDs from a SEARCH reply.

    Args:
        data: The untagged SEARCH data, such as ``[b'1 2 7']``.

    Returns:
        The UIDs.

    Raises:
        ImapCommandError: If the reply can't be read.
    """
    try:
        return {uid for chunk in data if chunk for uid in parse_message_list([chunk])}
    except ValueError:
        raise ImapCommandError("the server's SEARCH reply couldn't be read") from None


def _esearch_uids(data: list[object]) -> list[int]:
    """Read the UIDs from an ESEARCH reply's ``ALL`` (RFC 4731).

    Args:
        data: The untagged ESEARCH data, such as ``[b'(TAG "A5") UID ALL 1:3,7']``.

    Returns:
        The UIDs, ascending.

    Raises:
        ImapCommandError: If the reply can't be read, or lists more than
            :data:`MAX_SEARCH_UIDS`.
    """
    ranges: list[tuple[int, int]] = []
    try:
        for chunk in data:
            if not chunk:
                continue
            items = parse_response([chunk])
            for index, item in enumerate(items[:-1]):
                if isinstance(item, bytes) and item.upper() == b"ALL":
                    ranges += _sequence_ranges(items[index + 1])
    except ProtocolError, ValueError:
        raise ImapCommandError("the server's ESEARCH reply couldn't be read") from None
    if sum(high - low + 1 for low, high in ranges) > MAX_SEARCH_UIDS:
        raise ImapCommandError(f"the server's search reply lists over {MAX_SEARCH_UIDS} UIDs")
    return sorted({uid for low, high in ranges for uid in range(low, high + 1)})


def _sequence_ranges(value: object) -> list[tuple[int, int]]:
    """Read a sequence set of numbers, such as ``1:3,7``, as ranges.

    Args:
        value: The set, as bytes, or an int when it is one number.

    Returns:
        ``(low, high)`` for each range.

    Raises:
        ValueError: If it isn't a set of positive numbers.
    """
    if isinstance(value, int):
        value = str(value).encode()
    if not isinstance(value, bytes):
        raise ValueError("not a sequence set")
    ranges = []
    for part in value.split(b","):
        low, _, high = part.partition(b":")
        first, last = int(low), int(high or low)
        if min(first, last) < 1:
            raise ValueError("UIDs start at 1")
        ranges.append((min(first, last), max(first, last)))
    return ranges


def _text(value: object) -> str:
    """Read a string from a reply: UTF-8 if it is valid UTF-8, else Latin-1.

    Args:
        value: Bytes, a number the parser made of an all-digit atom, or None for NIL.

    Returns:
        The text; NIL becomes an empty string.
    """
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return value.decode("latin-1")
    return "" if value is None else str(value)


def _raw(value: object) -> bytes | None:
    """Read a string from a reply as bytes, for the header decoders.

    Args:
        value: Bytes, a number the parser made of an all-digit atom, or None for NIL.

    Returns:
        The bytes, or None for NIL.

    Raises:
        _Unreadable: If the value is a list.
    """
    if value is None or isinstance(value, bytes):
        return value
    if isinstance(value, int):
        return str(value).encode()
    raise _Unreadable("string")


def _folder_name(wire: bytes | str) -> str:
    """Decode a folder name from modified UTF-7, as LIST sends it.

    Args:
        wire: The name as the server sent it.

    Returns:
        The decoded name, with any spelling of INBOX as ``"INBOX"``. A name that isn't valid
        modified UTF-7 is read as plain text instead, including one that decodes to an
        unpaired surrogate, which isn't text: it couldn't be stored or printed.
    """
    if isinstance(wire, str):
        name = wire
    else:
        try:
            name = imap_utf7.decode(wire)
            name.encode("utf-8")  # Raises for an unpaired surrogate, such as from "&2AA-".
        except UnicodeError, ValueError:
            name = _text(wire)
    return "INBOX" if name.upper() == "INBOX" else name


def _count(reply: dict[bytes, object], key: bytes, *, required: bool = True) -> int | None:
    """Read a number from a STATUS or EXAMINE reply.

    Args:
        reply: The reply's items.
        key: The item, such as ``b"UIDNEXT"``.
        required: Whether the server must have sent it.

    Returns:
        The number, or None if it is missing and not required.

    Raises:
        ImapCommandError: If it is missing but required, or isn't a number.
    """
    value = reply.get(key)
    if isinstance(value, int) and value >= 0:
        return value
    if value is None and not required:
        return None
    raise ImapCommandError(f"the server's reply had no readable {key.decode()}")


def _flags(value: object) -> frozenset[str]:
    """Read FLAGS.

    Args:
        value: The item.

    Returns:
        The flags, normalized.

    Raises:
        _Unreadable: If they are missing.
    """
    if not isinstance(value, tuple):
        raise _Unreadable("FLAGS")
    return normalize_flags(_text(flag) for flag in value)


def _size(value: object) -> int:
    """Read RFC822.SIZE.

    Args:
        value: The item.

    Returns:
        The size in octets.

    Raises:
        _Unreadable: If it is missing or negative.
    """
    if not isinstance(value, int) or value < 0:
        raise _Unreadable("RFC822.SIZE")
    return value


def _modseq(value: object) -> int:
    """Read MODSEQ, which comes as a one-item list: ``MODSEQ (42)``.

    Args:
        value: The item.

    Returns:
        The mod-sequence.

    Raises:
        _Unreadable: If it is missing or malformed.
    """
    if isinstance(value, tuple) and len(value) == 1:
        value = value[0]
    if not isinstance(value, int) or value < 0:
        raise _Unreadable("MODSEQ")
    return value


def _gmail_id(value: object) -> int:
    """Read X-GM-MSGID or X-GM-THRID.

    Args:
        value: The item.

    Returns:
        The id.

    Raises:
        _Unreadable: If it is missing.
    """
    if not isinstance(value, int):
        raise _Unreadable("Gmail id")
    return value


def _labels(value: object) -> frozenset[str]:
    """Read X-GM-LABELS: system labels such as ``\\Inbox``, and names in modified UTF-7.

    Args:
        value: The item.

    Returns:
        The labels.

    Raises:
        _Unreadable: If they are missing or malformed.
    """
    if not isinstance(value, tuple):
        raise _Unreadable("X-GM-LABELS")
    labels = set()
    for label in value:
        if isinstance(label, int):
            labels.add(str(label))
        elif isinstance(label, bytes):
            labels.add(_text(label) if label.startswith(b"\\") else _folder_name(label))
        else:
            raise _Unreadable("X-GM-LABELS")
    return frozenset(labels)


def _internal_date(value: object) -> datetime:
    """Read INTERNALDATE, such as ``24-Sep-2026 09:30:00 +0200``.

    Args:
        value: The item.

    Returns:
        The date, with its time zone.

    Raises:
        _Unreadable: If it is missing or malformed.
    """
    match = _INTERNALDATE.fullmatch(value) if isinstance(value, bytes) else None
    if match is None:
        raise _Unreadable("INTERNALDATE")
    day, month, year, hour, minute, second, sign, zone_hours, zone_minutes = match.groups()
    offset = timedelta(hours=int(zone_hours), minutes=int(zone_minutes))
    try:
        return datetime(
            int(year),
            _MONTHS[month.decode().upper()],
            int(day),
            int(hour),
            int(minute),
            int(second),
            tzinfo=timezone(-offset if sign == b"-" else offset),
        )
    except KeyError, ValueError:
        raise _Unreadable("INTERNALDATE") from None


def _envelope(value: object) -> Envelope:
    """Read ENVELOPE (RFC 3501, section 7.4.2).

    Args:
        value: The item: date, subject, from, sender, reply-to, to, cc, bcc, in-reply-to and
            message-id.

    Returns:
        The envelope, with its text decoded as the fake server decodes it.

    Raises:
        _Unreadable: If it is missing or malformed.
    """
    if not isinstance(value, tuple) or len(value) < 10:
        raise _Unreadable("ENVELOPE")
    return Envelope(
        date=parse_date(_raw(value[0])),
        subject=decode_text(_raw(value[1])),
        from_=_addresses(value[2]),
        sender=_addresses(value[3]),
        reply_to=_addresses(value[4]),
        to=_addresses(value[5]),
        cc=_addresses(value[6]),
        bcc=_addresses(value[7]),
        in_reply_to=unfold(_raw(value[8])) or None,
        message_id=unfold(_raw(value[9])) or None,
    )


def _addresses(value: object) -> tuple[Address, ...]:
    """Read an envelope's address list, leaving out the markers of a group.

    Args:
        value: The list: ``(name route mailbox host)`` for each address, or None.

    Returns:
        The addresses. One with no domain is just its mailbox.

    Raises:
        _Unreadable: If the list is malformed.
    """
    if value is None:
        return ()
    if not isinstance(value, tuple):
        raise _Unreadable("address list")
    addresses = []
    for item in value:
        if not isinstance(item, tuple) or len(item) != 4:
            raise _Unreadable("address")
        name, _route, mailbox, host = item
        if mailbox is None or host is None:
            continue  # A group's start (host NIL) or end (both NIL), not an address.
        domain = _raw(host) or b""
        local = _text(mailbox)
        email = local if domain.upper() in _NO_DOMAIN else f"{local}@{_text(domain)}"
        addresses.append(Address(name=decode_text(_raw(name)) or None, email=email))
    return tuple(addresses)


def _body_part(value: object, depth: int = 0) -> BodyPart:
    """Read BODYSTRUCTURE (RFC 3501, section 7.4.2) into a MIME tree.

    An attached message (``message/rfc822``) counts as one part: its own tree isn't read.

    Args:
        value: The item, or one part of it.
        depth: How many multiparts the part is inside.

    Returns:
        The part and everything below it.

    Raises:
        _Unreadable: If it is missing or malformed, or nested more than
            :data:`MAX_MIME_DEPTH` multiparts deep.
    """
    if depth > MAX_MIME_DEPTH:
        raise _Unreadable("BODYSTRUCTURE, which nests too deeply")
    if not isinstance(value, tuple) or not value:
        raise _Unreadable("BODYSTRUCTURE")
    if isinstance(value[0], tuple):
        # Multipart: the parts, then subtype, parameters and disposition.
        count = next((i for i, item in enumerate(value) if not isinstance(item, tuple)), 0)
        if not count:
            raise _Unreadable("BODYSTRUCTURE")
        rest = value[count:]
        disposition, disposition_params = _disposition(rest[2] if len(rest) > 2 else None)
        return BodyPart(
            content_type=f"multipart/{_text(rest[0]).lower()}",
            params=_params(rest[1] if len(rest) > 1 else None),
            disposition=disposition,
            disposition_params=disposition_params,
            parts=tuple(_body_part(part, depth + 1) for part in value[:count]),
        )
    if len(value) < 7:
        raise _Unreadable("BODYSTRUCTURE")
    maintype, subtype = _text(value[0]).lower(), _text(value[1]).lower()
    # The basic fields fill 0 to 6. Text adds a line count, and an attached message adds an
    # envelope, a body and a line count, before the extension data: MD5, then disposition.
    if maintype == "text":
        md5 = 8
    elif maintype == "message" and len(value) > 9 and isinstance(value[7], tuple):
        md5 = 10
    else:
        md5 = 7
    disposition, disposition_params = _disposition(value[md5 + 1] if len(value) > md5 + 1 else None)
    return BodyPart(
        content_type=f"{maintype}/{subtype}",
        params=_params(value[2]),
        disposition=disposition,
        disposition_params=disposition_params,
    )


def _params(value: object) -> dict[str, str]:
    """Read a body part's parameters, kept as the server sent them.

    Args:
        value: Names and values in turn, or None.

    Returns:
        The parameters, by name.

    Raises:
        _Unreadable: If they are malformed.
    """
    if value is None:
        return {}
    if not isinstance(value, tuple) or len(value) % 2:
        raise _Unreadable("body parameters")
    return {
        _text(name).lower(): _text(text) for name, text in zip(value[::2], value[1::2], strict=True)
    }


def _disposition(value: object) -> tuple[str | None, dict[str, str]]:
    """Read a body part's disposition, such as ``("attachment" ("filename" "a.pdf"))``.

    Args:
        value: The disposition, or None.

    Returns:
        The disposition in lowercase and its parameters, or ``(None, {})``.

    Raises:
        _Unreadable: If it is malformed.
    """
    if value is None:
        return None, {}
    if isinstance(value, bytes):
        return _text(value).lower(), {}
    if isinstance(value, tuple) and value:
        return _text(value[0]).lower(), _params(value[1] if len(value) > 1 else None)
    raise _Unreadable("disposition")
