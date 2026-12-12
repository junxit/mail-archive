"""An aiosmtpd server on 127.0.0.1, behind real TLS, that records what it is sent (#18).

:func:`~mail_archive.core.send.connect_smtp` insists on verified TLS, from the first byte or
after ``STARTTLS``, and on a login. :class:`SmtpTestServer` gives it both, with the throwaway
certificates of ``tests/tls_imap.py``, on an event loop in a thread of its own, and records each
login and each message it takes, byte for byte, with the commands' arguments.

    with SmtpTestServer(certificates, starttls=True) as server:
        connection = connect_smtp(server.config, password=PASSWORD, ssl_context=server.client)
"""

import asyncio
import ssl
import threading
import warnings
from dataclasses import dataclass, field
from types import TracebackType
from typing import Self

# aiosmtpd 1.4.6, its latest release, imports typing.ByteString, which Python 3.15 deprecates
# (to be removed in 3.17), so loading it warns, and -W error would fail every test that uses it.
# The warning is let through here, as narrowly as conftest.py lets one through: this message,
# this category, and only while aiosmtpd loads.
with warnings.catch_warnings():
    warnings.filterwarnings("ignore", message=r"'typing\.ByteString'", category=DeprecationWarning)
    from aiosmtpd.smtp import SMTP, AuthResult, LoginPassword

from mail_archive.config import SmtpServer, make_smtp_server
from tests.tls_imap import Certificates

USERNAME = "sender@example.com"
PASSWORD = "the right password"  # noqa: S105 - a test server's.


@dataclass
class Received:
    """A message the server took.

    Attributes:
        sender: ``MAIL FROM``'s address.
        recipients: Each ``RCPT TO``'s address.
        data: The message's bytes, as they arrived, dots unstuffed.
        options: ``MAIL FROM``'s options, such as ``BODY=8BITMIME``.
        tls: Whether the connection was TLS when the message came.
    """

    sender: str
    recipients: list[str]
    data: bytes
    options: list[str]
    tls: bool


@dataclass
class Handler:
    """What the server does with each command it hands on, and what it records.

    Attributes:
        received: The messages taken, in order.
        logins: Each login tried, as ``(username, password, tls)``.
        refuse_recipients: Recipients to refuse, with the reply for each, such as
            ``"550 5.1.1 No such user"``.
        data_reply: The reply to the message instead of 250, such as ``"451 4.3.0 Try later"``.
        drop_after_data: Close the connection once the message has arrived, without a reply.
    """

    received: list[Received] = field(default_factory=list)
    logins: list[tuple[str, str, bool]] = field(default_factory=list)
    refuse_recipients: dict[str, str] = field(default_factory=dict)
    data_reply: str | None = None
    drop_after_data: bool = False

    async def handle_RCPT(  # noqa: N802 - aiosmtpd's name.
        self, server: SMTP, session: object, envelope: object, address: str, options: list[str]
    ) -> str:
        """Refuse a recipient named in :attr:`refuse_recipients`, else take it."""
        if address in self.refuse_recipients:
            return self.refuse_recipients[address]
        envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(  # noqa: N802 - aiosmtpd's name.
        self, server: SMTP, session: object, envelope: object
    ) -> str:
        """Record the message, then answer as told."""
        self.received.append(
            Received(
                sender=envelope.mail_from,
                recipients=list(envelope.rcpt_tos),
                data=envelope.original_content,
                options=list(envelope.mail_options),
                tls=server.transport.get_extra_info("sslcontext") is not None,
            )
        )
        if self.drop_after_data:
            server.transport.abort()
        return self.data_reply or "250 2.0.0 Ok: queued as TEST1"

    def authenticate(
        self, server: SMTP, session: object, envelope: object, mechanism: str, data: object
    ) -> AuthResult:
        """Take the one right login, and record every one tried."""
        if not isinstance(data, LoginPassword):
            return AuthResult(success=False, handled=False)
        username, password = data.login.decode(), data.password.decode()
        tls = server.transport.get_extra_info("sslcontext") is not None
        self.logins.append((username, password, tls))
        # Not handled, so that aiosmtpd answers a failure with 535 itself.
        return AuthResult(success=(username, password) == (USERNAME, PASSWORD), handled=False)


class SmtpTestServer:
    """aiosmtpd on 127.0.0.1, with implicit TLS or STARTTLS, which requires a login.

    Attributes:
        handler: What it does and records.
        port: Its port.
        client: A TLS context that trusts the test CA, for the client.
        config: An SMTP server entry, as the config file gives one, that reaches it.
    """

    def __init__(
        self,
        certificates: Certificates,
        *,
        starttls: bool = False,
        offer_starttls: bool = True,
        certificate: tuple[object, object] | None = None,
        smtputf8: bool = True,
        handler: Handler | None = None,
    ) -> None:
        """Lay the server out; :meth:`__enter__` starts it.

        Args:
            certificates: The test CA and its certificates.
            starttls: Start in the clear and offer ``STARTTLS``, rather than TLS at once.
            offer_starttls: With ``starttls``, whether ``STARTTLS`` is offered at all.
            certificate: The certificate and key to serve, instead of the right one.
            smtputf8: Whether it offers ``SMTPUTF8``.
            handler: What it does with commands, instead of a new :class:`Handler`.
        """
        self.handler = handler or Handler()
        self._starttls = starttls
        self._offer_starttls = offer_starttls
        self._smtputf8 = smtputf8
        self._server_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        self._server_context.load_cert_chain(*(certificate or certificates.server))
        self.client = ssl.create_default_context(cafile=certificates.ca)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._server: asyncio.Server | None = None
        self.port = 0

    @property
    def config(self) -> SmtpServer:
        """An SMTP server entry that reaches this server, with its login."""
        return make_smtp_server(
            {
                "name": "test",
                "host": "127.0.0.1",
                "port": self.port,
                "tls": "starttls" if self._starttls else "implicit",
                "username": USERNAME,
            }
        )

    def _protocol(self) -> SMTP:
        tls = self._starttls and self._offer_starttls
        with warnings.catch_warnings():
            # aiosmtpd tells a TLS connection only by STARTTLS, so with implicit TLS it must be
            # told not to require TLS for the login, and it warns: the connection is TLS anyway.
            warnings.filterwarnings(
                "ignore", message="Requiring AUTH while not requiring TLS", category=UserWarning
            )
            return SMTP(
                self.handler,
                hostname="smtp.test",
                enable_SMTPUTF8=self._smtputf8,
                tls_context=self._server_context if tls else None,
                require_starttls=tls,
                auth_required=True,
                auth_require_tls=self._starttls,
                authenticator=self.handler.authenticate,
                loop=self._loop,
            )

    def __enter__(self) -> Self:
        """Start the server, in its thread."""
        ssl_context = None if self._starttls else self._server_context
        made = self._loop.create_server(self._protocol, "127.0.0.1", 0, ssl=ssl_context)
        self._server = self._loop.run_until_complete(made)
        self.port = self._server.sockets[0].getsockname()[1]
        self._thread.start()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Stop the server and its thread, and close its loop."""
        server = self._server

        async def stop() -> None:
            if server is not None:
                server.close()
                server.close_clients()
                await server.wait_closed()

        asyncio.run_coroutine_threadsafe(stop(), self._loop).result(timeout=10)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=10)
        self._loop.close()
