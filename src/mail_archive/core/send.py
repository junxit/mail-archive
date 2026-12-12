"""Sending mail over SMTP (#18): implicit TLS, usually on port 465, or STARTTLS, usually on 587.

This module only talks SMTP. What to send, and when, is the outbox's
(:mod:`mail_archive.core.outbox`): it stages each message in the vault first, and sends it only
when the user asked it to. Nothing here runs by itself.

**Connecting.** :func:`connect_smtp` opens a connection that verifies the server's certificate
and host name, with TLS from the first byte or after ``STARTTLS``, which the server must offer:
the login and the mail never go unencrypted. It logs in with the password it is given, which the
caller read from the keychain or a ``password_cmd`` (:func:`mail_archive.credentials.
get_smtp_password`) and doesn't keep.

**What a failure means.** Each failure is a :class:`SendError` that says which of three things
happened (:class:`Failure`), so that the outbox can tell a message that can safely be sent again
from one that may already have gone:

- :attr:`Failure.TRANSIENT`: nothing was handed over, and trying again later may work, as when
  the server can't be reached or answers ``4xx``;
- :attr:`Failure.PERMANENT`: nothing was handed over, and trying again won't help as things
  are, as when the login is refused, a recipient is refused with ``5xx``, or the certificate
  doesn't verify;
- :attr:`Failure.UNKNOWN`: the connection was lost once the message was being handed over, or
  the server's answer to it was neither 250 nor a refusal (a ``4xx`` or ``5xx``), as an answer
  that can't be read, so the server may have taken it. Only the user decides whether to send it
  again.

A refused recipient stops the whole message before its content is sent: no one gets a message
that some of its recipients can't (``RSET``).

Server replies are untrusted text (D20): they reach the terminal through ``safe_line()``.
Nothing here logs a password or a message's content (D16).

Typical usage example:

    with connect_smtp(server, password=password) as connection:
        reply = connection.submit(Envelope("me@example.com", ("you@example.com",)), data)
"""

import logging
import smtplib
import ssl
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from types import TracebackType
from typing import Protocol, Self

from mail_archive.config import SmtpServer

logger = logging.getLogger(__name__)

#: Seconds to wait for each reply or write once logged in, unless the caller says.
DEFAULT_TIMEOUT = 30.0

#: Seconds to wait to connect, and for each reply or write while greeting the server, starting
#: TLS and logging in, whatever a big message's handing over is given once logged in: a server
#: that never answers costs this, not that (#461).
CONNECT_TIMEOUT = 30.0

#: What the client calls itself in ``EHLO``: an address literal, rather than the machine's own
#: name, which would tell every server it sends through what the computer is called, and which
#: can take seconds to look up (D16).
EHLO_NAME = "[127.0.0.1]"


class Failure(StrEnum):
    """What a failed send means for the message (:class:`SendError`)."""

    TRANSIENT = "transient"
    """Nothing was handed over, and trying again later may work."""

    PERMANENT = "permanent"
    """Nothing was handed over, and trying again won't help as things are."""

    UNKNOWN = "unknown"
    """The connection was lost while the message was being handed over, or the server answered
    it with neither 250 nor a refusal: it may have been sent."""


class SendError(Exception):
    """A message couldn't be sent, or may not have been. The message never holds a secret.

    Attributes:
        failure: What it means for the message.
        code: The server's reply code, when it gave one.
    """

    def __init__(self, message: str, failure: Failure, *, code: int | None = None) -> None:
        """Create the error.

        Args:
            message: What happened, in words for the user. It may quote the server (D20).
            failure: What it means for the message.
            code: The server's reply code, if any.
        """
        super().__init__(message)
        self.failure = failure
        self.code = code


@dataclass(frozen=True, slots=True)
class Envelope:
    """Who a message is sent from and to, as SMTP's ``MAIL FROM`` and ``RCPT TO`` name them.

    Attributes:
        sender: The envelope sender: the identity's address.
        recipients: Every recipient, Bcc's included, each once.
    """

    sender: str
    recipients: tuple[str, ...]


class SmtpConnection(Protocol):
    """A logged-in SMTP connection, or the demo's send sink (D12), used in a ``with`` block."""

    def submit(self, envelope: Envelope, data: bytes) -> str:
        """Hand a message over to the server.

        Args:
            envelope: Who it is from and to.
            data: Its bytes, exactly as they are to be delivered, with CRLF line endings.

        Returns:
            The server's reply once it took the message, as text, for the record. Untrusted.

        Raises:
            SendError: If it wasn't sent, or may not have been.
        """
        ...

    def close(self) -> None:
        """End the connection, politely if it still can. It never raises."""
        ...

    def __enter__(self) -> Self:
        """Use the connection in a ``with`` block, which closes it at the end."""
        ...

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the connection."""
        ...


class SmtpOpener(Protocol):
    """How a run connects to an SMTP server and logs in: :attr:`mail_archive.backends.Backends.
    open_smtp`. A real run's is :func:`connect_smtp`; the demo's is a send sink, which records
    what it is given and sends nothing (D12)."""

    def __call__(self, server: SmtpServer, *, password: str, timeout: float) -> SmtpConnection:
        """Connect to an SMTP server and log in.

        Args:
            server: The server.
            password: The password to log in with, which the caller read and doesn't keep.
            timeout: Seconds to wait for each reply or write once logged in. Connecting and
                logging in wait no longer than :data:`CONNECT_TIMEOUT`.

        Returns:
            The connection, to be used in a ``with`` block.

        Raises:
            SendError: If the server can't be reached, its certificate doesn't verify, it
                doesn't offer what the connection needs, or it refuses the login.
        """
        ...


def connect_smtp(
    server: SmtpServer,
    *,
    password: str,
    timeout: float = DEFAULT_TIMEOUT,
    ssl_context: ssl.SSLContext | None = None,
) -> SmtpLibConnection:
    """Connect to an SMTP server over verified TLS, and log in.

    With implicit TLS the connection is TLS from the first byte. With STARTTLS it greets the
    server in the clear, then starts TLS before anything else, which the server must offer.
    Either way it greets the server again over TLS, and logs in with smtplib's choice among the
    methods the server offers.

    Args:
        server: The server.
        password: The password, which isn't kept here.
        timeout: Seconds to wait for each reply or write once logged in, as the message is
            handed over. Connecting, starting TLS and logging in wait no longer than
            :data:`CONNECT_TIMEOUT` for each step, or ``timeout`` if it is shorter.
        ssl_context: How to verify the server. None trusts the system's CAs. One that doesn't
            check the certificate and the host name is refused.

    Returns:
        The connection.

    Raises:
        ValueError: If ``ssl_context`` doesn't verify the server.
        SendError: If the server can't be reached or drops the connection
            (:attr:`Failure.TRANSIENT`); if its certificate doesn't verify, it doesn't offer
            STARTTLS or a login, or it refuses the login (:attr:`Failure.PERMANENT`, or
            transient when it answers ``4xx``). Nothing has been sent then.
    """
    context = ssl.create_default_context() if ssl_context is None else ssl_context
    if not _verifies(context):
        raise ValueError("the TLS context must check the certificate and the host name")
    where = f"{server.host}:{server.port}"
    bound = min(timeout, CONNECT_TIMEOUT)
    smtp: smtplib.SMTP | None = None
    try:
        if server.tls == "implicit":
            smtp = smtplib.SMTP_SSL(
                server.host,
                server.port,
                local_hostname=EHLO_NAME,
                timeout=bound,
                context=context,
            )
        else:
            smtp = smtplib.SMTP(server.host, server.port, local_hostname=EHLO_NAME, timeout=bound)
            _greet(smtp, where)
            if not smtp.has_extn("starttls"):
                raise SendError(
                    f"{where} doesn't offer STARTTLS, so the login and the mail would go "
                    "unencrypted; use its implicit TLS port, often 465",
                    Failure.PERMANENT,
                )
            smtp.starttls(context=context)
        _greet(smtp, where)
        _log_in(smtp, server.username, password, where)
        # From here on, the message's size decides how long a reply or a write may take.
        smtp.timeout = timeout
        smtp.sock.settimeout(timeout)
    except (smtplib.SMTPException, OSError) as error:  # ssl.SSLError is an OSError.
        if smtp is not None:
            _close(smtp)
        raise _connect_error(error, where) from None
    except BaseException:
        if smtp is not None:
            _close(smtp)
        raise
    finally:
        del password  # Keep it out of tracebacks that show local variables.
    logger.debug("logged in to %s", where)
    return SmtpLibConnection(smtp, where)


class SmtpLibConnection:
    """A logged-in connection through smtplib, from :func:`connect_smtp`."""

    def __init__(self, smtp: smtplib.SMTP, where: str) -> None:
        """Wrap a logged-in smtplib connection.

        Args:
            smtp: The connection.
            where: The server, as ``host:port``, for messages.
        """
        self._smtp = smtp
        self._where = where

    def submit(self, envelope: Envelope, data: bytes) -> str:
        """Hand a message over: ``MAIL FROM``, a ``RCPT TO`` for each recipient, then ``DATA``.

        Mail with bytes outside ASCII goes with ``BODY=8BITMIME``, and mail whose addresses or
        header hold any with ``SMTPUTF8``, which the server must offer: the bytes are never
        rewritten to fit. Should any recipient be refused, nothing is sent to anyone.

        Args:
            envelope: Who it is from and to.
            data: Its bytes, with CRLF line endings.

        Returns:
            The server's reply to the message, such as ``2.0.0 Ok: queued as 4Bx``, as text.

        Raises:
            SendError: If it wasn't sent, or may not have been (:class:`Failure`).
        """
        smtp, where = self._smtp, self._where
        options = self._options(envelope, data)
        try:
            code, reply = smtp.mail(envelope.sender, options)
            if code != 250:
                self._reset()
                raise _refused(code, reply, f"{where} refused the sender {envelope.sender}")
            refused = []
            for recipient in envelope.recipients:
                code, reply = smtp.rcpt(recipient)
                if code not in (250, 251):
                    refused.append((recipient, code, reply))
            if refused:
                self._reset()
                raise _refused_recipients(refused, where)
        except SendError:
            raise
        except (smtplib.SMTPException, OSError) as error:
            raise SendError(
                f"lost the connection to {where} before the message was handed over: "
                f"{_why(error)}; nothing was sent",
                Failure.TRANSIENT,
            ) from None
        # From here on the message is being handed over, so a lost connection leaves it unknown.
        try:
            code, reply = smtp.data(data)
        except smtplib.SMTPDataError as error:  # DATA itself was refused, before the message.
            raise _refused(error.smtp_code, error.smtp_error, f"{where} refused DATA") from None
        except (smtplib.SMTPException, OSError) as error:
            raise SendError(
                f"lost the connection to {where} while handing the message over "
                f"({_why(error)}), so it may have been sent",
                Failure.UNKNOWN,
            ) from None
        if code == 250:
            return _text(reply)
        if 400 <= code < 600:  # Three digits, so a reply smtplib could read: a refusal.
            raise _refused(code, reply, f"{where} didn't take the message")
        # Neither taken nor refused, as a reply smtplib can't read (code -1): it may have gone.
        answer = f"{code} {_text(reply)}" if code >= 0 else f"a reply it can't read, {_text(reply)}"
        raise SendError(
            f"{where} answered the message with {answer}, which neither takes nor refuses it, "
            "so it may have been sent",
            Failure.UNKNOWN,
            code=code if code >= 0 else None,
        )

    def close(self) -> None:
        """Say ``QUIT`` and close the connection, or just close it if that fails."""
        _close(self._smtp)

    def __enter__(self) -> Self:
        """Use the connection in a ``with`` block."""
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the connection."""
        self.close()

    def _options(self, envelope: Envelope, data: bytes) -> list[str]:
        """Choose ``MAIL FROM``'s options, or refuse what the server can't take as it is."""
        options = []
        header = data.split(b"\r\n\r\n", 1)[0]
        addresses = (envelope.sender, *envelope.recipients)
        if not header.isascii() or not all(address.isascii() for address in addresses):
            if not self._smtp.has_extn("smtputf8"):
                raise SendError(
                    f"{self._where} can't take addresses or a header outside ASCII (it doesn't "
                    "offer SMTPUTF8); nothing was sent",
                    Failure.PERMANENT,
                )
            options.append("SMTPUTF8")
        if not data.isascii():
            if not self._smtp.has_extn("8bitmime"):
                raise SendError(
                    f"{self._where} can't take mail with 8-bit text (it doesn't offer "
                    "8BITMIME); nothing was sent",
                    Failure.PERMANENT,
                )
            options.append("BODY=8BITMIME")
        return options

    def _reset(self) -> None:
        """Say ``RSET``, so that the transaction ends with nothing sent; a failure is ignored,
        since closing the connection ends it too."""
        try:
            self._smtp.rset()
        except smtplib.SMTPException, OSError:
            pass


def _greet(smtp: smtplib.SMTP, where: str) -> None:
    """Say ``EHLO``, which every server that offers TLS and a login answers."""
    code, reply = smtp.ehlo()
    if code != 250:
        raise _refused(code, reply, f"{where} refused EHLO")


def _log_in(smtp: smtplib.SMTP, username: str, password: str, where: str) -> None:
    """Log in, with the methods the server offers, over the TLS connection."""
    if not smtp.has_extn("auth"):
        raise SendError(f"{where} doesn't offer a login (AUTH)", Failure.PERMANENT)
    problem: SendError | None = None
    try:
        smtp.login(username, password)
    except UnicodeEncodeError:
        # Its object is the login, password and all: it is dropped here, unshown.
        problem = SendError(
            "the SMTP username or password holds a character outside ASCII, which can't be "
            "sent; nothing was sent",
            Failure.PERMANENT,
        )
    except smtplib.SMTPServerDisconnected:
        raise
    except smtplib.SMTPResponseException as error:
        problem = _refused(error.smtp_code, error.smtp_error, f"{where} refused the login")
    except smtplib.SMTPException as error:
        problem = SendError(
            f"{where} offers no login method that can be used ({_why(error)})", Failure.PERMANENT
        )
    finally:
        del password  # Keep it out of tracebacks that show local variables.
    if problem is not None:
        raise problem


def _connect_error(error: Exception, where: str) -> SendError:
    """Say what went wrong while connecting or logging in, before anything was sent."""
    if isinstance(error, ssl.SSLCertVerificationError):
        return SendError(
            f"{where}'s certificate doesn't verify ({error.verify_message}); nothing was sent",
            Failure.PERMANENT,
        )
    if isinstance(error, smtplib.SMTPNotSupportedError):
        return SendError(f"{where} doesn't offer {_why(error)}", Failure.PERMANENT)
    if isinstance(error, smtplib.SMTPResponseException):
        return _refused(error.smtp_code, error.smtp_error, f"{where} refused the connection")
    return SendError(f"couldn't reach {where}: {_why(error)}; nothing was sent", Failure.TRANSIENT)


def _refused(code: int, reply: bytes | str, what: str) -> SendError:
    """A refusal by the server: a ``4xx`` is transient, and anything else permanent."""
    failure = Failure.TRANSIENT if 400 <= code < 500 else Failure.PERMANENT
    return SendError(f"{what}: {code} {_text(reply)}; nothing was sent", failure, code=code)


def _refused_recipients(refused: Sequence[tuple[str, int, bytes]], where: str) -> SendError:
    """Refused recipients: permanent if any was refused for good, else transient."""
    codes = [code for _, code, _ in refused]
    permanent = any(not 400 <= code < 500 for code in codes)
    named = "; ".join(f"{recipient} ({code} {_text(reply)})" for recipient, code, reply in refused)
    return SendError(
        f"{where} refused {len(refused)} recipient{'s' if len(refused) > 1 else ''}: {named}; "
        "nothing was sent to anyone",
        Failure.PERMANENT if permanent else Failure.TRANSIENT,
        code=max(codes),
    )


def _text(reply: bytes | str) -> str:
    """A server's reply as text: untrusted, and shown through ``safe_line()`` (D20)."""
    text = reply.decode("utf-8", "replace") if isinstance(reply, bytes) else str(reply)
    return " ".join(text.split())


def _why(error: BaseException) -> str:
    """Say what an error was, without a traceback."""
    if isinstance(error, OSError) and error.strerror:
        return error.strerror
    return str(error) or type(error).__name__


def _close(smtp: smtplib.SMTP) -> None:
    """Say ``QUIT`` and close, or just close: a connection being ended can't fail the send."""
    try:
        smtp.quit()
    except smtplib.SMTPException, OSError:
        smtp.close()


def _verifies(context: object) -> bool:
    """Say whether a TLS context checks the server's certificate and host name: only an
    ``ssl.SSLContext`` itself counts, as for IMAP (``imap_adapter._verifies``)."""
    return (
        type(context) is ssl.SSLContext
        and context.verify_mode == ssl.CERT_REQUIRED
        and context.check_hostname
    )
