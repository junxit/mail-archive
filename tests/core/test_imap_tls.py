"""connect() over real TLS, to a scripted server on 127.0.0.1, with certificates made for the run.

These cover what the fake socket can't: that LOGIN and AUTHENTICATE go only over TLS, that a
certificate for another host is refused, and that nothing a man in the middle sends before TLS
begins survives into the session.
"""

import base64
import imaplib
import socket
import ssl
from collections.abc import Callable, Iterator

import imapclient
import pytest

from mail_archive.core.imap import ImapConnectionError, ImapLoginError
from mail_archive.core.imap_adapter import (
    GuardedIMAPClient,
    PasswordLogin,
    ReadOnlyImapSession,
    connect,
    verified_context,
)
from tests.core.test_imap_adapter import guard_refuses, leaked, shown
from tests.scripted_imap import (
    AFTER_LOGIN,
    CAPABILITIES,
    NON_ASCII_PASSWORD,
    PASSWORD,
    ScriptedServer,
)
from tests.tls_imap import Certificates, TlsImapServer, make_certificates

HOST = "127.0.0.1"
LOGIN = PasswordLogin("ines", PASSWORD)

#: Runs a test with each way a password goes: by LOGIN, and by AUTHENTICATE PLAIN.
both_logins = pytest.mark.parametrize(
    "login", [LOGIN, PasswordLogin("ines", NON_ASCII_PASSWORD)], ids=["LOGIN", "PLAIN"]
)


@pytest.fixture(scope="session")
def certificates(tmp_path_factory: pytest.TempPathFactory) -> Certificates:
    """Make a CA and server certificates once per run, or skip without openssl.

    Returns:
        The certificates.
    """
    try:
        return make_certificates(tmp_path_factory.mktemp("tls"))
    except FileNotFoundError:
        pytest.skip("openssl isn't on PATH; these tests use it to make certificates")


@pytest.fixture
def tls_server() -> Iterator[Callable[..., TlsImapServer]]:
    """Start TLS servers for a test, and stop them afterwards.

    Yields:
        A function that starts one, taking TlsImapServer's arguments.
    """
    servers: list[TlsImapServer] = []

    def start(*args: object, **kwargs: object) -> TlsImapServer:
        server = TlsImapServer(*args, **kwargs)  # type: ignore[arg-type]
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.close()


def trusting(certificates: Certificates) -> ssl.SSLContext:
    """Make a context that trusts only the test CA.

    Args:
        certificates: The test certificates.

    Returns:
        The context.
    """
    return verified_context(certificates.ca)


def sent(login: PasswordLogin, script: ScriptedServer) -> list[str | bytes]:
    """List what of a login reached a scripted server.

    Args:
        login: The login.
        script: The server.

    Returns:
        The login commands the server read, LOGIN or AUTHENTICATE, and the forms of the
        password it received: in UTF-8, as LOGIN sends it, and in the base64 of the PLAIN
        message that holds it. Empty if nothing of the login reached it.
    """
    message = b"\0" + login.username.encode() + b"\0" + login.password.encode()
    commands = [name for name in ("LOGIN", "AUTHENTICATE") if name in script.commands]
    forms = [login.password.encode(), base64.b64encode(message)]
    return [*commands, *(form for form in forms if form in script.received)]


def test_implicit_tls_carries_everything(
    certificates: Certificates, tls_server: Callable[..., TlsImapServer]
) -> None:
    """With implicit TLS, the first byte and every command after it go over TLS."""
    server = tls_server(certificates.server)
    with connect(HOST, server.port, login=LOGIN, ssl_context=trusting(certificates)) as session:
        assert isinstance(session._client.socket(), ssl.SSLSocket)
        assert session.status("INBOX").messages == 2
    assert server.tls_from == 0
    assert "LOGIN" in server.script.commands


def test_starttls_logs_in_only_after_tls_begins(
    certificates: Certificates, tls_server: Callable[..., TlsImapServer]
) -> None:
    """Before TLS the client sends only STARTTLS; LOGIN comes after the handshake."""
    server = tls_server(certificates.server, starttls=True)
    with connect(
        HOST, server.port, tls="starttls", login=LOGIN, ssl_context=trusting(certificates)
    ) as session:
        assert isinstance(session._client.socket(), ssl.SSLSocket)
    assert server.tls_from is not None
    assert server.script.commands[: server.tls_from] == ["STARTTLS"]
    assert "LOGIN" in server.script.commands[server.tls_from :]


@pytest.mark.parametrize("tls", ["implicit", "starttls"])
def test_a_password_outside_ascii_goes_by_authenticate_plain_over_tls(
    certificates: Certificates, tls_server: Callable[..., TlsImapServer], tls: str
) -> None:
    """LOGIN can't carry it, so it goes with AUTHENTICATE PLAIN, and only once TLS is up."""
    server = tls_server(certificates.server, starttls=tls == "starttls")
    with connect(
        HOST,
        server.port,
        tls=tls,  # type: ignore[arg-type]
        login=PasswordLogin("ines", NON_ASCII_PASSWORD),
        ssl_context=trusting(certificates),
    ) as session:
        assert session.status("INBOX").messages == 2
    assert server.tls_from is not None
    assert server.script.commands[: server.tls_from] == ([] if tls == "implicit" else ["STARTTLS"])
    assert "AUTHENTICATE" in server.script.commands[server.tls_from :]
    assert "LOGIN" not in server.script.commands


@pytest.mark.parametrize(
    ("before", "after", "command"),
    [
        (CAPABILITIES + " LOGINDISABLED", CAPABILITIES.replace(" AUTH=PLAIN", ""), "LOGIN"),
        (CAPABILITIES, CAPABILITIES + " LOGINDISABLED", "AUTHENTICATE"),
    ],
    ids=["LOGINDISABLED before TLS only", "LOGINDISABLED over TLS only"],
)
def test_only_what_the_server_announces_over_tls_decides_the_login(
    certificates: Certificates,
    tls_server: Callable[..., TlsImapServer],
    before: str,
    after: str,
    command: str,
) -> None:
    """A server can announce LOGINDISABLED in plain text and drop it after STARTTLS, as Dovecot
    does, and a man in the middle can add it or take it away before TLS. So whether ASCII
    credentials go with LOGIN or AUTHENTICATE PLAIN depends only on what the server announces
    once TLS is up."""
    script = ScriptedServer(capabilities=before)
    announced = b"* CAPABILITY %s\r\n" % after.encode()
    script.replies["CAPABILITY"] = lambda tag, sent: announced + b"%s OK done\r\n" % tag.encode()
    server = tls_server(certificates.server, starttls=True, script=script)
    with connect(
        HOST, server.port, tls="starttls", login=LOGIN, ssl_context=trusting(certificates)
    ) as session:
        assert session.status("INBOX").messages == 2
    assert server.script.commands[: server.tls_from] == ["STARTTLS"]
    assert [name for name in server.script.commands if name in ("LOGIN", "AUTHENTICATE")] == [
        command
    ]


@pytest.mark.parametrize("tls", ["implicit", "starttls"])
def test_a_server_that_disables_login_over_tls_without_auth_plain_gets_nothing(
    certificates: Certificates, tls_server: Callable[..., TlsImapServer], tls: str
) -> None:
    """A server that, once TLS is up, announces LOGINDISABLED and not AUTH=PLAIN leaves no way
    to send the password: connect() fails with an ImapLoginError that says why, and nothing of
    the login reaches the server."""
    script = ScriptedServer(capabilities=CAPABILITIES.replace(" AUTH=PLAIN", " LOGINDISABLED"))
    server = tls_server(certificates.server, starttls=tls == "starttls", script=script)
    with pytest.raises(ImapLoginError, match=r"doesn't offer AUTH=PLAIN.*\(LOGINDISABLED\)"):
        connect(
            HOST,
            server.port,
            tls=tls,  # type: ignore[arg-type]
            login=LOGIN,
            ssl_context=trusting(certificates),
        )
    assert server.tls_from is not None
    assert sent(LOGIN, server.script) == []


@both_logins
def test_capabilities_that_cant_be_read_after_login_are_a_connection_error(
    certificates: Certificates, tls_server: Callable[..., TlsImapServer], login: PasswordLogin
) -> None:
    """End to end: the login's reply carries no capabilities, so the session asks for them, and
    a reply of only the tagged OK makes connect() raise ImapConnectionError, not IMAPClient's
    AttributeError.

    imaplib 3.15 asks for them itself as the login completes, and gets them, so only the
    session's own CAPABILITY gets the bare OK.
    """
    script = ScriptedServer()
    script.replies["LOGIN"] = lambda tag, sent: b"%s OK Logged in\r\n" % tag.encode()
    script.sasl_replies = [lambda tag, line: b"%s OK Logged in\r\n" % tag.encode()]
    answers = iter([b"* CAPABILITY %s\r\n" % AFTER_LOGIN.encode()])
    script.replies["CAPABILITY"] = lambda tag, sent: (
        next(answers, b"") + b"%s OK done\r\n" % tag.encode()
    )
    server = tls_server(certificates.server, script=script)
    with pytest.raises(ImapConnectionError, match="couldn't be read"):
        connect(HOST, server.port, login=login, ssl_context=trusting(certificates))
    assert script.commands[1:] == ["CAPABILITY", "CAPABILITY"]


@both_logins
def test_capabilities_that_cant_be_read_as_the_login_completes_are_a_connection_error(
    certificates: Certificates, tls_server: Callable[..., TlsImapServer], login: PasswordLogin
) -> None:
    """End to end, against a server that answers every CAPABILITY with only the tagged OK, and
    accepts the login with a reply that carries no capabilities: imaplib asks for them as the
    login completes, and can't read the answer. The server accepted the password, so connect()
    raises ImapConnectionError, not ImapLoginError. It chains nothing, and with connect()'s frame
    and the TLS socket in the traceback, a crash screen would show nothing of the login."""
    script = ScriptedServer()
    script.replies["LOGIN"] = lambda tag, sent: b"%s OK Logged in\r\n" % tag.encode()
    script.sasl_replies = [script.replies["LOGIN"]]
    script.replies["CAPABILITY"] = lambda tag, sent: b"%s OK done\r\n" % tag.encode()
    server = tls_server(certificates.server, script=script)
    with pytest.raises(ImapConnectionError) as caught:
        connect(HOST, server.port, login=login, ssl_context=trusting(certificates))
    assert str(caught.value) == (
        f"couldn't read a reply from {HOST}:{server.port} while logging in"
    )
    assert script.commands == [
        "LOGIN" if login.password.isascii() else "AUTHENTICATE",
        "CAPABILITY",
    ]
    text = shown(caught.value)
    assert f"where = '{HOST}:{server.port}'" in text  # connect()'s locals are shown...
    assert leaked(text, login.username, login.password) == []  # ...and nothing of the login.
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    "login",
    [PasswordLogin("ines", "wrong horse"), PasswordLogin("ines", "wröng hörse")],
    ids=["LOGIN", "PLAIN"],
)
def test_a_refused_login_is_a_login_error(
    certificates: Certificates, tls_server: Callable[..., TlsImapServer], login: PasswordLogin
) -> None:
    """End to end, against a server that answers every CAPABILITY with only the tagged OK, as
    above, but refuses the password: connect() raises ImapLoginError, by LOGIN and by
    AUTHENTICATE PLAIN. It quotes the server, chains nothing, and shows nothing of the login.
    After a refusal, imaplib asks for no capabilities."""
    script = ScriptedServer()
    script.replies["CAPABILITY"] = lambda tag, sent: b"%s OK done\r\n" % tag.encode()
    server = tls_server(certificates.server, script=script)
    with pytest.raises(
        ImapLoginError, match=r"refused the login: \[AUTHENTICATIONFAILED\]"
    ) as caught:
        connect(HOST, server.port, login=login, ssl_context=trusting(certificates))
    assert script.commands == ["LOGIN" if login.password.isascii() else "AUTHENTICATE"]
    text = shown(caught.value)
    assert f"where = '{HOST}:{server.port}'" in text  # connect()'s locals are shown...
    assert leaked(text, login.username, login.password) == []  # ...and nothing of the login.
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@both_logins
def test_a_bug_during_the_login_shows_nothing_of_it(
    certificates: Certificates,
    tls_server: Callable[..., TlsImapServer],
    monkeypatch: pytest.MonkeyPatch,
    login: PasswordLogin,
) -> None:
    """End to end, with connect()'s frame and the TLS socket in the traceback: when the guard
    refuses the line that carries the login, as a bug would make it, the fresh exception that
    connect() raises leaves nothing of the login for a crash screen to show."""
    server = tls_server(certificates.server)
    guard_refuses(monkeypatch, server.script, login)
    with pytest.raises(RuntimeError, match="failed with ReadOnlyViolation") as caught:
        connect(HOST, server.port, login=login, ssl_context=trusting(certificates))
    text = shown(caught.value)
    assert f"where = '{HOST}:{server.port}'" in text  # connect()'s locals are shown...
    assert leaked(text, login.username, login.password) == []  # ...and nothing of the login.
    received = bytes(server.script.received).decode("latin-1")
    assert leaked(received, login.username, login.password) == []  # The guard kept it in.


@both_logins
@pytest.mark.parametrize("tls", ["implicit", "starttls"])
def test_a_certificate_for_another_host_is_refused(
    certificates: Certificates,
    tls_server: Callable[..., TlsImapServer],
    tls: str,
    login: PasswordLogin,
) -> None:
    """The CA is trusted, but the certificate names another host: no login, either way."""
    server = tls_server(certificates.wrong_host, starttls=tls == "starttls")
    with pytest.raises(ImapConnectionError, match="certificate"):
        connect(
            HOST,
            server.port,
            tls=tls,  # type: ignore[arg-type]
            login=login,
            ssl_context=trusting(certificates),
        )
    assert sent(login, server.script) == []


def test_what_arrives_before_tls_is_forgotten(
    certificates: Certificates, tls_server: Callable[..., TlsImapServer]
) -> None:
    """Replies a man in the middle slips in before TLS, after the greeting or before
    STARTTLS's OK, can't pose as the folders or the mail of the session (RFC 7457)."""
    script = ScriptedServer(
        after_greeting=b'* LIST () "/" Early\r\n',
        before_starttls=(
            b'* LIST (\\HasNoChildren \\Trash) "/" Forged\r\n'
            b"* 1 FETCH (UID 3 FLAGS (\\Flagged) RFC822.SIZE 6 BODY[] {6}\r\nforged)\r\n"
        ),
    )
    server = tls_server(certificates.server, starttls=True, script=script)
    with connect(
        HOST, server.port, tls="starttls", login=LOGIN, ssl_context=trusting(certificates)
    ) as session:
        names = {folder.name for folder in session.list_folders()}
        session.examine("INBOX")
        fetched = session.fetch_messages([3])
    assert names == {"INBOX", "Sent"}
    assert fetched == []


def wrapping_with(wrap: Callable[..., object]) -> ssl.SSLContext:
    """Make a context set to make both checks, with its wrap_socket replaced, as by a mistake.

    Args:
        wrap: What wraps the socket instead.

    Returns:
        The context.
    """
    context = verified_context()
    context.wrap_socket = wrap  # type: ignore[method-assign]
    return context


@both_logins
@pytest.mark.parametrize("tls", ["implicit", "starttls"])
def test_no_login_unless_tls_is_up(
    monkeypatch: pytest.MonkeyPatch, tls: str, login: PasswordLogin
) -> None:
    """If the connection somehow isn't TLS when the time comes to log in, nothing is sent."""
    server = ScriptedServer()
    monkeypatch.setattr(socket, "create_connection", server.accept)
    with pytest.raises(ImapConnectionError, match="TLS"):
        connect(HOST, tls=tls, login=login, ssl_context=wrapping_with(lambda sock, **kwargs: sock))
    assert sent(login, server) == []


@both_logins
@pytest.mark.parametrize("tls", ["implicit", "starttls"])
def test_no_login_unless_tls_verified_the_server(
    certificates: Certificates,
    tls_server: Callable[..., TlsImapServer],
    tls: str,
    login: PasswordLogin,
) -> None:
    """The context that wrapped the socket is the one checked: if it made neither check, the
    login isn't sent, however the context passed in was set."""
    unverified = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    unverified.check_hostname = False
    unverified.verify_mode = ssl.CERT_NONE
    server = tls_server(certificates.server, starttls=tls == "starttls")
    with pytest.raises(ImapConnectionError, match="verified"):
        connect(
            HOST,
            server.port,
            tls=tls,  # type: ignore[arg-type]
            login=login,
            ssl_context=wrapping_with(unverified.wrap_socket),
        )
    assert server.tls_from is not None
    assert sent(login, server.script) == []


def test_a_client_whose_connection_has_no_guard_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If IMAPClient ever opened its connection some other way, the client refuses to exist."""
    server = ScriptedServer()
    monkeypatch.setattr(socket, "create_connection", server.accept)
    monkeypatch.setattr(GuardedIMAPClient, "_create_IMAP4", imapclient.IMAPClient._create_IMAP4)
    with pytest.raises(TypeError, match="guard"):
        GuardedIMAPClient(HOST, 143, ssl=False)
    assert server.closed


def test_a_session_needs_a_guarded_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    """A guarded client whose connection was swapped for a plain one can't make a session."""
    server = ScriptedServer()
    monkeypatch.setattr(socket, "create_connection", server.accept)
    client = GuardedIMAPClient(HOST, 143, ssl=False)
    client.login("ines", PASSWORD)
    client._imap = imaplib.IMAP4.__new__(imaplib.IMAP4)
    with pytest.raises(TypeError, match="guard"):
        ReadOnlyImapSession(client)
