"""Tests for the IMAPClient adapter, run against a scripted server with no network.

The contract suite runs the adapter against Dovecot in CI's integration job. These tests cover
what that suite can't reach: every IMAPClient write meeting the guard, the TLS and login rules,
and replies that a well-behaved server never sends.
"""

import base64
import contextlib
import imaplib
import io
import logging
import re
import socket
import sqlite3
import ssl
import sys
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import imapclient
import pytest
import rich
from imapclient import imap_utf7
from imapclient.exceptions import LoginError
from imapclient.imapclient import Quota
from rich.console import Console
from rich.traceback import Traceback

from mail_archive.core import db, imap_adapter, imap_guard
from mail_archive.core.identity import normalize_message_id
from mail_archive.core.imap import (
    ImapCommandError,
    ImapConnectionError,
    ImapLoginError,
    ImapLoginNotOffered,
    ImapLoginUnsendable,
    ImapSession,
)
from mail_archive.core.imap_adapter import (
    MAX_MIME_DEPTH,
    MAX_SEARCH_UIDS,
    GuardedIMAPClient,
    PasswordLogin,
    ReadOnlyImapSession,
    SaslLogin,
    _body_part,
    _envelope,
    _esearch_uids,
    _folder_name,
    _internal_date,
    _labels,
    _log_in,
    _Plain,
    _uid_set,
    _Unreadable,
    connect,
    verified_context,
)
from mail_archive.core.imap_guard import ReadOnlyViolation
from mail_archive.core.models import (
    Address,
    FlagRow,
    FolderInfo,
    FolderStatus,
    IdentityRow,
    SelectInfo,
)
from mail_archive.core.sync import sync_account
from mail_archive.core.vault import message_id_of
from tests.scripted_imap import (
    AFTER_LOGIN,
    CAPABILITIES,
    NON_ASCII_PASSWORD,
    PASSWORD,
    ScriptedServer,
    dovecot_header_fields,
)

HOST = "imap.example.test"


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> ScriptedServer:
    """A scripted server that every new connection in the test reaches.

    Returns:
        The server.
    """
    scripted = ScriptedServer()
    monkeypatch.setattr(socket, "create_connection", scripted.accept)
    return scripted


def plain_client(*, login: bool = True, writable: bool = False) -> GuardedIMAPClient:
    """Open a guarded client in plain text, as only tests do, and log in.

    Args:
        login: Whether to log in.
        writable: Whether its connection is a writable one, as the TUI's writes have (#9).

    Returns:
        The client.
    """
    client = GuardedIMAPClient(HOST, 143, ssl=False, writable=writable)
    if login:
        client.login("ines", PASSWORD)
    return client


@pytest.fixture
def session(server: ScriptedServer) -> Iterator[ReadOnlyImapSession]:
    """A session on the scripted server.

    Yields:
        The session.
    """
    with ReadOnlyImapSession(plain_client()) as opened:
        yield opened


def reply(data: bytes) -> Callable[[str, bytes], bytes]:
    """Make a scripted reply: some untagged data, then OK.

    Args:
        data: The untagged lines.

    Returns:
        The reply.
    """
    return lambda tag, command: data + b"%s OK done\r\n" % tag.encode()


def literal(data: bytes) -> bytes:
    """Write bytes as an IMAP literal.

    Args:
        data: The bytes.

    Returns:
        ``{n}`` and CRLF, then the bytes.
    """
    return b"{%d}\r\n" % len(data) + data


def leaked(text: str, username: str, password: str) -> list[str]:
    """Find a login's password in some text, in any form it could take there.

    The forms are the password as it is and as ``ascii()`` escapes it, the repr of its UTF-8
    bytes, and the base64 of the PLAIN message that holds it, as it goes on the wire.

    Args:
        text: The text, such as a log or an error message.
        username: The login's username.
        password: Its password.

    Returns:
        The forms found in the text: none, if the password didn't leak.
    """
    message = b"\0" + username.encode() + b"\0" + password.encode()
    forms = [
        password,
        ascii(password)[1:-1],
        repr(password.encode())[2:-1],
        base64.b64encode(message).decode(),
    ]
    return [form for form in forms if form in text]


def shown(error: BaseException) -> str:
    """Show an error as Textual's crash screen does, and whatever else its frames hold.

    The crash screen renders the traceback with every frame's local variables, through Rich, as
    ``App._fatal_error`` does. To that this adds the repr of each exception in the chain,
    followed through ``__cause__`` and ``__context__`` whether or not the context is suppressed,
    and of the locals of every frame in each one's traceback. For an IMAP client among those
    locals, it adds the client's attributes and its connection's too, such as imaplib's record
    of the lines it sent.

    Args:
        error: The error.

    Returns:
        The text.
    """
    screen = io.StringIO()
    Console(file=screen, width=1_000, color_system=None).print(
        Traceback.from_exception(
            type(error),
            error,
            error.__traceback__,
            width=None,
            show_locals=True,
            locals_max_length=5,
            suppress=[rich],
        )
    )
    parts = [screen.getvalue()]
    chain: list[BaseException | None] = [error]
    seen: list[BaseException] = []
    while chain:
        link = chain.pop()
        if link is None or any(link is other for other in seen):
            continue
        seen.append(link)
        parts.append(repr(link))
        trace = link.__traceback__
        while trace is not None:
            frame_locals = dict(trace.tb_frame.f_locals)
            parts.append(repr(frame_locals))
            parts += [
                repr(vars(value)) + repr(vars(value._imap))
                for value in frame_locals.values()
                if isinstance(value, imapclient.IMAPClient)
            ]
            trace = trace.tb_next
        chain += [link.__cause__, link.__context__]
    return "\n".join(parts)


# Every IMAPClient method that writes, and every fetch that sets \Seen.
WRITES: dict[str, Callable[[GuardedIMAPClient], object]] = {
    "add_flags": lambda c: c.add_flags([3], [b"\\Seen"]),
    "remove_flags": lambda c: c.remove_flags([3], [b"\\Seen"]),
    "set_flags": lambda c: c.set_flags([3], [b"\\Flagged"]),
    "delete_messages": lambda c: c.delete_messages([3]),
    "add_gmail_labels": lambda c: c.add_gmail_labels([3], ["Receipts"]),
    "remove_gmail_labels": lambda c: c.remove_gmail_labels([3], ["Receipts"]),
    "set_gmail_labels": lambda c: c.set_gmail_labels([3], ["Receipts"]),
    "copy": lambda c: c.copy([3], "Archive"),
    "move": lambda c: c.move([3], "Archive"),
    "expunge": lambda c: c.expunge(),
    "expunge of some UIDs": lambda c: c.expunge([3]),
    "uid_expunge": lambda c: c.uid_expunge([3]),
    "append": lambda c: c.append("INBOX", b"Subject: hi\r\n\r\nHello\r\n"),
    "multiappend": lambda c: c.multiappend("INBOX", [b"Subject: hi\r\n\r\nHello\r\n"]),
    "create_folder": lambda c: c.create_folder("Projects"),
    "delete_folder": lambda c: c.delete_folder("Projects"),
    "rename_folder": lambda c: c.rename_folder("Projects", "Old projects"),
    "subscribe_folder": lambda c: c.subscribe_folder("Projects"),
    "unsubscribe_folder": lambda c: c.unsubscribe_folder("Projects"),
    "setacl": lambda c: c.setacl("INBOX", "someone", "lr"),
    "set_quota": lambda c: c.set_quota([Quota("", "STORAGE", b"0", b"1024")]),
    "select_folder read-write": lambda c: c.select_folder("INBOX"),
    "close_folder": lambda c: c.close_folder(),
    "unselect_folder": lambda c: c.unselect_folder(),
    "fetch RFC822": lambda c: c.fetch([3], ["RFC822"]),
    "fetch RFC822.TEXT": lambda c: c.fetch([3], ["RFC822.TEXT"]),
    "fetch BODY[]": lambda c: c.fetch([3], ["FLAGS", "BODY[]"]),
    "fetch BODY[TEXT]": lambda c: c.fetch([3], ["BODY[TEXT]"]),
    "fetch BINARY[1]": lambda c: c.fetch([3], ["BINARY[1]"]),
}


@pytest.mark.parametrize("write", WRITES.values(), ids=WRITES.keys())
def test_imapclient_writes_never_reach_the_socket(
    server: ScriptedServer, write: Callable[[GuardedIMAPClient], object]
) -> None:
    """Each IMAPClient method that writes raises before a byte of its command is sent."""
    client = plain_client()
    # Cached now, so a method that checks a capability first sends nothing before its command.
    client.capabilities()
    client.select_folder("INBOX", readonly=True)
    sent = bytes(server.received)
    with pytest.raises(ReadOnlyViolation):
        write(client)
    assert bytes(server.received) == sent


def test_imapclient_reads_get_through(server: ScriptedServer) -> None:
    """IMAPClient's read-only commands reach the server, IDLE and its DONE included."""
    server.replies["NAMESPACE"] = reply(b'* NAMESPACE (("" "/")) NIL NIL\r\n')
    client = plain_client()
    # IMAPClient may take the capabilities from LOGIN's reply, depending on imaplib's version,
    # so ask imaplib for them as well, which always sends CAPABILITY.
    client.capabilities()
    client._imap.capability()
    client.namespace()
    client.id_({"name": "mail-archive"})
    client.list_folders()
    client.folder_status("INBOX", ["MESSAGES"])
    client.select_folder("INBOX", readonly=True)
    client.search("ALL")
    client.fetch([3], ["FLAGS", "BODY.PEEK[HEADER]"])
    client.noop()
    client.idle()
    client.idle_done()
    client.logout()
    assert "CAPABILITY" in server.commands
    assert [name for name in server.commands if name != "CAPABILITY"] == [
        "LOGIN",
        "NAMESPACE",
        "ID",
        "LIST",
        "STATUS",
        "EXAMINE",
        "UID SEARCH",
        "UID FETCH",
        "NOOP",
        "IDLE",
        "LOGOUT",
    ]
    assert b"\r\nDONE\r\n" in server.received


@pytest.mark.parametrize(
    ("log_in", "response"),
    [
        (
            lambda c: c.sasl_login("PLAIN", lambda challenge: "\0ines\0" + PASSWORD),
            f"\0ines\0{PASSWORD}".encode(),
        ),
        (
            lambda c: c.oauth2_login("ines@example.com", "a-token"),
            b"user=ines@example.com\1auth=Bearer a-token\1\1",
        ),
    ],
    ids=["PLAIN", "XOAUTH2"],
)
def test_sasl_logins_go_through_the_guard(
    server: ScriptedServer, log_in: Callable[[GuardedIMAPClient], object], response: bytes
) -> None:
    """AUTHENTICATE's responses pass as SASL responses."""
    log_in(plain_client(login=False))
    assert server.sasl_responses == [base64.b64encode(response)]


def test_the_client_waits_for_the_server_to_ask_for_each_literal(server: ScriptedServer) -> None:
    """LITERAL+ is hidden, so an 8-bit search term goes as a literal the server asks for."""
    client = plain_client()
    assert "LITERAL+" in AFTER_LOGIN
    assert not client.has_capability("LITERAL+")
    assert not client.has_capability(b"literal-")
    assert client.has_capability("IDLE")
    client.select_folder("INBOX", readonly=True)
    client.search(["TEXT", "café"], charset="UTF-8")
    assert b"TEXT {5}\r\ncaf\xc3\xa9\r\n" in server.received
    assert b"+}" not in server.received


def test_the_client_never_runs_a_command_as_its_connection() -> None:
    """IMAPClient's stream mode would bypass the socket the guard watches."""
    with pytest.raises(ValueError, match="socket"):
        GuardedIMAPClient("openssl s_client -connect imap.example.test:993", ssl=False, stream=True)


class _WrapsUnverified(ssl.SSLContext):
    """A context set to make both checks, whose wrap_socket uses one that makes neither."""

    def wrap_socket(self, sock: socket.socket, **kwargs: object) -> ssl.SSLSocket:  # type: ignore[override]
        unverified = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        unverified.check_hostname = False
        unverified.verify_mode = ssl.CERT_NONE
        return unverified.wrap_socket(sock, **kwargs)  # type: ignore[arg-type]


def test_connect_refuses_a_context_that_skips_a_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """A TLS context that doesn't check the certificate or the host name is refused at once, and
    so is any context other than an ssl.SSLContext itself, whose settings could mislead."""
    attempts: list[object] = []
    monkeypatch.setattr(socket, "create_connection", lambda *args, **kwargs: attempts.append(args))
    no_host_check = ssl.create_default_context()
    no_host_check.check_hostname = False
    no_checks = ssl.create_default_context()
    no_checks.check_hostname = False
    no_checks.verify_mode = ssl.CERT_NONE
    subclass = _WrapsUnverified(ssl.PROTOCOL_TLS_CLIENT)
    assert subclass.verify_mode == ssl.CERT_REQUIRED
    assert subclass.check_hostname
    for context in (no_host_check, no_checks, subclass):
        with pytest.raises(ValueError, match="never skips"):
            connect(HOST, login=PasswordLogin("ines", PASSWORD), ssl_context=context)
    with pytest.raises(ValueError, match="tls must be"):
        connect(HOST, login=PasswordLogin("ines", PASSWORD), tls="none")  # type: ignore[arg-type]
    assert attempts == []


def test_the_default_context_verifies() -> None:
    """verified_context() checks the certificate and the host name."""
    context = verified_context()
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
    assert context.minimum_version >= ssl.TLSVersion.TLSv1_2


def test_starttls_is_required_before_logging_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server that doesn't offer STARTTLS never sees the password."""
    server = ScriptedServer(capabilities="IMAP4rev1 AUTH=PLAIN")
    monkeypatch.setattr(socket, "create_connection", server.accept)
    with pytest.raises(ImapConnectionError, match="doesn't offer STARTTLS"):
        connect(HOST, tls="starttls", login=PasswordLogin("ines", PASSWORD))
    assert server.commands == []
    assert PASSWORD.encode() not in server.received
    assert server.closed


def test_plain_text_after_starttls_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Text that arrives with STARTTLS's OK, before TLS, could be a forged reply."""
    server = ScriptedServer(after_starttls=b"* CAPABILITY IMAP4rev1 AUTH=PLAIN\r\n")
    monkeypatch.setattr(socket, "create_connection", server.accept)
    with pytest.raises(ImapConnectionError, match="before TLS began"):
        connect(HOST, tls="starttls", login=PasswordLogin("ines", PASSWORD))
    assert server.commands == ["STARTTLS"]
    assert server.closed


@pytest.mark.parametrize(
    ("password", "command"),
    [("wrong horse", "LOGIN"), ("wröng hörse", "AUTHENTICATE")],
    ids=["LOGIN", "PLAIN"],
)
def test_a_refused_login_says_why_without_the_password(
    server: ScriptedServer, password: str, command: str
) -> None:
    """The error quotes the server, never the password, and chains no exception."""
    with pytest.raises(ImapLoginError, match="AUTHENTICATIONFAILED") as caught:
        _log_in(plain_client(login=False), PasswordLogin("ines", password), "x:143")
    assert server.commands == [command]
    assert password not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    ("username", "password"),
    [
        ("ines", "two\r\nlines"),
        ("ines", "nul\0byte"),
        ("ines", "pass\x01word"),
        ("ines", "pass\x1bword"),
        ("ines", "pass\x7fword"),
        ("in\x1bes", PASSWORD),
    ],
    ids=["CRLF", "NUL", "SOH", "ESC", "DEL", "ESC in the username"],
)
def test_a_password_login_cant_send_is_refused_unsent(
    server: ScriptedServer, username: str, password: str
) -> None:
    """LOGIN can't carry a line break or a NUL, and the guard passes no other control
    character than tab: nothing of such a login is sent. A changed password mends that, not the
    server's configuration (#153), and the error says it is mail-archive's refusal, not the
    server's (#271)."""
    client = plain_client(login=False)
    sent = bytes(server.received)
    with pytest.raises(ImapLoginError, match="can't send") as caught:
        _log_in(client, PasswordLogin(username, password), "x:143")
    assert bytes(server.received) == sent
    assert caught.value.__context__ is None
    assert not isinstance(caught.value, ImapLoginNotOffered)
    assert isinstance(caught.value, ImapLoginUnsendable)
    assert password not in str(caught.value)


@pytest.mark.parametrize("disabled", [False, True], ids=["LOGIN allowed", "LOGINDISABLED"])
@pytest.mark.parametrize("field", ["username", "password"])
def test_a_login_is_sent_whole_or_refused_unsent(
    monkeypatch: pytest.MonkeyPatch, field: str, disabled: bool
) -> None:
    """Whatever character a username or password holds, the guard never has to stop the login.

    Printable ASCII and tab go with LOGIN, and every other character outside ASCII with
    AUTHENTICATE PLAIN, except a lone surrogate. When the server disables LOGIN, everything goes
    with AUTHENTICATE PLAIN, except a NUL or a lone surrogate, which PLAIN can't carry. Any other
    character is refused with ImapLoginError before a byte of the login is sent.
    """
    capabilities = CAPABILITIES + (" LOGINDISABLED" if disabled else "")
    for code in (*range(0x100), 0x2028, 0x202E, 0xD800, 0xDFFF, 0xFEFF, 0x65E5, 0x1D11E):
        server = ScriptedServer(capabilities=capabilities)
        monkeypatch.setattr(socket, "create_connection", server.accept)
        client = plain_client(login=False)
        sent = len(server.received)
        text = f"a{chr(code)}b"
        login = PasswordLogin(text, PASSWORD)
        if field == "password":
            login = PasswordLogin("ines", text)
        message = ""
        try:
            _log_in(client, login, "x:143")
        except ImapLoginError as error:
            message = str(error)
        except RuntimeError as error:  # What _log_in raises when the guard stops the login.
            pytest.fail(f"a login holding U+{code:04X} failed: {error}")
        if code == 0 or 0xD800 <= code <= 0xDFFF:
            command = None
        elif disabled:
            command = "AUTHENTICATE"
        elif code == 0x09 or 0x20 <= code <= 0x7E:
            command = "LOGIN"
        elif code < 0x80:
            command = None
        else:
            command = "AUTHENTICATE"
        assert ("can't send" in message) is (command is None), f"U+{code:04X}"
        assert server.commands == ([command] if command else []), f"U+{code:04X}"
        assert (len(server.received) > sent) is (command is not None), f"U+{code:04X}"


def test_a_sasl_login_sends_the_mechanisms_response(server: ScriptedServer) -> None:
    """A SaslLogin's respond() answers the server's challenge."""
    challenges: list[bytes] = []

    def respond(challenge: bytes) -> bytes:
        challenges.append(challenge)
        return b"\0ines\0" + PASSWORD.encode()

    _log_in(plain_client(login=False), SaslLogin("PLAIN", respond), "x:143")
    assert challenges == [b""]
    assert server.sasl_responses == [base64.b64encode(f"\0ines\0{PASSWORD}".encode())]


def test_a_mechanism_the_server_lacks_isnt_tried(server: ScriptedServer) -> None:
    """XOAUTH2 isn't sent to a server that doesn't offer AUTH=XOAUTH2, whose configuration is
    then what stands in the way (#153)."""
    with pytest.raises(ImapLoginNotOffered, match="XOAUTH2") as caught:
        _log_in(plain_client(login=False), SaslLogin("xoauth2", lambda challenge: b""), "x:143")
    assert caught.value.needs == "AUTH=XOAUTH2"
    assert "AUTHENTICATE" not in server.commands


@pytest.mark.parametrize(
    ("username", "password"),
    [("ines", NON_ASCII_PASSWORD), ("inés", PASSWORD), ("inés", NON_ASCII_PASSWORD)],
    ids=["password", "username", "both"],
)
def test_a_login_outside_ascii_goes_by_authenticate_plain(
    server: ScriptedServer, caplog: pytest.LogCaptureFixture, username: str, password: str
) -> None:
    """A username or password outside ASCII logs in with AUTHENTICATE PLAIN (RFC 4616).

    Its one response, sent after the server's challenge, is base64 for an empty authorization
    identity, the username and the password, separated by NULs, in UTF-8. The server checks the
    password, nothing of the login is logged, and the session works afterwards.
    """
    caplog.set_level(logging.DEBUG)
    client = plain_client(login=False)
    _log_in(client, PasswordLogin(username, password), "x:143")
    message = b"\0" + username.encode() + b"\0" + password.encode()
    assert server.commands == ["AUTHENTICATE"]
    assert b" AUTHENTICATE PLAIN\r\n" in server.received
    assert server.sasl_responses == [base64.b64encode(message)]
    with ReadOnlyImapSession(client) as session:
        assert session.status("INBOX").messages == 2
    assert leaked(caplog.text, username, password) == []


def test_a_login_outside_ascii_needs_auth_plain(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server without AUTH=PLAIN gets nothing of such a login, and the error says why, as one
    the server's configuration stands in the way of, naming what it would have to offer (#153)."""
    server = ScriptedServer(capabilities=CAPABILITIES.replace(" AUTH=PLAIN", ""))
    assert "AUTH=PLAIN" not in server.capabilities
    monkeypatch.setattr(socket, "create_connection", server.accept)
    client = plain_client(login=False)
    sent = bytes(server.received)
    with pytest.raises(ImapLoginNotOffered, match="doesn't offer AUTH=PLAIN") as caught:
        _log_in(client, PasswordLogin("ines", NON_ASCII_PASSWORD), "x:143")
    assert caught.value.needs == "AUTH=PLAIN"
    assert "outside ASCII, which LOGIN can't send" in str(caught.value)
    assert NON_ASCII_PASSWORD not in str(caught.value)
    assert caught.value.__context__ is None
    assert bytes(server.received) == sent


def test_a_server_that_disables_login_gets_authenticate_plain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client must not send LOGIN to a server that announces LOGINDISABLED (RFC 9051, section
    6.2.3), so ASCII credentials go with AUTHENTICATE PLAIN instead, and the session works."""
    server = ScriptedServer(capabilities=CAPABILITIES + " LOGINDISABLED")
    monkeypatch.setattr(socket, "create_connection", server.accept)
    client = plain_client(login=False)
    _log_in(client, PasswordLogin("ines", PASSWORD), "x:143")
    assert server.commands == ["AUTHENTICATE"]
    assert b" AUTHENTICATE PLAIN\r\n" in server.received
    assert server.sasl_responses == [base64.b64encode(f"\0ines\0{PASSWORD}".encode())]
    with ReadOnlyImapSession(client) as session:
        assert session.status("INBOX").messages == 2
    assert "LOGIN" not in server.commands


def test_a_server_that_disables_login_without_auth_plain_gets_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With LOGIN disabled and no AUTH=PLAIN, there is no way left to send the password: nothing
    of the login is sent, and the error says why, as one the server's configuration stands in
    the way of, naming what it would have to offer (#153)."""
    server = ScriptedServer(capabilities=CAPABILITIES.replace(" AUTH=PLAIN", " LOGINDISABLED"))
    assert "AUTH=PLAIN" not in server.capabilities
    monkeypatch.setattr(socket, "create_connection", server.accept)
    client = plain_client(login=False)
    sent = bytes(server.received)
    with pytest.raises(ImapLoginNotOffered, match="doesn't offer AUTH=PLAIN") as caught:
        _log_in(client, PasswordLogin("ines", PASSWORD), "x:143")
    assert caught.value.needs == "AUTH=PLAIN"
    assert "it disables LOGIN (LOGINDISABLED)" in str(caught.value)
    assert PASSWORD not in str(caught.value)
    assert caught.value.__context__ is None
    assert bytes(server.received) == sent


@pytest.mark.parametrize(
    ("username", "password"),
    [
        ("ines", "pässword\0"),
        ("in\0és", PASSWORD),
        ("ines", "pässword\ud800"),
        ("in\udfffes", NON_ASCII_PASSWORD),
    ],
    ids=["NUL", "NUL in the username", "lone surrogate", "lone surrogate in the username"],
)
def test_a_plain_login_cant_send_is_refused_unsent(
    server: ScriptedServer, username: str, password: str
) -> None:
    """A NUL would end a part of the PLAIN message early, and UTF-8 can't encode a lone
    surrogate: nothing of such a login is sent, not even AUTHENTICATE. No server's
    configuration would carry it, so it isn't one the server stands in the way of (#153), and
    the error says it is mail-archive's refusal, not the server's (#271)."""
    client = plain_client(login=False)
    sent = bytes(server.received)
    with pytest.raises(ImapLoginError, match="NUL or invalid Unicode") as caught:
        _log_in(client, PasswordLogin(username, password), "x:143")
    assert bytes(server.received) == sent
    assert caught.value.__context__ is None
    assert not isinstance(caught.value, ImapLoginNotOffered)
    assert isinstance(caught.value, ImapLoginUnsendable)
    assert password not in str(caught.value)


def test_plain_answers_one_challenge_and_cancels_any_other() -> None:
    """PLAIN has one message, so a second challenge gets None, which imaplib sends as ``*``,
    and the responder notes that it canceled."""
    respond = _Plain(PasswordLogin("inés", NON_ASCII_PASSWORD))
    assert respond(b"") == "\0inés\0".encode() + NON_ASCII_PASSWORD.encode()
    assert not respond.canceled
    assert respond(b"") is None
    assert respond(b"more") is None
    assert respond.canceled


def test_a_challenge_that_isnt_base64_ends_the_login(server: ScriptedServer) -> None:
    """imaplib can't decode it, so no response is sent, and the error blames the server."""
    server.replies["AUTHENTICATE"] = lambda tag, command: b"+ Ready\r\n"
    with pytest.raises(ImapConnectionError, match="isn't base64") as caught:
        _log_in(plain_client(login=False), PasswordLogin("ines", NON_ASCII_PASSWORD), "x:143")
    assert server.received.endswith(b" AUTHENTICATE PLAIN\r\n")
    assert server.sasl_responses == []
    assert caught.value.__context__ is None


def test_a_connection_lost_asking_for_auth_plain_is_a_connection_error(
    server: ScriptedServer,
) -> None:
    """After STARTTLS, IMAPClient asks the server for its capabilities again before login, and
    a connection lost then is an ImapConnectionError, like any other."""
    client = plain_client(login=False)
    client._starttls_done = True  # As after STARTTLS, so the capabilities are asked for again.
    server.replies["CAPABILITY"] = lambda tag, command: b""
    with pytest.raises(ImapConnectionError, match="failed while logging in"):
        _log_in(client, PasswordLogin("ines", NON_ASCII_PASSWORD), "x:143")
    assert server.commands == ["CAPABILITY"]


def test_capabilities_that_cant_be_read_are_a_connection_error(server: ScriptedServer) -> None:
    """After STARTTLS, IMAPClient asks for the capabilities again before any login, an ASCII one
    included. If the server answers with only the tagged OK, IMAPClient raises AttributeError.
    That is an ImapConnectionError instead, chaining nothing, before anything of the login is
    sent."""
    client = plain_client(login=False)
    client._starttls_done = True  # As after STARTTLS, so the capabilities are asked for again.
    server.replies["CAPABILITY"] = lambda tag, command: b"%s OK done\r\n" % tag.encode()
    with pytest.raises(ImapConnectionError, match="couldn't read the capabilities") as caught:
        _log_in(client, PasswordLogin("ines", PASSWORD), "x:143")
    assert server.commands == ["CAPABILITY"]
    assert caught.value.__context__ is None


def test_an_attribute_error_from_the_guard_at_login_stays_a_bug(
    server: ScriptedServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CAPABILITY that IMAPClient sends before login, after STARTTLS, goes through the
    guard. An AttributeError there is a bug in mail-archive, not capabilities that couldn't be
    read, so it isn't an ImapConnectionError, and nothing reaches the server."""
    client = plain_client(login=False)
    client._starttls_done = True  # As after STARTTLS, so the capabilities are asked for again.
    monkeypatch.setattr(client._imap, "wire_guard", None)  # A bug: the guard is gone.
    with pytest.raises(AttributeError, match="'outgoing'"):
        _log_in(client, PasswordLogin("ines", PASSWORD), "x:143")
    assert server.commands == []


@pytest.mark.parametrize(
    ("password", "command"),
    [(PASSWORD, "LOGIN"), (NON_ASCII_PASSWORD, "AUTHENTICATE")],
    ids=["LOGIN", "PLAIN"],
)
def test_a_connection_lost_during_the_login_is_a_connection_error(
    server: ScriptedServer, password: str, command: str
) -> None:
    """IMAPClient reports a dropped connection as a refused login, but it is an
    ImapConnectionError that gives imaplib's reason and chains nothing. With PLAIN, the server
    hangs up right after the response."""
    server.replies["LOGIN"] = lambda tag, sent: b""
    server.sasl_replies = [lambda tag, line: b""]
    with pytest.raises(ImapConnectionError, match="failed while logging in: .*EOF") as caught:
        _log_in(plain_client(login=False), PasswordLogin("ines", password), "x:143")
    assert server.commands == [command]
    assert len(server.sasl_responses) == (1 if command == "AUTHENTICATE" else 0)
    assert leaked(str(caught.value), "ines", password) == []
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    ("password", "command"),
    [(PASSWORD, "LOGIN"), (NON_ASCII_PASSWORD, "AUTHENTICATE")],
    ids=["LOGIN", "PLAIN"],
)
def test_a_reply_the_login_cant_read_is_a_connection_error(
    server: ScriptedServer, password: str, command: str
) -> None:
    """A literal whose size has more digits than Python reads makes imaplib raise ValueError.
    The credentials were checked before anything was sent, so the error blames the reply, not
    the password, and doesn't name LOGIN."""
    # One digit more than int() takes: 4,301 by default.
    too_long = b"9" * (sys.get_int_max_str_digits() + 1)
    server.replies[command] = lambda tag, sent: b"* OK {%s}\r\n" % too_long
    with pytest.raises(ImapConnectionError, match="couldn't read a reply from x:143") as caught:
        _log_in(plain_client(login=False), PasswordLogin("ines", password), "x:143")
    assert server.commands == [command]
    assert server.sasl_responses == []
    assert "LOGIN" not in str(caught.value)
    assert "password" not in str(caught.value)
    assert leaked(str(caught.value), "ines", password) == []
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (b"OK done", "couldn't read a reply from x:143 while logging in"),
        (b"BAD Not now", "couldn't read a reply from x:143 while logging in"),
        (b"", "the connection to x:143 failed while logging in: .*EOF"),
    ],
    ids=["only the tagged OK", "a tagged BAD", "the connection drops"],
)
@pytest.mark.parametrize(
    ("login", "command"),
    [
        (PasswordLogin("ines", PASSWORD), "LOGIN"),
        (PasswordLogin("ines", NON_ASCII_PASSWORD), "AUTHENTICATE"),
    ],
    ids=["LOGIN", "PLAIN"],
)
def test_capabilities_that_cant_be_read_as_the_login_completes_are_a_connection_error(
    server: ScriptedServer, login: PasswordLogin, command: str, answer: bytes, said: str
) -> None:
    """When the server accepts the login with a reply that carries no capabilities, imaplib asks
    for them before the login returns, and IMAPClient reports anything that goes wrong then as a
    refused login. The server accepted the password, though: an answer imaplib can't use, such
    as only the tagged OK, is a reply that couldn't be read, and a dropped connection a failed
    one, both ImapConnectionError. Neither chains anything, and Textual's crash screen, which
    shows every frame's locals, would show nothing of the login.

    The test's own locals hold the login only as a PasswordLogin, whose repr leaves the password
    out, so that whatever the check finds came from the login code.
    """
    server.replies["LOGIN"] = lambda tag, sent: b"%s OK Logged in\r\n" % tag.encode()
    server.sasl_replies = [server.replies["LOGIN"]]
    server.replies["CAPABILITY"] = lambda tag, sent: (
        b"%s %s\r\n" % (tag.encode(), answer) if answer else b""
    )
    with pytest.raises(ImapConnectionError, match=f"^{said}$") as caught:
        _log_in(plain_client(login=False), login, "x:143")
    assert server.commands == [command, "CAPABILITY"]
    text = shown(caught.value)
    assert "where = 'x:143'" in text  # The crash screen shows the frames' locals...
    assert leaked(text, login.username, login.password) == []  # ...and nothing of the login.
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    "login",
    [PasswordLogin("ines", PASSWORD), PasswordLogin("ines", NON_ASCII_PASSWORD)],
    ids=["LOGIN", "PLAIN"],
)
def test_a_login_after_a_preauth_greeting_isnt_taken_for_one_the_server_accepted(
    monkeypatch: pytest.MonkeyPatch, login: PasswordLogin
) -> None:
    """A PREAUTH greeting puts imaplib in AUTH before any login, and imaplib then won't send one,
    which IMAPClient reports as a refused login. Only a login that takes imaplib from NONAUTH to
    AUTH is one the server accepted, so this stays an ImapLoginError, and nothing of the login is
    sent."""
    greeting = b"* PREAUTH [CAPABILITY %s] Logged in already\r\n" % CAPABILITIES.encode()
    server = ScriptedServer(greeting=greeting)
    monkeypatch.setattr(socket, "create_connection", server.accept)
    with pytest.raises(ImapLoginError):
        _log_in(plain_client(login=False), login, "x:143")
    assert "LOGIN" not in server.commands
    assert "AUTHENTICATE" not in server.commands
    assert leaked(bytes(server.received).decode("latin-1"), login.username, login.password) == []


@pytest.mark.parametrize(
    "answer", [b"BAD AUTHENTICATE canceled", b"OK Logged in"], ids=["BAD", "OK"]
)
def test_a_second_plain_challenge_cancels_the_login(server: ScriptedServer, answer: bytes) -> None:
    """PLAIN has one message, so the client answers a second challenge with ``*``. Whatever the
    server answers to that, the login fails, and the error says the server asked for more: not
    that it refused, and not in a bytes repr."""
    server.sasl_replies = [
        lambda tag, line: b"+ \r\n",
        lambda tag, line: b"%s %s\r\n" % (tag.encode(), answer),
    ]
    with pytest.raises(
        ImapConnectionError, match="x:143 asked for more than PLAIN's one message"
    ) as caught:
        _log_in(plain_client(login=False), PasswordLogin("ines", NON_ASCII_PASSWORD), "x:143")
    message = b"\0ines\0" + NON_ASCII_PASSWORD.encode()
    assert server.sasl_responses == [base64.b64encode(message), b"*"]
    assert "refused" not in str(caught.value)
    assert "b'" not in str(caught.value)
    assert leaked(str(caught.value), "ines", NON_ASCII_PASSWORD) == []
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    ("password", "refused"),
    [(PASSWORD, False), ("wrong horse", True)],
    ids=["accepted", "refused"],
)
def test_the_connection_keeps_no_record_of_a_login(
    server: ScriptedServer, password: str, refused: bool
) -> None:
    """imaplib keeps the last lines a connection sent and read, for print_log(), and LOGIN's line
    holds the password in clear. It would stay there while the session lasts, and an exception
    whose frames hold the client would reach it. The adapter's connections keep no such record.
    """
    client = plain_client(login=False)
    with pytest.raises(ImapLoginError) if refused else contextlib.nullcontext():
        _log_in(client, PasswordLogin("ines", password), "x:143")
    assert server.commands == ["LOGIN"]
    kept = repr(vars(client)) + repr(vars(client._imap))
    assert leaked(kept, "ines", password) == []


def unwrapped_tls_client(*, writable: bool = False) -> GuardedIMAPClient:
    """Open a guarded client whose connection speaks TLS from the first byte, as only tests do.

    The scripted server speaks no TLS, so the client's context hands the socket back as it is.
    connect() would refuse to log in on such a connection; a test logs in with _log_in().

    Args:
        writable: Whether its connection is a writable one, as the TUI's writes have (#9).

    Returns:
        The client, not logged in.
    """
    context = verified_context()
    context.wrap_socket = lambda sock, **kwargs: sock  # type: ignore[method-assign]
    return GuardedIMAPClient(HOST, 993, ssl=True, ssl_context=context, writable=writable)


#: Each of the adapter's connection classes, all of which mix in _Unrecorded: the two that read,
#: and the two that write (#9), which subclass them (#238). With each, a function that opens a
#: client on the scripted server, not logged in, on a connection of that class.
CONNECTIONS = [
    (lambda: plain_client(login=False), imap_adapter._PlainConnection),
    (unwrapped_tls_client, imap_adapter._TLSConnection),
    (lambda: plain_client(login=False, writable=True), imap_adapter._WritablePlainConnection),
    (lambda: unwrapped_tls_client(writable=True), imap_adapter._WritableTLSConnection),
]

#: Runs a test on each of them. The test gets the function that opens the client, and the class.
each_connection = pytest.mark.parametrize(
    ("open_client", "connection"),
    CONNECTIONS,
    ids=["plain", "TLS", "writable plain", "writable TLS"],
)


def test_each_connection_class_is_one_the_record_tests_run_on() -> None:
    """Every connection class the adapter has is among those #167's tests below run on, the
    writable ones too, so that none can go unchecked, as those did until #238."""
    classes = {
        value
        for value in vars(imap_adapter).values()
        if isinstance(value, type)
        and issubclass(value, imaplib.IMAP4)
        and value.__module__ == imap_adapter.__name__
    }
    assert classes == {connection for _, connection in CONNECTIONS}


def log_in_by_plain(
    monkeypatch: pytest.MonkeyPatch,
    open_client: Callable[[], GuardedIMAPClient],
    password: str,
    *,
    refused: bool,
) -> GuardedIMAPClient:
    """Log in as ines with AUTHENTICATE PLAIN, on a scripted server whose answer names the user.

    A password in ASCII goes with AUTHENTICATE PLAIN only when the server disables LOGIN, so for
    one the server announces LOGINDISABLED. It answers PLAIN's message with an OK that names the
    user, as Gmail's answer to a login does, or with a NO.

    Args:
        monkeypatch: The test's monkeypatch, which points new connections at the server.
        open_client: Opens the client.
        password: The password.
        refused: Whether the server refuses the login.

    Returns:
        The client, once the server has answered.
    """
    server = ScriptedServer(
        capabilities=CAPABILITIES + (" LOGINDISABLED" if password.isascii() else "")
    )
    answer = (
        b"NO [AUTHENTICATIONFAILED] Invalid credentials (Failure)"
        if refused
        else b"OK [CAPABILITY %s] ines authenticated (Success)" % AFTER_LOGIN.encode()
    )
    server.sasl_replies = [lambda tag, line: b"%s %s\r\n" % (tag.encode(), answer)]
    monkeypatch.setattr(socket, "create_connection", server.accept)
    client = open_client()
    with pytest.raises(ImapLoginError) if refused else contextlib.nullcontext():
        _log_in(client, PasswordLogin("ines", password), HOST)
    assert server.commands == ["AUTHENTICATE"]
    assert server.sasl_responses == [base64.b64encode(b"\0ines\0" + password.encode())]
    return client


def recorded_login(client: GuardedIMAPClient, username: str, password: str) -> list[str]:
    """Find a login in imaplib's record of the lines a client's connection sent and read.

    imaplib keeps the last ten lines, each as the repr of its bytes, for print_log() to show. On
    Python 3.15 the record is the connection's ``_cmd_log``, which maps a position to a line and
    the time it was kept. The forms looked for are the username and the password, each as it
    is, as ``ascii()`` and the repr of its UTF-8 bytes escape it, and in base64, and the base64
    of the PLAIN message that holds them both.

    Args:
        client: The client.
        username: The login's username.
        password: Its password.

    Returns:
        The forms found in the record: none, if it kept nothing of the login.
    """
    lines = [line for line, _ in client._imap._cmd_log.values()]
    forms = [base64.b64encode(b"\0" + username.encode() + b"\0" + password.encode()).decode()]
    for text in (username, password):
        data = text.encode()
        forms += [text, ascii(text)[1:-1], repr(data)[2:-1], base64.b64encode(data).decode()]
    return [form for form in dict.fromkeys(forms) if any(form in line for line in lines)]


@each_connection
@pytest.mark.parametrize("refused", [False, True], ids=["accepted", "refused"])
@pytest.mark.parametrize("password", [PASSWORD, NON_ASCII_PASSWORD], ids=["ASCII", "outside ASCII"])
def test_the_connection_keeps_no_record_of_an_authenticate_plain_login(
    monkeypatch: pytest.MonkeyPatch,
    open_client: Callable[[], GuardedIMAPClient],
    connection: type[imaplib.IMAP4],
    password: str,
    refused: bool,
) -> None:
    """imaplib sends PLAIN's message as a literal, which it doesn't record, but it records the
    lines around it: AUTHENTICATE, the server's challenge, and its answer, which can name the
    user. None of the adapter's connections keeps a record at all, the writable ones' included
    (#238), so nothing of the username, the password or the base64 of either, whether the
    server takes the login or refuses it, and whether the password is in ASCII or not."""
    client = log_in_by_plain(monkeypatch, open_client, password, refused=refused)
    assert type(client._imap) is connection
    assert recorded_login(client, "ines", password) == []
    assert client._imap._cmd_log == {}


@each_connection
def test_imaplib_would_record_a_plain_login_but_for_unrecorded(
    monkeypatch: pytest.MonkeyPatch,
    open_client: Callable[[], GuardedIMAPClient],
    connection: type[imaplib.IMAP4],
) -> None:
    """A check on the test above, that it reads the record imaplib keeps: with imaplib's own _log
    back on the class, as if _Unrecorded were gone, the record holds the login's lines, the user
    the server's answer names among them."""
    monkeypatch.setattr(connection, "_log", imaplib.IMAP4._log)
    client = log_in_by_plain(monkeypatch, open_client, NON_ASCII_PASSWORD, refused=False)
    lines = [line for line, _ in client._imap._cmd_log.values()]
    assert any("AUTHENTICATE PLAIN" in line for line in lines)
    assert "ines" in recorded_login(client, "ines", NON_ASCII_PASSWORD)


def guard_refuses(
    monkeypatch: pytest.MonkeyPatch, server: ScriptedServer, login: PasswordLogin
) -> None:
    """Make the guard refuse the line that carries a login, as a bug in it would.

    That line is LOGIN, or the response to AUTHENTICATE PLAIN's challenge, which the guard then
    reads as a command. _log_in doesn't expect the guard's ReadOnlyViolation.

    Args:
        monkeypatch: For the guard.
        server: The scripted server, unused.
        login: The login, unused.
    """
    monkeypatch.setattr(imap_guard, "ALLOWED_COMMANDS", imap_guard.ALLOWED_COMMANDS - {"LOGIN"})
    monkeypatch.setattr(imap_guard, "_SASL_RESPONSE", re.compile(rb"(?!)"))


def socket_fails(
    monkeypatch: pytest.MonkeyPatch, server: ScriptedServer, login: PasswordLogin
) -> None:
    """Make the socket raise TypeError, as a bug would, when the line that carries a login comes.

    Args:
        monkeypatch: For the socket.
        server: The scripted server, which stands in for the socket.
        login: The login.
    """
    sendall = server.sendall

    def failing(data: bytes) -> None:
        if leaked(data.decode("latin-1"), login.username, login.password):
            raise TypeError("a bug")
        sendall(data)

    monkeypatch.setattr(server, "sendall", failing)


def raising_while_waiting(
    make: Callable[[], BaseException],
) -> Callable[[pytest.MonkeyPatch, ScriptedServer, PasswordLogin], None]:
    """Make an arrangement that raises while the client waits for the answer to a login it sent.

    Args:
        make: Makes what to raise, such as KeyboardInterrupt, as Ctrl-C would raise it.

    Returns:
        The arrangement, which takes a monkeypatch, the scripted server, which stands in for the
        socket, and the login.
    """

    def arrange(
        monkeypatch: pytest.MonkeyPatch, server: ScriptedServer, login: PasswordLogin
    ) -> None:
        recv = server.recv

        def waiting(size: int) -> bytes:
            received = bytes(server.received).decode("latin-1")
            if leaked(received, login.username, login.password):
                raise make()
            return recv(size)

        monkeypatch.setattr(server, "recv", waiting)

    return arrange


interrupted = raising_while_waiting(KeyboardInterrupt)  # Ctrl-C
exiting = raising_while_waiting(lambda: SystemExit(143))  # a SIGTERM handler calling sys.exit()


@pytest.mark.parametrize(
    ("arrange", "raised", "said", "sent"),
    [
        (guard_refuses, RuntimeError, "failed with ReadOnlyViolation, a bug in", False),
        (socket_fails, RuntimeError, "failed with TypeError, a bug in", False),
        (interrupted, KeyboardInterrupt, "interrupted while logging in to x:143", True),
        (exiting, SystemExit, "^143$", True),
    ],
    ids=["the guard refuses", "a bug", "Ctrl-C", "an exit"],
)
@pytest.mark.parametrize(
    "login",
    [PasswordLogin("ines", PASSWORD), PasswordLogin("ines", NON_ASCII_PASSWORD)],
    ids=["LOGIN", "PLAIN"],
)
def test_an_unexpected_error_during_the_login_leaves_it_behind(
    monkeypatch: pytest.MonkeyPatch,
    server: ScriptedServer,
    login: PasswordLogin,
    arrange: Callable[..., None],
    raised: type[BaseException],
    said: str,
    sent: bool,
) -> None:
    """Something the login doesn't expect, raised while it is sent, comes up through imaplib's
    frames, whose locals hold the password, or PLAIN's message. A fresh exception takes its
    place, from which none of those frames can be reached, so Textual's crash screen, which
    shows every frame's locals, shows nothing of the login. It says what happened, and Ctrl-C
    and an exit stay what they are.

    The test's own locals hold the login only as a PasswordLogin, whose repr leaves the password
    out, so that whatever the check finds came from the login code.
    """
    client = plain_client(login=False)
    arrange(monkeypatch, server, login)
    with pytest.raises(raised, match=said) as caught:
        _log_in(client, login, "x:143")
    text = shown(caught.value)
    assert "where = 'x:143'" in text  # The crash screen shows the frames' locals...
    assert leaked(text, login.username, login.password) == []  # ...and nothing of the login.
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    # The guard and the socket stopped the login on its way out; the others came after it went.
    received = bytes(server.received).decode("latin-1")
    assert bool(leaked(received, login.username, login.password)) is sent
    assert ("AUTHENTICATE" in server.commands) is (not login.password.isascii())


@pytest.mark.parametrize(
    ("code", "kept"),
    [(3, 3), (None, None), ("the user canceled", 1)],
    ids=["a status", "no status", "a message"],
)
def test_an_exit_during_the_login_stays_an_exit(
    server: ScriptedServer, code: object, kept: int | None
) -> None:
    """A SystemExit during the login, from a SASL callback or a signal handler, asks to exit. It
    isn't a bug, and code that handles Exception mustn't swallow it, so a fresh SystemExit takes
    its place. It keeps the status, but not a message, which could hold anything: a message
    exits with status 1, so that becomes the code."""

    def respond(challenge: bytes) -> bytes:
        raise SystemExit(code)

    with pytest.raises(SystemExit) as caught:
        _log_in(plain_client(login=False), SaslLogin("PLAIN", respond), "x:143")
    assert caught.value.code == kept
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def ctrl_c(*args: object) -> str:
    """Stand in for a call that Ctrl-C interrupts.

    Args:
        *args: Ignored.

    Raises:
        KeyboardInterrupt: Always.
    """
    raise KeyboardInterrupt


@pytest.mark.parametrize(
    ("login", "handled"),
    [
        (PasswordLogin("ines", "wrong horse"), "a refusal"),
        (PasswordLogin("ines", PASSWORD), "a dropped connection"),
    ],
    ids=["refused", "dropped"],
)
def test_ctrl_c_while_handling_an_error_from_the_login_leaves_it_behind(
    monkeypatch: pytest.MonkeyPatch, server: ScriptedServer, login: PasswordLogin, handled: str
) -> None:
    """Ctrl-C can come while _log_in handles an error from the login, as it reads the error's
    message or reason. Raised there, the KeyboardInterrupt would chain that error, whose
    traceback holds imaplib's frames, and with them the password. A fresh KeyboardInterrupt
    takes its place then too.
    """
    if handled == "a refusal":
        monkeypatch.setattr(LoginError, "__str__", ctrl_c)
    else:
        server.replies["LOGIN"] = lambda tag, sent: b""
        monkeypatch.setattr(imap_adapter, "_reason", ctrl_c)
    with pytest.raises(KeyboardInterrupt, match="interrupted while logging in to x:143") as caught:
        _log_in(plain_client(login=False), login, "x:143")
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert leaked(shown(caught.value), login.username, login.password) == []
    assert server.commands == ["LOGIN"]


class Halt(BaseException):
    """Control flow of the tests' own: a BaseException that isn't an Exception."""


def test_other_control_flow_during_the_login_stays_its_kind(server: ScriptedServer) -> None:
    """A BaseException that isn't an Exception, such as asyncio's CancelledError, is control
    flow, not a bug: a fresh one of the same kind takes its place, built with no arguments."""

    def respond(challenge: bytes) -> bytes:
        raise Halt("details that could hold the login")

    with pytest.raises(Halt) as caught:
        _log_in(plain_client(login=False), SaslLogin("PLAIN", respond), "x:143")
    assert caught.value.args == ()
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_logins_keep_secrets_out_of_their_repr() -> None:
    """Neither login's repr shows the password or the SASL callback."""
    assert PASSWORD not in repr(PasswordLogin("ines", PASSWORD))
    assert "lambda" not in repr(SaslLogin("XOAUTH2", lambda challenge: b"secret"))


def test_a_session_needs_a_guarded_client(server: ScriptedServer) -> None:
    """A session can't be built on a plain IMAPClient, which has no guard."""
    unguarded = imapclient.IMAPClient(HOST, 143, ssl=False)
    with pytest.raises(TypeError, match="GuardedIMAPClient"):
        ReadOnlyImapSession(unguarded)  # type: ignore[arg-type]


def test_the_session_reads_capabilities_and_enables_condstore(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """After login it reads the capabilities, and enables CONDSTORE; later it asks nothing."""
    assert isinstance(session, ImapSession)
    # The capabilities come from LOGIN's reply or from a CAPABILITY command, depending on
    # imaplib's version.
    assert server.commands in (["LOGIN", "ENABLE"], ["LOGIN", "CAPABILITY", "ENABLE"])
    assert b"ENABLE CONDSTORE" in server.received
    before = list(server.commands)
    assert {"CONDSTORE", "ESEARCH", "LITERAL+"} <= session.capabilities()
    assert server.commands == before


def test_capabilities_that_cant_be_read_after_login_end_the_session(
    server: ScriptedServer,
) -> None:
    """When the login's reply carries no capabilities, the session asks for them. If the server
    answers with only the tagged OK, IMAPClient raises AttributeError, which is an
    ImapConnectionError instead, raised from None as for any reply that can't be read, and the
    connection is closed.

    imaplib 3.15 asks for them itself as the login completes, so here only the session's own
    CAPABILITY gets the bare OK.
    """
    server.replies["LOGIN"] = lambda tag, command: b"%s OK Logged in\r\n" % tag.encode()
    client = plain_client()
    server.replies["CAPABILITY"] = lambda tag, command: b"%s OK done\r\n" % tag.encode()
    with pytest.raises(ImapConnectionError, match="couldn't be read") as caught:
        ReadOnlyImapSession(client)
    assert server.commands[0] == "LOGIN"
    assert server.commands[-1] == "CAPABILITY"
    assert caught.value.__suppress_context__
    assert server.closed


def a_bug_in_this_module(
    monkeypatch: pytest.MonkeyPatch, session: ReadOnlyImapSession
) -> Callable[[], object]:
    """Pass folder names on as text, unencoded, as a bug would, so _quoted() calls decode() on a
    str, inside the session's _call().

    Args:
        monkeypatch: For the session.
        session: The session.

    Returns:
        A call that reaches the bug.
    """
    monkeypatch.setattr(session, "_wire_name", lambda folder: folder)
    return lambda: session.status("INBOX")


def a_bug_in_the_guard(
    monkeypatch: pytest.MonkeyPatch, session: ReadOnlyImapSession
) -> Callable[[], object]:
    """Lose the connection's guard, as a bug would, so the guard's send(), which runs inside
    IMAPClient's command, reaches for an attribute of None.

    Args:
        monkeypatch: For the session's connection.
        session: The session.

    Returns:
        A call that reaches the bug.
    """
    monkeypatch.setattr(session._client._imap, "wire_guard", None)
    return session.list_folders


@pytest.mark.parametrize(
    ("bug", "message"),
    [
        (a_bug_in_this_module, "'str' object has no attribute 'decode'"),
        (a_bug_in_the_guard, "'NoneType' object has no attribute 'outgoing'"),
    ],
    ids=["this module", "the guard"],
)
def test_an_attribute_error_from_mail_archive_stays_a_bug(
    server: ScriptedServer,
    session: ReadOnlyImapSession,
    monkeypatch: pytest.MonkeyPatch,
    bug: Callable[[pytest.MonkeyPatch, ReadOnlyImapSession], Callable[[], object]],
    message: str,
) -> None:
    """Only an AttributeError from IMAPClient's own code reads as a reply that couldn't be read.

    One from mail-archive's code, in this module or in the guard, inside an IMAPClient command,
    is a bug, so it stays an AttributeError. The session is over all the same.
    """
    call = bug(monkeypatch, session)
    with pytest.raises(AttributeError, match=re.escape(message)):
        call()
    assert server.closed
    with pytest.raises(ImapConnectionError):
        session.list_folders()


def test_the_session_reads_folders_status_and_examine(session: ReadOnlyImapSession) -> None:
    """LIST, STATUS and EXAMINE replies become the models."""
    assert session.list_folders() == [
        FolderInfo("INBOX", "/", frozenset({"\\HasNoChildren"})),
        FolderInfo("Sent", "/", frozenset({"\\HasNoChildren", "\\Sent"})),
    ]
    assert session.status("INBOX") == FolderStatus(2, 9, 7, 40)
    assert session.examine("INBOX") == SelectInfo(2, 7, 9, 40, read_only=True)


def test_folder_names_are_decoded_and_sent_back_as_listed(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """Names come back decoded from modified UTF-7, and STATUS spells them as LIST did."""
    server.replies["LIST"] = reply(
        b'* LIST (\\HasChildren) "/" Inbox\r\n'
        b'* LIST () "/" "Projects/R&AOk-unions"\r\n'
        b'* LIST () "/" &AEEAQgBD-\r\n'  # "ABC", encoded where it needn't be
        b'* LIST () "/" "Mail &- More&-"\r\n'
        b"* LIST (\\Noselect) NIL 2024\r\n"
        b'* LIST () "/" "Odd &!!-"\r\n'  # not valid modified UTF-7
    )
    names = [folder.name for folder in session.list_folders()]
    assert names == ["INBOX", "Projects/Réunions", "ABC", "Mail & More&", "2024", "Odd &!!-"]
    assert session.list_folders()[4].delimiter is None
    session.status("ABC")
    assert b'STATUS "&AEEAQgBD-" (' in server.received
    session.status("Odd &!!-")
    assert b'STATUS "Odd &!!-" (' in server.received
    session.status("Fresh: Café")
    assert b'STATUS "Fresh: Caf&AOk-" (' in server.received
    session.status("inbox")
    assert b'STATUS "INBOX" (' in server.received


def test_two_folders_whose_names_decode_alike_are_never_guessed_between(
    server: ScriptedServer, session: ReadOnlyImapSession, caplog: pytest.LogCaptureFixture
) -> None:
    """``&2AA-`` isn't modified UTF-7, so it reads as written; ``&-2AA-`` decodes to the same.

    Both are listed, with a warning, and a command that names them raises instead of sending
    one, for either could be meant. A later LIST that no longer shows both clears that.
    """
    server.replies["LIST"] = reply(
        b'* LIST () "/" INBOX\r\n* LIST () "/" "&2AA-"\r\n* LIST () "/" "&-2AA-"\r\n'
    )
    with caplog.at_level(logging.WARNING, logger="mail_archive"):
        names = [folder.name for folder in session.list_folders()]

    assert names == ["INBOX", "&2AA-", "&2AA-"]
    assert "more than one folder" in caplog.text
    before = list(server.commands)
    for command in (session.status, session.examine):
        with pytest.raises(ImapCommandError, match="rename one of them in another mail client"):
            command("&2AA-")
    assert server.commands == before
    session.status("INBOX")

    server.replies["LIST"] = reply(b'* LIST () "/" INBOX\r\n* LIST () "/" "&-2AA-"\r\n')
    assert [folder.name for folder in session.list_folders()] == ["INBOX", "&2AA-"]
    session.status("&2AA-")
    assert b'STATUS "&-2AA-" (' in server.received


def test_a_folder_listed_twice_as_sent_is_one_folder(
    server: ScriptedServer, session: ReadOnlyImapSession, caplog: pytest.LogCaptureFixture
) -> None:
    """The same name, byte for byte, is the same folder: listed again, it is one entry."""
    server.replies["LIST"] = reply(
        b'* LIST () "/" INBOX\r\n* LIST () "/" Archive\r\n* LIST () "/" Archive\r\n'
    )
    with caplog.at_level(logging.WARNING, logger="mail_archive"):
        names = [folder.name for folder in session.list_folders()]

    assert names == ["INBOX", "Archive"]
    assert caplog.text == ""
    session.status("Archive")
    assert b'STATUS "Archive" (' in server.received


def test_inbox_in_another_spelling_is_listed_too(
    server: ScriptedServer, session: ReadOnlyImapSession, caplog: pytest.LogCaptureFixture
) -> None:
    """INBOX in any case opens as INBOX (RFC 3501, section 5.1), yet both spellings are listed.

    A server that breaks the rule can keep a folder "Inbox" apart from INBOX, which nothing
    here could open. Listed, it reaches sync, whose check for repeated names then completes no
    sweep. The warning says that INBOX opens, and to rename the other folder.
    """
    server.replies["LIST"] = reply(
        b'* LIST (\\HasNoChildren) "/" INBOX\r\n* LIST () "/" Inbox\r\n* LIST () "/" Sent\r\n'
    )
    with caplog.at_level(logging.WARNING, logger="mail_archive"):
        names = [folder.name for folder in session.list_folders()]

    assert names == ["INBOX", "INBOX", "Sent"]
    assert "Inbox" in caplog.text
    assert "INBOX opens" in caplog.text
    assert "rename the folder that isn't INBOX in another mail client" in caplog.text
    session.status("Inbox")
    assert b'STATUS "INBOX" (' in server.received


def test_a_warning_about_names_that_decode_alike_logs_on_one_line(
    server: ScriptedServer, session: ReadOnlyImapSession, caplog: pytest.LogCaptureFixture
) -> None:
    """The warning names the folders on one line, however their name breaks (D20).

    Both names decode to one with each line break: one is all modified UTF-7, and the other, in
    a literal, carries CR, LF and NEXT LINE raw, which decode as Latin-1, and LINE SEPARATOR and
    PARAGRAPH SEPARATOR in modified UTF-7, the only way they can come.
    """
    cr, lf, nel, ls, ps = map(chr, (0x0D, 0x0A, 0x85, 0x2028, 0x2029))
    name = f"one{cr}two{lf}three{cr}{lf}four{nel}five{ls}six{ps}seven"
    separators = (imap_utf7.encode(ls), imap_utf7.encode(ps))
    raw = b"one\rtwo\nthree\r\nfour\x85five%ssix%sseven" % separators
    listed = b"".join(
        b'* LIST () "/" %s\r\n' % literal(wire) for wire in (imap_utf7.encode(name), raw)
    )
    server.replies["LIST"] = reply(b'* LIST () "/" INBOX\r\n' + listed)
    with caplog.at_level(logging.WARNING, logger="mail_archive"):
        names = [folder.name for folder in session.list_folders()]

    assert names == ["INBOX", name, name]
    (warning,) = [record.getMessage() for record in caplog.records]
    assert warning.splitlines() == [warning]
    assert "more than one folder named one two three four five six seven;" in warning


def test_search_reads_esearch_ranges_and_plain_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """With ESEARCH the UIDs come as ranges; without it, as a list. Both come back sorted."""
    for after_login in (AFTER_LOGIN, AFTER_LOGIN.replace(" ESEARCH", "")):
        server = ScriptedServer(after_login=after_login)
        monkeypatch.setattr(socket, "create_connection", server.accept)
        with ReadOnlyImapSession(plain_client()) as session:
            session.examine("INBOX")
            assert session.search_all_uids() == [3, 5, 6]
        assert (b"RETURN (ALL)" in server.received) == ("ESEARCH" in after_login)


def test_search_uids_asks_about_just_those_uids(monkeypatch: pytest.MonkeyPatch) -> None:
    """UID SEARCH UID with the UIDs as a set of ranges, and RETURN (ALL) under ESEARCH; only
    UIDs that were asked about come back, and no UIDs sends nothing."""
    for after_login in (AFTER_LOGIN, AFTER_LOGIN.replace(" ESEARCH", "")):
        server = ScriptedServer(after_login=after_login)
        monkeypatch.setattr(socket, "create_connection", server.accept)
        with ReadOnlyImapSession(plain_client()) as session:
            session.examine("INBOX")
            assert session.search_uids([9, 3, 4, 3]) == [3]
            searches = server.commands.count("UID SEARCH")
            assert session.search_uids([]) == []
            assert server.commands.count("UID SEARCH") == searches
        if "ESEARCH" in after_login:
            assert b"UID SEARCH RETURN (ALL) UID 3:4,9\r\n" in server.received
        else:
            assert b"UID SEARCH UID 3:4,9\r\n" in server.received


def test_calls_that_need_a_folder_ask_nothing_without_one(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """With no folder open, searches and fetches raise without sending anything."""
    before = list(server.commands)
    calls: list[Callable[[], object]] = [
        session.search_all_uids,
        lambda: session.search_uids([3]),
        lambda: session.fetch_headers([3]),
        lambda: session.fetch_identities([3]),
        lambda: session.fetch_flags([3]),
        lambda: session.fetch_messages([3]),
        lambda: session.fetch_changed_since(0),
    ]
    for call in calls:
        with pytest.raises(ImapCommandError, match="no folder is open"):
            call()
    assert server.commands == before


def test_fetches_check_their_uids_before_sending(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """No UIDs means no command; a UID below 1, or not a number, raises without sending."""
    session.examine("INBOX")
    before = list(server.commands)
    assert session.fetch_headers([]) == []
    assert session.fetch_identities([]) == []
    assert session.fetch_flags([]) == []
    assert session.fetch_messages(iter([])) == []
    with pytest.raises(ValueError, match="start at 1"):
        session.fetch_flags([3, 0])
    with pytest.raises(TypeError):
        session.fetch_flags([1.5])  # type: ignore[list-item]
    with pytest.raises(ValueError, match="negative"):
        session.fetch_changed_since(-1)
    assert server.commands == before


def test_uids_are_sent_as_ranges_of_what_was_asked(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """Runs of UIDs become ranges, and no range covers a UID that wasn't asked for."""
    session.examine("INBOX")
    session.fetch_flags([7, 1, 2, 3, 3, 9, 10])
    assert b"UID FETCH 1:3,7,9:10 (FLAGS MODSEQ)" in server.received
    assert _uid_set([5]) == "5"
    assert _uid_set([1, 3, 5]) == "1,3,5"


def test_a_long_uid_set_goes_in_several_commands(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """RFC 7162, section 4, advises keeping a command line to about 8,192 octets.

    UIDs that aren't next to each other can't be joined into ranges, so a fetch of many of them
    goes in several commands, each within that, and their rows come back as one list.
    """
    uids = list(range(1_000_001, 1_020_001, 2))  # 10,000 UIDs, no two adjacent.

    def flags(tag: str, command: bytes) -> bytes:
        asked: list[int] = []
        for part in command.split(b" ")[3].split(b","):
            low, _, high = part.partition(b":")
            asked += range(int(low), int(high or low) + 1)
        found = b"".join(
            b"* %d FETCH (UID %d FLAGS () MODSEQ (1))\r\n" % (number, uid)
            for number, uid in enumerate(asked, start=1)
        )
        return found + b"%s OK done\r\n" % tag.encode()

    server.replies["UID FETCH"] = flags
    session.examine("INBOX")

    rows = session.fetch_flags(uids)

    sent = [line for line in bytes(server.received).split(b"\r\n") if b" UID FETCH " in line]
    assert len(sent) > 1
    assert all(len(line) + len(b"\r\n") <= 8_192 for line in sent)
    assert [row.uid for row in rows] == uids


def test_fetch_messages_returns_the_exact_bytes(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """BODY.PEEK[] comes back byte for byte; an unsolicited FETCH can't pose as one asked for."""
    message = b"Subject: Hi\r\n\r\nHello, (world) {5}\r\n* 9 FETCH (UID 3)\r\n"
    server.replies["UID FETCH"] = reply(
        b"* 1 FETCH (UID 3 FLAGS (\\Answered) RFC822.SIZE %d BODY[] %s)\r\n"
        % (len(message), literal(message))
        # Other clients' flag changes, without a UID, for messages 2 and 1: not asked for.
        + b"* 2 FETCH (FLAGS (\\Deleted))\r\n"
        + b"* 1 FETCH (FLAGS (\\Answered \\Seen))\r\n"
        # A message that wasn't asked for.
        + b"* 5 FETCH (UID 11 FLAGS () RFC822.SIZE 1 BODY[] {1}\r\nx)\r\n"
    )
    session.examine("INBOX")
    (fetched,) = session.fetch_messages([3])
    assert fetched.uid == 3
    assert fetched.data == message
    assert fetched.size == len(message)
    assert fetched.flags == {"\\Answered"}
    assert b"(FLAGS RFC822.SIZE BODY.PEEK[])" in server.received


def test_an_expunge_mid_reply_cant_move_flags_to_another_message(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """During a UID FETCH an EXPUNGE may renumber messages (RFC 3501, section 7.4.1).

    The reply for message 3 is UID 20; after ``2 EXPUNGE``, number 3 is the next message, whose
    flag change has no UID, so it can't become UID 20's.
    """
    server.replies["UID FETCH"] = reply(
        b"* 3 FETCH (UID 20 FLAGS () RFC822.SIZE 1 BODY[] {1}\r\nA)\r\n"
        b"* 2 EXPUNGE\r\n"
        b"* 3 FETCH (FLAGS (\\Deleted \\Seen) MODSEQ (99))\r\n"
    )
    session.examine("INBOX")
    (fetched,) = session.fetch_messages([20])
    assert (fetched.uid, fetched.flags, fetched.data) == (20, frozenset(), b"A")


def test_a_reply_split_around_an_expunge_is_joined_by_uid(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """One message's items, sent in two replies with an EXPUNGE between, come back together."""
    server.replies["UID FETCH"] = reply(
        b"* 3 FETCH (UID 20 FLAGS (\\Seen) RFC822.SIZE 1)\r\n"
        b"* 1 EXPUNGE\r\n"
        b"* 2 FETCH (UID 20 BODY[] {1}\r\nA)\r\n"
    )
    session.examine("INBOX")
    (fetched,) = session.fetch_messages([20])
    assert (fetched.uid, fetched.flags, fetched.data) == (20, {"\\Seen"}, b"A")


def test_fetch_flags_reads_flags_and_modseq(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """FLAGS drop \\Recent and keep keywords; MODSEQ comes as a one-item list."""
    server.replies["UID FETCH"] = reply(
        b"* 1 FETCH (UID 3 FLAGS (\\Seen $Forwarded \\Recent) MODSEQ (41))\r\n"
        b"* 2 FETCH (MODSEQ (44) UID 5 FLAGS ())\r\n"
    )
    session.examine("INBOX")
    assert session.fetch_changed_since(40) == [
        FlagRow(3, frozenset({"\\Seen", "$Forwarded"}), 41),
        FlagRow(5, frozenset(), 44),
    ]
    assert b"UID FETCH 1:* (FLAGS MODSEQ) (CHANGEDSINCE 40)" in server.received


def test_changed_since_needs_condstore(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without CONDSTORE, CHANGEDSINCE is refused without asking the server."""
    server = ScriptedServer(after_login=AFTER_LOGIN.replace(" CONDSTORE", ""))
    monkeypatch.setattr(socket, "create_connection", server.accept)
    with ReadOnlyImapSession(plain_client()) as session:
        session.examine("INBOX")
        before = list(server.commands)
        with pytest.raises(ImapCommandError, match="CONDSTORE"):
            session.fetch_changed_since(0)
        assert server.commands == before
        assert "ENABLE" not in server.commands
        assert b"MODSEQ" not in server.received


#: The header section's FETCH item, as a server names it in its reply.
SECTION = b"BODY[HEADER.FIELDS (REFERENCES LIST-UNSUBSCRIBE PRECEDENCE AUTO-SUBMITTED MESSAGE-ID)]"


def test_fetch_headers_builds_a_row(server: ScriptedServer, session: ReadOnlyImapSession) -> None:
    """A FETCH reply becomes a header row: envelope, MIME tree and extra fields decoded.

    The Message-ID that the row's identity uses comes from the header section, in the same
    command: the first Message-ID field, here not the one ENVELOPE reports, as Dovecot's does
    for a message with two.
    """
    fields = (
        b"References: <a@example.com>\r\n <b@example.com>\r\nPrecedence: bulk\r\n"
        b"Message-ID: <first@lea.example.net>\r\nMessage-ID: <m@lea.example.net>\r\n\r\n"
    )
    server.replies["UID FETCH"] = reply(
        b'* 1 FETCH (UID 3 FLAGS (\\Seen) INTERNALDATE " 4-Sep-2026 09:30:00 -0500" '
        b"RFC822.SIZE 1234 ENVELOPE "
        b'("Thu, 24 Sep 2026 11:12:00 +0200" "=?UTF-8?Q?Caf=C3=A9?= menu" '
        b'(("=?UTF-8?Q?Boulangerie_L=C3=A9a?=" NIL "news" "lea.example.net")) NIL NIL '
        b'(("Moreau, Ines" NIL "ines" "example.com")) NIL NIL NIL "<m@lea.example.net>") '
        b'BODYSTRUCTURE ("TEXT" "PLAIN" ("CHARSET" "utf-8") NIL NIL "7BIT" 25 1 NIL NIL NIL NIL) '
        b"%s %s)\r\n" % (SECTION, literal(fields))
    )
    session.examine("INBOX")
    (row,) = session.fetch_headers([3])
    assert row.uid == 3
    assert row.flags == {"\\Seen"}
    assert row.internal_date == datetime(2026, 9, 4, 9, 30, tzinfo=timezone(-timedelta(hours=5)))
    assert row.size == 1234
    assert row.envelope.subject == "Café menu"
    assert row.envelope.from_ == (Address("Boulangerie Léa", "news@lea.example.net"),)
    assert row.envelope.sender == ()
    assert row.envelope.to == (Address("Moreau, Ines", "ines@example.com"),)
    assert row.envelope.message_id == "<m@lea.example.net>"
    assert row.message_id == "<first@lea.example.net>"
    assert row.envelope.in_reply_to is None
    assert row.body.content_type == "text/plain"
    assert row.body.params == {"charset": "utf-8"}
    assert row.references == "<a@example.com> <b@example.com>"
    assert row.precedence == "bulk"
    assert row.list_unsubscribe is None
    assert (row.gm_msgid, row.gm_thrid, row.gm_labels) == (None, None, None)
    sent = bytes(server.received)
    assert server.commands.count("UID FETCH") == 1
    assert (
        b" UID FETCH 3 (FLAGS INTERNALDATE RFC822.SIZE ENVELOPE BODYSTRUCTURE BODY.PEEK"
        b"[HEADER.FIELDS (REFERENCES LIST-UNSUBSCRIBE PRECEDENCE AUTO-SUBMITTED MESSAGE-ID)])\r\n"
    ) in sent
    assert b"X-GM-MSGID" not in sent


def test_fetch_identities_asks_for_what_identifies_a_message(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """The minimal fetch asks for RFC822.SIZE and, with BODY.PEEK, the message's whole header.

    The row's Message-ID is the header's first Message-ID field, unfolded. A header without one
    means the message has none.
    """
    header = b"Subject: Hi\r\nMessage-ID:\r\n <m@lea.example.net>\r\nX-Other: 1\r\n\r\n"
    server.replies["UID FETCH"] = reply(
        b"* 1 FETCH (UID 3 RFC822.SIZE 1234 BODY[HEADER] %s)\r\n"
        b"* 2 FETCH (UID 4 RFC822.SIZE 99 BODY[HEADER] %s)\r\n"
        % (literal(header), literal(b"Subject: Hi\r\n\r\n"))
    )
    session.examine("INBOX")
    assert session.fetch_identities([4, 3]) == [
        IdentityRow(3, 1234, "<m@lea.example.net>"),
        IdentityRow(4, 99, None),
    ]
    sent = bytes(server.received)
    assert b" UID FETCH 3:4 (RFC822.SIZE BODY.PEEK[HEADER])\r\n" in sent


def test_fetch_identities_on_gmail_asks_for_the_gmail_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    """With X-GM-EXT-1 the minimal fetch asks for X-GM-MSGID, the identity there, which it
    needs, and for X-GM-THRID, the conversation there (#242), which it can do without: a reply
    that lacks it, or holds something other than a number for it, gives a row without it,
    rather than no row."""
    server = ScriptedServer(after_login=AFTER_LOGIN + " X-GM-EXT-1")
    monkeypatch.setattr(socket, "create_connection", server.accept)
    header = b"BODY[HEADER] {2}\r\n\r\n"
    server.replies["UID FETCH"] = reply(
        b"* 1 FETCH (UID 3 RFC822.SIZE 12 X-GM-MSGID 1800000000000000001 "
        b"X-GM-THRID 1800000000000000002 %s)\r\n"
        b"* 2 FETCH (UID 4 RFC822.SIZE 12 X-GM-THRID 1800000000000000002 %s)\r\n"
        b"* 3 FETCH (UID 5 RFC822.SIZE 12 X-GM-MSGID 1800000000000000003 %s)\r\n"
        b'* 4 FETCH (UID 6 RFC822.SIZE 12 X-GM-MSGID 1800000000000000004 X-GM-THRID "7" %s)\r\n'
        b"* 5 FETCH (UID 7 RFC822.SIZE 12 X-GM-MSGID 1800000000000000005 X-GM-THRID NIL %s)\r\n"
        % (header, header, header, header, header)
    )
    with ReadOnlyImapSession(plain_client()) as session:
        session.examine("INBOX")
        rows = session.fetch_identities([3, 4, 5, 6, 7])
    assert rows == [
        IdentityRow(3, 12, None, 1_800_000_000_000_000_001, 1_800_000_000_000_000_002),
        IdentityRow(5, 12, None, 1_800_000_000_000_000_003),
        IdentityRow(6, 12, None, 1_800_000_000_000_000_004),
        IdentityRow(7, 12, None, 1_800_000_000_000_000_005),
    ]
    assert b"(RFC822.SIZE BODY.PEEK[HEADER] X-GM-MSGID X-GM-THRID)" in server.received


def identity_reply(
    sequence: int, uid: int, *, size: int | None = 99, header: bytes | None = literal(b"\r\n")
) -> bytes:
    """Write one message's reply to fetch_identities.

    Args:
        sequence: Its sequence number.
        uid: Its UID.
        size: Its RFC822.SIZE; None leaves the item out.
        header: Its BODY[HEADER], as the reply writes it: a literal, a quoted string or NIL.
            None leaves the item out. The default is the blank line alone, a header with no
            fields.

    Returns:
        The untagged FETCH line.
    """
    items = [b"UID %d" % uid]
    if size is not None:
        items.append(b"RFC822.SIZE %d" % size)
    if header is not None:
        items.append(b"BODY[HEADER] %s" % header)
    return b"* %d FETCH (%s)\r\n" % (sequence, b" ".join(items))


def test_an_identity_reply_without_its_whole_header_is_left_out(
    server: ScriptedServer, session: ReadOnlyImapSession, caplog: pytest.LogCaptureFixture
) -> None:
    """Without the header, or with NIL for it, a reply can't say whether there is a Message-ID,
    so the message is left out, with a warning, rather than given an identity it may not have.
    So is one without its size.

    A header that doesn't end in the blank line that ends a header may have been cut short, and
    lost its Message-ID or the end of it: an empty one, as a quoted string or as a literal; one
    cut off mid-line, which would otherwise read as ``<ab>``; or one cut at the end of a line,
    after ``<ab``, after a folded Message-ID's first line, before the Message-ID, or after a
    line that looks whole, which the next line could still have continued. Those are left out
    too, unless the header is exactly as long as the message's RFC822.SIZE: then it is the
    whole message, one with no body and no blank line, which RFC 3501 returns without that
    line. One byte short of the size, it is left out, and so is an empty header with a size of
    0, which may be all a server sends for a message it can't read. A header that ends in the
    blank line is whole, with lines ending in CRLF or in LF alone, and the blank line alone
    means there is no Message-ID.
    """
    bodiless = b"Subject: No body\r\nMessage-ID: <no-body@example.com>"
    # Each reply's RFC822.SIZE and BODY[HEADER], as identity_reply() takes them.
    unreadable: list[tuple[int | None, bytes | None]] = [
        (99, None),
        (99, b"NIL"),
        (None, literal(b"\r\n")),
        (99, b'""'),
        (99, literal(b"")),
        (99, literal(b"Message-ID: <ab")),
        (99, literal(b"Message-ID: <ab\r\n")),
        (99, literal(b"Message-ID:\r\n")),  # A folded Message-ID, cut after its first line.
        (99, literal(b"Subject: Hi\r\n")),  # Cut before its Message-ID.
        (99, literal(b"Message-ID: <first@example.com>\r\n")),  # The next line could go on.
        (len(bodiless) + 1, literal(bodiless)),
        (0, literal(b"")),  # Sized 0: maybe a message the server can't read.
    ]
    whole: list[tuple[int, bytes, str | None]] = [
        (99, literal(b"\r\n"), None),
        (99, literal(b"\n"), None),
        (99, literal(b"Message-ID: <lf@example.com>\n\n"), "<lf@example.com>"),
        (len(bodiless), literal(bodiless), "<no-body@example.com>"),
    ]
    replies = [*unreadable, *((size, header) for size, header, _ in whole)]
    server.replies["UID FETCH"] = reply(
        b"".join(
            identity_reply(sequence, sequence + 2, size=size, header=header)
            for sequence, (size, header) in enumerate(replies, start=1)
        )
    )
    session.examine("INBOX")
    with caplog.at_level(logging.WARNING, logger="mail_archive"):
        rows = session.fetch_identities(range(3, 3 + len(replies)))
    first_whole = 3 + len(unreadable)
    assert rows == [
        IdentityRow(uid, size, message_id)
        for uid, (size, _, message_id) in enumerate(whole, start=first_whole)
    ]
    for uid in range(3, first_whole):
        assert f"left out UID {uid}" in caplog.text


def test_an_identity_reply_reads_the_header_as_the_vault_does(
    server: ScriptedServer, session: ReadOnlyImapSession, caplog: pytest.LogCaptureFixture
) -> None:
    """A header with two Message-ID fields gives the first, as a header row's section does.

    Whichever one the server's ENVELOPE reports, Dovecot's the last, the message's header rows,
    its identity rows and its vault copy all read the first, so they agree. A first field that
    is empty means no Message-ID, though another follows, and a field with a space before its
    colon is no Message-ID field, as the vault reads them from the message's bytes too.
    """
    headers = [
        b"Message-ID: <a@example.com>\r\nMessage-ID: <b@example.com>\r\n\r\n",
        b"Message-ID:\r\nMessage-ID: <b@example.com>\r\n\r\n",
        b"Message-ID : <spaced@example.com>\r\nMessage-ID: <plain@example.com>\r\n\r\n",
    ]
    server.replies["UID FETCH"] = reply(
        b"".join(
            identity_reply(sequence, sequence + 2, header=literal(header))
            for sequence, header in enumerate(headers, start=1)
        )
    )
    session.examine("INBOX")
    with caplog.at_level(logging.WARNING, logger="mail_archive"):
        rows = session.fetch_identities([3, 4, 5])
    assert rows == [
        IdentityRow(3, 99, "<a@example.com>"),
        IdentityRow(4, 99, None),
        IdentityRow(5, 99, "<plain@example.com>"),
    ]
    assert [normalize_message_id(row.message_id) for row in rows] == [
        message_id_of(header + b"Hello.\r\n") for header in headers
    ]
    assert "left out" not in caplog.text


def test_an_identity_reply_reads_what_threads_the_message_from_its_header(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """The whole header gives a minimal row what threads it (#136): the first In-Reply-To and
    References fields, unfolded, and the Date, as indexing reads a vault file's (#103). An
    empty field means none, and so does a Date that can't be read; nothing is asked of
    ENVELOPE, so a message whose envelope can't be read still threads."""
    threaded = (
        b"Date: Thu, 24 Sep 2026 11:12:00 +0200\r\n"
        b"In-Reply-To: <menu-september@lea.example.net>\r\n"
        b"In-Reply-To: <a-second@lea.example.net>\r\n"
        b"References: <menu-august@lea.example.net>\r\n <menu-september@lea.example.net>\r\n"
        b"Message-ID: <menu-october@lea.example.net>\r\n\r\n"
    )
    unread = b"Date: the day after tomorrow\r\nIn-Reply-To:\r\nReferences: \r\n\r\n"
    server.replies["UID FETCH"] = reply(
        identity_reply(1, 3, header=literal(threaded))
        + identity_reply(2, 4, header=literal(unread))
    )
    session.examine("INBOX")
    assert session.fetch_identities([3, 4]) == [
        IdentityRow(
            3,
            99,
            "<menu-october@lea.example.net>",
            in_reply_to="<menu-september@lea.example.net>",
            references="<menu-august@lea.example.net> <menu-september@lea.example.net>",
            date=datetime(2026, 9, 24, 9, 12, tzinfo=UTC),
        ),
        IdentityRow(4, 99, None),
    ]
    assert b"ENVELOPE" not in bytes(server.received)


def test_gmail_items_are_fetched_and_decoded(monkeypatch: pytest.MonkeyPatch) -> None:
    """With X-GM-EXT-1, the Gmail ids and labels come along, labels decoded."""
    server = ScriptedServer(after_login=AFTER_LOGIN + " X-GM-EXT-1")
    monkeypatch.setattr(socket, "create_connection", server.accept)
    server.replies["UID FETCH"] = reply(
        b"* 1 FETCH (UID 3 FLAGS () MODSEQ (5) "
        b'X-GM-LABELS (\\Inbox "Receipts" "&AMk-t&AOk-" 2024))\r\n'
    )
    with ReadOnlyImapSession(plain_client()) as session:
        session.examine("INBOX")
        (row,) = session.fetch_flags([3])
    assert row.gm_labels == {"\\Inbox", "Receipts", "Été", "2024"}
    assert b"(FLAGS MODSEQ X-GM-LABELS)" in server.received


def test_unreadable_replies_are_left_out_and_logged(
    server: ScriptedServer, session: ReadOnlyImapSession, caplog: pytest.LogCaptureFixture
) -> None:
    """A message whose reply lacks what was asked for is left out, with a warning."""
    server.replies["UID FETCH"] = reply(
        b"* 1 FETCH (UID 3 FLAGS () RFC822.SIZE 4 BODY[] NIL)\r\n"
        b"* 2 FETCH (UID 4 RFC822.SIZE 4 BODY[] {4}\r\nabcd)\r\n"
        b"* 3 FETCH (UID 5 FLAGS () RFC822.SIZE 4 BODY[] {4}\r\nabcd)\r\n"
    )
    session.examine("INBOX")
    with caplog.at_level(logging.WARNING, logger="mail_archive"):
        fetched = session.fetch_messages([3, 4, 5])
    assert [message.uid for message in fetched] == [5]
    assert "UID 3" in caplog.text
    assert "UID 4" in caplog.text


PLAIN_TEXT = b'("TEXT" "PLAIN" ("CHARSET" "utf-8") NIL NIL "7BIT" 1 1 NIL NIL NIL NIL)'


def header_reply(
    sequence: int,
    uid: int,
    *,
    subject: bytes = b"Hi",
    body: bytes = PLAIN_TEXT,
    section: bytes | None = literal(b"\r\n"),
    size: int = 1,
) -> bytes:
    """Write one message's reply to fetch_headers.

    Args:
        sequence: Its sequence number.
        uid: Its UID.
        subject: Its subject, sent as a literal.
        body: Its BODYSTRUCTURE.
        section: Its header section, as the reply writes it: a literal, a quoted string or
            NIL. None leaves the item out. The default is the blank line alone, a message with
            none of the fields asked for.
        size: Its RFC822.SIZE.

    Returns:
        The untagged FETCH line.
    """
    item = b"" if section is None else b" %s %s" % (SECTION, section)
    return (
        b'* %d FETCH (UID %d FLAGS () INTERNALDATE "24-Sep-2026 09:30:00 +0200" RFC822.SIZE %d '
        b"ENVELOPE (NIL %s NIL NIL NIL NIL NIL NIL NIL NIL) BODYSTRUCTURE %s%s)\r\n"
        % (sequence, uid, size, literal(subject), body, item)
    )


def test_a_header_reply_without_its_whole_header_section_is_left_out(
    server: ScriptedServer, session: ReadOnlyImapSession, caplog: pytest.LogCaptureFixture
) -> None:
    """A header row takes its Message-ID, and so its identity, from its header section, so the
    section must end in the blank line that ends a header, as an identity row's must.

    Without the section, or with NIL or nothing for it, the reply can't say what the
    Message-ID is. A section cut short, anywhere before that blank line, may have lost it, or
    the end of it, even cut at the end of a line: before the Message-ID, which would read as
    none; after a folded Message-ID's first line, also none; inside an ID, as ``<ab>``; or after
    a line that looks whole, which the next line could still have continued. Each such message
    is left out, with a warning, so it never gets an identity from what it holds, and sync takes
    the minimal path for it instead. A section that ends in the blank line is whole, with lines
    ending in CRLF or in LF alone, and its first Message-ID field is the row's: none for the
    blank line alone, the first of two.
    """
    unreadable = [
        None,
        b"NIL",
        b'""',
        literal(b""),
        literal(b"Message-ID: <ab"),
        literal(b"Message-ID: <ab\r\n"),
        literal(b"Message-ID:\r\n"),  # A folded Message-ID, cut after its first line.
        literal(b"References: <a@example.com>\r\n"),  # Cut before its Message-ID.
        literal(b"Message-ID: <first@example.com>\r\n"),  # The next line could continue it.
        literal(b"Message-ID: <first@example.com>\r\nMessage-ID: <second@example.com>\r\n"),
    ]
    whole = {
        literal(b"\r\n"): None,
        literal(b"\n"): None,
        literal(b"Message-ID: <lf@example.com>\n\n"): "<lf@example.com>",
        literal(
            b"References: <a@example.com>\r\nMessage-ID:\r\n <first@example.com>\r\n"
            b"Message-ID: <second@example.com>\r\n\r\n"
        ): "<first@example.com>",
    }
    sections = [*unreadable, *whole]
    server.replies["UID FETCH"] = reply(
        b"".join(
            header_reply(sequence, sequence + 2, section=section)
            for sequence, section in enumerate(sections, start=1)
        )
    )
    session.examine("INBOX")
    with caplog.at_level(logging.WARNING, logger="mail_archive"):
        rows = session.fetch_headers(range(3, 3 + len(sections)))
    first_whole = 3 + len(unreadable)
    assert [(row.uid, row.message_id) for row in rows] == [
        (uid, message_id) for uid, message_id in enumerate(whole.values(), start=first_whole)
    ]
    for uid in range(3, first_whole):
        assert (
            f"left out UID {uid}, whose reply couldn't be read: no readable header" in caplog.text
        )


def test_a_sync_never_takes_an_identity_from_a_header_section_cut_short(
    server: ScriptedServer, session: ReadOnlyImapSession, tmp_path: Path
) -> None:
    """Through the adapter, a message whose header section is cut short gets a minimal row.

    The scripted server cuts UID 5's section inside its Message-ID, which would read as
    ``<fi>``, and UID 6's before its Message-ID, which would read as none. Neither gets a header
    row, so neither gets an identity from what its section held: each gets a minimal row with
    the identity its whole header gives, and the account's sweep completes.
    """
    server.replies["LIST"] = reply(b'* LIST (\\HasNoChildren) "/" INBOX\r\n')
    server.replies["STATUS"] = reply(
        b"* STATUS INBOX (MESSAGES 3 UIDNEXT 9 UIDVALIDITY 7 HIGHESTMODSEQ 40)\r\n"
    )
    headers = {
        3: b"Message-ID: <three@example.com>\r\n\r\n",
        5: b"Message-ID: <fi",
        6: b"References: <a@example.com>\r\n",
    }
    identities = {
        5: b"Subject: Five\r\nMessage-ID: <five@example.com>\r\n\r\n",
        6: b"References: <a@example.com>\r\nMessage-ID: <six@example.com>\r\n\r\n",
    }

    def fetch(tag: str, command: bytes) -> bytes:
        if b"ENVELOPE" in command:
            lines = [
                header_reply(sequence, uid, section=literal(headers[uid]))
                for sequence, uid in enumerate(sorted(headers), start=1)
            ]
        else:
            lines = [
                b"* %d FETCH (UID %d RFC822.SIZE 1 BODY[HEADER] %s)\r\n"
                % (sequence, uid, literal(identities[uid]))
                for sequence, uid in enumerate(sorted(identities), start=1)
            ]
        return b"".join(lines) + b"%s OK done\r\n" % tag.encode()

    server.replies["UID FETCH"] = fetch
    with contextlib.closing(db.connect(tmp_path / "cache.db", db.CACHE)) as cache:
        result = sync_account(session, cache, "work")
        rows = cache.execute(
            "SELECT uid, unreadable_headers, message_id, identity FROM server_messages ORDER BY uid"
        ).fetchall()
    assert result.swept
    assert rows == [
        (3, 0, "<three@example.com>", "mid:1:<three@example.com>"),
        (5, 1, "<five@example.com>", "mid:1:<five@example.com>"),
        (6, 1, "<six@example.com>", "mid:1:<six@example.com>"),
    ]


def uids_asked(command: bytes) -> set[int]:
    """Read the UIDs a scripted ``UID FETCH`` asks for.

    Args:
        command: The whole command.

    Returns:
        The UIDs in its set, such as ``3,5:6``.
    """
    found = re.search(rb"UID FETCH ([0-9:,]+) ", command)
    assert found is not None, command
    uids: set[int] = set()
    for part in found.group(1).split(b","):
        low, _, high = part.partition(b":")
        uids.update(range(int(low), int(high or low) + 1))
    return uids


def test_a_sweep_completes_where_a_server_sends_nothing_for_no_matching_field(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A server that answers HEADER.FIELDS with an empty section, ``{0}``, for a message with
    none of the fields asked for, as go-imap's issue 774 reports Strato's does, still gets a
    complete sweep, and then a quiet sync.

    That section doesn't end in the blank line that ends a header, so UID 5, which has none of
    the five fields, gets no header row. The minimal fetch reads its whole header instead,
    which does, so UID 5 gets a minimal row, with no Message-ID, as the vault reads it, and the
    folder completes. A sync after that costs one STATUS, as a quiet one should (D15).

    The server picks HEADER.FIELDS as Dovecot does. UID 6's first Message-ID field has a form
    feed before its colon, which Dovecot doesn't return, so its header row takes the plain one
    after it, as the vault reads its bytes.
    """
    form_feed = bytes([0x0C])

    def message(*lines: bytes) -> bytes:
        head = (b"Date: Fri, 25 Sep 2026 08:00:00 +0000", b"From: Ines <ines@example.com>")
        return b"".join(line + b"\r\n" for line in (*head, b"Subject: Hi", *lines)) + (
            b"\r\nHello.\r\n"
        )

    mail = {
        3: message(b"Message-ID: <three@example.com>"),
        5: message(),
        6: message(
            b"Message-ID" + form_feed + b": <form-feed@example.com>",
            b"Message-ID: <plain@example.com>",
        ),
    }

    def fetch(tag: str, command: bytes) -> bytes:
        asked = re.search(rb"BODY\.PEEK\[HEADER\.FIELDS \(([^)]*)\)\]", command)
        lines = []
        for sequence, (uid, raw) in enumerate(sorted(mail.items()), start=1):
            if uid not in uids_asked(command):
                continue
            if asked is not None:
                section = dovecot_header_fields(raw, asked.group(1).decode().split())
                if section == b"\r\n":
                    section = b""  # Nothing matched: an empty section, without the blank line.
                lines.append(header_reply(sequence, uid, section=literal(section), size=len(raw)))
            else:
                assert b"BODY.PEEK[HEADER]" in command, command
                header = raw[: raw.index(b"\r\n\r\n") + 4]
                lines.append(
                    b"* %d FETCH (UID %d RFC822.SIZE %d BODY[HEADER] %s)\r\n"
                    % (sequence, uid, len(raw), literal(header))
                )
        return b"".join(lines) + b"%s OK done\r\n" % tag.encode()

    def sync_once(cache: sqlite3.Connection) -> tuple[bool, list[str]]:
        scripted = ScriptedServer()
        scripted.replies["LIST"] = reply(b'* LIST (\\HasNoChildren) "/" INBOX\r\n')
        scripted.replies["STATUS"] = reply(
            b"* STATUS INBOX (MESSAGES 3 UIDNEXT 9 UIDVALIDITY 7 HIGHESTMODSEQ 40)\r\n"
        )
        scripted.replies["UID FETCH"] = fetch
        monkeypatch.setattr(socket, "create_connection", scripted.accept)
        with ReadOnlyImapSession(plain_client()) as session:
            swept = sync_account(session, cache, "work").swept
        return swept, [name for name in scripted.commands if name not in ("CAPABILITY", "LOGIN")]

    with contextlib.closing(db.connect(tmp_path / "cache.db", db.CACHE)) as cache:
        swept, commands = sync_once(cache)
        assert swept
        assert commands.count("UID FETCH") == 2  # The header fetch, then UID 5's minimal fetch.
        swept, commands = sync_once(cache)
        assert swept
        assert commands == ["ENABLE", "LIST", "STATUS", "LOGOUT"]
        rows = cache.execute(
            "SELECT uid, unreadable_headers, message_id, identity FROM server_messages ORDER BY uid"
        ).fetchall()
    assert rows == [
        (3, 0, "<three@example.com>", f"mid:{len(mail[3])}:<three@example.com>"),
        (5, 1, None, None),
        (6, 0, "<plain@example.com>", f"mid:{len(mail[6])}:<plain@example.com>"),
    ]
    assert [message_id for _, _, message_id, _ in rows] == [
        message_id_of(mail[uid]) for uid in mail
    ]


def test_a_message_sized_0_with_an_empty_header_fails_its_folder(
    server: ScriptedServer,
    session: ReadOnlyImapSession,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A server that sizes a message 0 and sends nothing for its header fails its folder.

    ``RFC822.SIZE 0``, with ``{0}`` for the header fields and for the whole header alike, may be
    all a server sends for a message it can't read. Taken for a whole message of no octets, it
    would give UID 5 a minimal row with no Message-ID, so with no identity, and once #6 lands
    its vault copy could show "only copy" while the message is still on the server (D9). So
    UID 5 is unknown: its folder fails, the sweep isn't complete, and the rest of the folder is
    cached. A real message of no octets fails its folder too.
    """
    server.replies["LIST"] = reply(b'* LIST (\\HasNoChildren) "/" INBOX\r\n')
    server.replies["STATUS"] = reply(
        b"* STATUS INBOX (MESSAGES 3 UIDNEXT 9 UIDVALIDITY 7 HIGHESTMODSEQ 40)\r\n"
    )
    headers = {
        3: b"Message-ID: <three@example.com>\r\n\r\n",
        5: b"",
        6: b"Message-ID: <six@example.com>\r\n\r\n",
    }

    def fetch(tag: str, command: bytes) -> bytes:
        lines = []
        for sequence, (uid, header) in enumerate(sorted(headers.items()), start=1):
            if uid not in uids_asked(command):
                continue
            size = 0 if uid == 5 else 99
            if b"ENVELOPE" in command:
                lines.append(header_reply(sequence, uid, section=literal(header), size=size))
            else:
                lines.append(
                    b"* %d FETCH (UID %d RFC822.SIZE %d BODY[HEADER] %s)\r\n"
                    % (sequence, uid, size, literal(header))
                )
        return b"".join(lines) + b"%s OK done\r\n" % tag.encode()

    server.replies["UID FETCH"] = fetch
    with contextlib.closing(db.connect(tmp_path / "cache.db", db.CACHE)) as cache:
        with caplog.at_level(logging.WARNING, logger="mail_archive"):
            result = sync_account(session, cache, "work")
        rows = cache.execute("SELECT uid, message_id FROM server_messages ORDER BY uid").fetchall()
    (inbox,) = [folder for folder in result.folders if folder.folder == "INBOX"]
    assert inbox.error == (
        "1 message couldn't be read, not even enough to identify it; the log says which"
    )
    assert "couldn't read UID 5 of INBOX, not even enough to identify it" in caplog.text
    assert not result.swept
    assert rows == [(3, "<three@example.com>"), (6, "<six@example.com>")]


def nested(depth: int) -> bytes:
    """Write a BODYSTRUCTURE of multiparts nested to some depth around one text part.

    Args:
        depth: How many multiparts.

    Returns:
        The BODYSTRUCTURE.
    """
    body = PLAIN_TEXT
    for _ in range(depth):
        body = b"(" + body + b' "MIXED" NIL NIL NIL NIL)'
    return body


def test_a_hostile_subject_spoils_nothing(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """A subject that once broke decoding comes back as written, and its batch is whole."""
    server.replies["UID FETCH"] = reply(
        header_reply(1, 3)
        + header_reply(2, 4, subject=b"=?utf-8?q?hi?= \\uZZ")
        + header_reply(3, 5)
    )
    session.examine("INBOX")
    rows = session.fetch_headers([3, 4, 5])
    assert [row.uid for row in rows] == [3, 4, 5]
    assert rows[1].envelope.subject == "hi \\uZZ"


@pytest.mark.parametrize("depth", [MAX_MIME_DEPTH + 1, 2_000], ids=["over the limit", "2,000"])
def test_a_deeply_nested_body_costs_only_its_own_row(
    server: ScriptedServer,
    session: ReadOnlyImapSession,
    caplog: pytest.LogCaptureFixture,
    depth: int,
) -> None:
    """A MIME tree nested past the limit, or deep enough to exhaust the parser's stack, is
    left out with a warning, and the rest of the batch comes back."""
    server.replies["UID FETCH"] = reply(
        header_reply(1, 3) + header_reply(2, 4, body=nested(depth)) + header_reply(3, 5)
    )
    session.examine("INBOX")
    with caplog.at_level(logging.WARNING, logger="mail_archive"):
        rows = session.fetch_headers([3, 4, 5])
    assert [row.uid for row in rows] == [3, 5]
    assert "left out" in caplog.text


def test_a_body_at_the_depth_limit_is_read(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """A tree exactly as deep as the limit allows still makes a row."""
    server.replies["UID FETCH"] = reply(header_reply(1, 3, body=nested(MAX_MIME_DEPTH)))
    session.examine("INBOX")
    (row,) = session.fetch_headers([3])
    assert row.body.content_type == "multipart/mixed"


def test_any_failure_to_read_a_reply_costs_only_its_own_row(
    server: ScriptedServer,
    session: ReadOnlyImapSession,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whatever goes wrong while reading one message's reply, the other rows come back."""
    real = imap_adapter._envelope

    def envelope(value: object) -> object:
        if value[1] == b"Odd":  # type: ignore[index]
            raise TypeError("an unexpected shape")
        return real(value)

    monkeypatch.setattr(imap_adapter, "_envelope", envelope)
    server.replies["UID FETCH"] = reply(
        header_reply(1, 3) + header_reply(2, 4, subject=b"Odd") + header_reply(3, 5)
    )
    session.examine("INBOX")
    with caplog.at_level(logging.WARNING, logger="mail_archive"):
        rows = session.fetch_headers([3, 4, 5])
    assert [row.uid for row in rows] == [3, 5]
    assert "UID 4" in caplog.text


def test_a_refusal_ends_the_session(server: ScriptedServer, session: ReadOnlyImapSession) -> None:
    """When the guard refuses something on the session's connection, the session is over."""
    session.examine("INBOX")
    with pytest.raises(ReadOnlyViolation):
        session._call(lambda: session._client.add_flags([3], [b"\\Seen"]))
    assert server.closed
    with pytest.raises(ImapConnectionError):
        session.list_folders()


def test_a_dropped_connection_ends_the_session(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """If the server stops answering, the call raises ImapConnectionError, and so does the next."""
    server.replies["LIST"] = lambda tag, command: b""
    with pytest.raises(ImapConnectionError):
        session.list_folders()
    with pytest.raises(ImapConnectionError):
        session.status("INBOX")


def test_a_refused_command_leaves_the_session_usable(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """A NO reply raises ImapCommandError, and the session goes on."""
    server.replies["STATUS"] = lambda tag, command: (
        b"%s NO Mailbox doesn't exist\r\n" % (tag.encode())
    )
    with pytest.raises(ImapCommandError, match="doesn't exist"):
        session.status("Nowhere")
    assert session.list_folders()


def examined(modseq: bytes) -> Callable[[str, bytes], bytes]:
    """Make a scripted EXAMINE reply.

    Args:
        modseq: The line about mod-sequences, or nothing.

    Returns:
        The reply.
    """
    return lambda tag, command: (
        b"* 1 EXISTS\r\n* OK [UIDVALIDITY 7] UIDs valid\r\n* OK [UIDNEXT 2] Next\r\n"
        + modseq
        + b"%s OK [READ-ONLY] Examine completed\r\n" % tag.encode()
    )


def test_examine_asks_again_when_condstore_reports_nothing(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """A first reply without HIGHESTMODSEQ or NOMODSEQ, as Dovecot sends, opens it again."""
    replies = iter([examined(b""), examined(b"* OK [HIGHESTMODSEQ 3] Highest\r\n")])
    server.replies["EXAMINE"] = lambda tag, command: next(replies)(tag, command)
    assert session.examine("INBOX").highest_modseq == 3
    assert server.commands.count("EXAMINE") == 2


def test_examine_takes_nomodseq_at_its_word(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """NOMODSEQ means the folder keeps no mod-sequences: one EXAMINE, and None."""
    server.replies["EXAMINE"] = examined(b"* OK [NOMODSEQ] No permanent modsequences\r\n")
    assert session.examine("INBOX").highest_modseq is None
    assert server.commands.count("EXAMINE") == 1


def test_examine_asks_once_without_condstore(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without CONDSTORE no mod-sequence is expected, so EXAMINE goes once."""
    server = ScriptedServer(after_login=AFTER_LOGIN.replace(" CONDSTORE", ""))
    monkeypatch.setattr(socket, "create_connection", server.accept)
    server.replies["EXAMINE"] = examined(b"")
    with ReadOnlyImapSession(plain_client()) as session:
        assert session.examine("INBOX").highest_modseq is None
    assert server.commands.count("EXAMINE") == 1


def test_a_failed_examine_leaves_no_folder_open(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """After a refused EXAMINE, nothing is open, as in IMAP."""
    session.examine("INBOX")
    server.replies["EXAMINE"] = lambda tag, command: b"%s NO No such folder\r\n" % tag.encode()
    with pytest.raises(ImapCommandError):
        session.examine("Nowhere")
    with pytest.raises(ImapCommandError, match="no folder is open"):
        session.search_all_uids()


@pytest.mark.parametrize("name", [b"ab\r\ncd", b"ab\x00cd", b"ab\x1bcd", b"ab\x7fcd"])
def test_a_folder_name_with_control_characters_isnt_sent_back(
    server: ScriptedServer, session: ReadOnlyImapSession, name: bytes
) -> None:
    """A name LIST gave with control characters can't be sent: ImapCommandError, and the
    session goes on."""
    server.replies["LIST"] = reply(b'* LIST () "/" %s\r\n' % literal(name))
    (folder,) = session.list_folders()
    sent = bytes(server.received)
    with pytest.raises(ImapCommandError, match="control"):
        session.status(folder.name)
    with pytest.raises(ImapCommandError, match="control"):
        session.examine(folder.name)
    assert bytes(server.received) == sent
    assert session.status("INBOX").messages == 2


def test_a_tab_in_a_listed_name_is_sent_back(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """A tab can go in a quoted string, so a name holding one still works."""
    server.replies["LIST"] = reply(b'* LIST () "/" "Tab\tbed"\r\n')
    (folder,) = session.list_folders()
    server.replies["STATUS"] = reply(
        b'* STATUS "Tab\tbed" (MESSAGES 1 UIDNEXT 2 UIDVALIDITY 3 HIGHESTMODSEQ 4)\r\n'
    )
    assert session.status(folder.name) == FolderStatus(1, 2, 3, 4)


def test_a_malformed_reply_ends_the_session(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """A reply IMAPClient can't read, such as a UIDVALIDITY that isn't a number, raises
    ImapConnectionError, not a bare ValueError."""
    server.replies["EXAMINE"] = lambda tag, command: (
        b"* 1 EXISTS\r\n* OK [UIDVALIDITY abc] UIDs valid\r\n"
        b"%s OK [READ-ONLY] Examine completed\r\n" % tag.encode()
    )
    with pytest.raises(ImapConnectionError):
        session.examine("INBOX")
    with pytest.raises(ImapConnectionError):
        session.list_folders()


def test_a_line_too_long_to_read_ends_the_session(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """imaplib stops reading a line over its limit, so the rest is left unread and the
    connection is out of step: ImapConnectionError, and the session is over."""
    server.replies["LIST"] = reply(b'* LIST () "/" "%s"\r\n' % (b"x" * 1_100_000))
    with pytest.raises(ImapConnectionError):
        session.list_folders()
    assert server.closed
    with pytest.raises(ImapConnectionError):
        session.status("INBOX")


def test_status_reads_the_reply_for_the_folder_asked_about(
    server: ScriptedServer, session: ReadOnlyImapSession
) -> None:
    """Another folder's STATUS reply, before or after, isn't taken for the one asked about."""
    other = b"* STATUS Other (MESSAGES 99 UIDNEXT 99 UIDVALIDITY 99 HIGHESTMODSEQ 99)\r\n"
    inbox = b"* STATUS INBOX (MESSAGES 2 UIDNEXT 9 UIDVALIDITY 7 HIGHESTMODSEQ 40)\r\n"
    for data in (inbox + other, other + inbox):
        server.replies["STATUS"] = reply(data)
        assert session.status("INBOX") == FolderStatus(2, 9, 7, 40)
    server.replies["STATUS"] = reply(other)
    with pytest.raises(ImapCommandError, match="another folder"):
        session.status("INBOX")
    assert session.list_folders()


def test_logout_ends_the_session(server: ScriptedServer) -> None:
    """LOGOUT is sent once; afterwards every call raises ImapConnectionError."""
    session = ReadOnlyImapSession(plain_client())
    session.logout()
    session.logout()
    assert server.commands.count("LOGOUT") == 1
    assert server.closed
    for call in (session.capabilities, session.list_folders, lambda: session.status("INBOX")):
        with pytest.raises(ImapConnectionError):
            call()


def test_envelope_groups_and_missing_domains() -> None:
    """Group markers are dropped, Dovecot's MISSING_DOMAIN means no domain, NIL means none."""
    envelope = _envelope(
        (
            None,
            None,
            ((b"Ines", None, b"ines", b"example.com"),),
            None,
            None,
            (
                (None, None, b"friends", None),
                (None, None, b"tobias", b"example.org"),
                (None, None, None, None),
                (None, None, b"local", b"MISSING_DOMAIN"),
            ),
            None,
            None,
            None,
            None,
        )
    )
    assert envelope.date is None
    assert envelope.subject is None
    assert envelope.from_ == (Address("Ines", "ines@example.com"),)
    assert envelope.to == (Address(None, "tobias@example.org"), Address(None, "local"))
    assert envelope.message_id is None
    with pytest.raises(_Unreadable):
        _envelope((None,) * 9)
    with pytest.raises(_Unreadable):
        _envelope((None, None, ((b"too", b"short"),), None, None, None, None, None, None, None))


def test_body_structure_of_attachments_and_attached_messages() -> None:
    """Dispositions are read for each part type; an attached message counts as one part."""
    envelope = (None,) * 10
    inner = (b"TEXT", b"PLAIN", None, None, None, b"7BIT", 5, 1, None, None, None, None)
    tree = _body_part(
        (
            (b"TEXT", b"PLAIN", (b"CHARSET", b"utf-8"), None, None, b"7BIT", 25, 1, None, None),
            (
                b"APPLICATION",
                b"PDF",
                (b"NAME", b"a.pdf"),
                None,
                None,
                b"BASE64",
                80,
                None,
                (b"ATTACHMENT", (b"FILENAME", b"a.pdf")),
                None,
            ),
            (
                b"MESSAGE",
                b"RFC822",
                None,
                None,
                None,
                b"7BIT",
                300,
                envelope,
                inner,
                12,
                None,
                (b"inline", None),
            ),
            b"MIXED",
            (b"BOUNDARY", b"mixed"),
            None,
        )
    )
    assert tree.content_type == "multipart/mixed"
    assert tree.params == {"boundary": "mixed"}
    text, pdf, attached = tree.parts
    assert (text.content_type, text.disposition) == ("text/plain", None)
    assert pdf.disposition == "attachment"
    assert pdf.disposition_params == {"filename": "a.pdf"}
    assert pdf.is_attachment
    assert attached.content_type == "message/rfc822"
    assert attached.disposition == "inline"
    assert attached.parts == ()
    for broken in (None, (), (b"TEXT", b"PLAIN"), ((b"TEXT",),), ((inner,),)):
        with pytest.raises(_Unreadable):
            _body_part(broken)


def test_internal_dates_keep_their_zone() -> None:
    """INTERNALDATE keeps its offset; a malformed one is unreadable."""
    assert _internal_date(b"24-Sep-2026 09:30:00 +0200") == datetime(
        2026, 9, 24, 9, 30, tzinfo=timezone(timedelta(hours=2))
    )
    assert _internal_date(b" 4-sep-2026 23:59:59 -0930").utcoffset() == -timedelta(
        hours=9, minutes=30
    )
    for broken in (None, b"", b"24-Foo-2026 09:30:00 +0200", b"31-Feb-2026 09:30:00 +0000", 7):
        with pytest.raises(_Unreadable):
            _internal_date(broken)


def test_labels_are_decoded() -> None:
    """System labels stay as sent; others are decoded from modified UTF-7."""
    assert _labels((b"\\Important", b"&AMk-t&AOk-", 7)) == {"\\Important", "Été", "7"}
    for broken in (None, ((b"nested",),)):
        with pytest.raises(_Unreadable):
            _labels(broken)


def test_a_name_that_decodes_to_an_unpaired_surrogate_is_read_as_written() -> None:
    """IMAPClient decodes "&2AA-" to a lone surrogate, which isn't text; the name stays as sent.

    Such a string can't go into SQLite or out to a terminal, so sync would trip over it.
    """
    assert _folder_name(b"Odd &2AA-") == "Odd &2AA-"
    assert _folder_name(b"&2DzcAA-") == chr(0x1F000)  # A valid surrogate pair still decodes.
    assert _labels((b"&2AA-",)) == {"&2AA-"}
    for name in (_folder_name(b"&2AA-x"), *_labels((b"x&3AA-",))):
        name.encode("utf-8")


def test_esearch_ranges_are_expanded_within_a_limit() -> None:
    """Ranges expand to UIDs, either way round, and a reply claiming too many is refused."""
    assert _esearch_uids([b'(TAG "A1") UID ALL 7:5,2,9']) == [2, 5, 6, 7, 9]
    assert _esearch_uids([b'(TAG "A1") UID ALL 4']) == [4]
    assert _esearch_uids([b'(TAG "A1") UID', None]) == []
    with pytest.raises(ImapCommandError, match="lists over"):
        _esearch_uids([b'(TAG "A1") UID ALL 1:%d' % (MAX_SEARCH_UIDS + 1)])
    for broken in ([b'(TAG "A1") UID ALL 0:3'], [b'(TAG "A1") UID ALL x']):
        with pytest.raises(ImapCommandError, match="couldn't be read"):
            _esearch_uids(broken)
