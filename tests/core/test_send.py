"""Sending over SMTP (#18): implicit TLS and STARTTLS against aiosmtpd, the login, and what each
failure means for the message: whether it can be sent again, or may have gone already."""

import socket
import ssl
import time

import pytest

from mail_archive.config import make_smtp_server
from mail_archive.core import send
from mail_archive.core.send import (
    EHLO_NAME,
    Envelope,
    Failure,
    SendError,
    connect_smtp,
)
from tests.smtp_server import PASSWORD, USERNAME, Handler, SmtpTestServer
from tests.tls_imap import Certificates

MESSAGE = (
    b"From: Sender <sender@example.com>\r\n"
    b"To: you@example.com\r\n"
    b"Subject: Lunch\r\n"
    b"Message-ID: <lunch@example.com>\r\n"
    b"\r\n"
    b"Friday?\r\n"
    b".A line that starts with a dot\r\n"
)
ENVELOPE = Envelope("sender@example.com", ("you@example.com", "them@example.com"))


@pytest.mark.parametrize("starttls", [False, True], ids=["implicit TLS", "STARTTLS"])
def test_a_message_goes_over_tls_byte_for_byte(
    smtp_certificates: Certificates, starttls: bool
) -> None:
    """Over either kind of TLS, the login and the message go encrypted, the server gets every
    byte as it was handed over, and the reply comes back for the record."""
    with SmtpTestServer(smtp_certificates, starttls=starttls) as server:
        with connect_smtp(server.config, password=PASSWORD, ssl_context=server.client) as smtp:
            reply = smtp.submit(ENVELOPE, MESSAGE)
    assert reply == "2.0.0 Ok: queued as TEST1"
    assert server.handler.logins == [(USERNAME, PASSWORD, True)]
    [received] = server.handler.received
    assert (received.sender, received.recipients) == (ENVELOPE.sender, list(ENVELOPE.recipients))
    assert received.data == MESSAGE
    assert received.tls


def test_8bit_mail_says_so_and_utf8_addresses_ask_for_smtputf8(
    smtp_certificates: Certificates,
) -> None:
    """Bytes outside ASCII go as they are, announced with BODY=8BITMIME; an address or header
    outside ASCII adds SMTPUTF8."""
    body = "Grüße\r\n".encode()
    utf8 = MESSAGE.replace(b"Subject: Lunch", "Subject: Café".encode()) + body
    with SmtpTestServer(smtp_certificates) as server:
        with connect_smtp(server.config, password=PASSWORD, ssl_context=server.client) as smtp:
            smtp.submit(ENVELOPE, MESSAGE + body)
            smtp.submit(Envelope("sender@example.com", ("josé@example.com",)), utf8)
    first, second = server.handler.received
    assert first.options == ["BODY=8BITMIME"]
    assert first.data == MESSAGE + body
    assert sorted(second.options) == ["BODY=8BITMIME", "SMTPUTF8"]
    assert second.recipients == ["josé@example.com"]


def test_utf8_without_smtputf8_is_refused_before_anything_is_sent(
    smtp_certificates: Certificates,
) -> None:
    """The bytes are never rewritten to fit a server, so one without SMTPUTF8 gets nothing."""
    utf8 = MESSAGE.replace(b"Subject: Lunch", "Subject: Café".encode())
    with SmtpTestServer(smtp_certificates, smtputf8=False) as server:
        with connect_smtp(server.config, password=PASSWORD, ssl_context=server.client) as smtp:
            with pytest.raises(SendError, match="doesn't offer SMTPUTF8") as caught:
                smtp.submit(ENVELOPE, utf8)
    assert caught.value.failure is Failure.PERMANENT
    assert server.handler.received == []


def test_a_wrong_password_is_refused_for_good(smtp_certificates: Certificates) -> None:
    """A refused login is permanent: trying again with the same password won't help."""
    wrong = PASSWORD.upper()
    with SmtpTestServer(smtp_certificates) as server:
        with pytest.raises(SendError, match="refused the login: 535") as caught:
            connect_smtp(server.config, password=wrong, ssl_context=server.client)
    assert caught.value.failure is Failure.PERMANENT
    assert caught.value.code == 535
    assert wrong not in str(caught.value)


def test_a_server_without_starttls_never_sees_the_login(smtp_certificates: Certificates) -> None:
    """STARTTLS is required: without it, nothing more is said, the login least of all."""
    with SmtpTestServer(smtp_certificates, starttls=True, offer_starttls=False) as server:
        with pytest.raises(SendError, match="doesn't offer STARTTLS") as caught:
            connect_smtp(server.config, password=PASSWORD, ssl_context=server.client)
    assert caught.value.failure is Failure.PERMANENT
    assert server.handler.logins == []


@pytest.mark.parametrize("starttls", [False, True], ids=["implicit TLS", "STARTTLS"])
def test_a_certificate_for_another_host_is_refused(
    smtp_certificates: Certificates, starttls: bool
) -> None:
    """A man in the middle's certificate fails the connection before the login is sent."""
    with SmtpTestServer(
        smtp_certificates, starttls=starttls, certificate=smtp_certificates.wrong_host
    ) as server:
        with pytest.raises(SendError, match="certificate doesn't verify") as caught:
            connect_smtp(server.config, password=PASSWORD, ssl_context=server.client)
    assert caught.value.failure is Failure.PERMANENT
    assert server.handler.logins == []


def test_a_context_that_doesnt_verify_is_refused(smtp_certificates: Certificates) -> None:
    """Only a context that checks the certificate and the host name is used."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with SmtpTestServer(smtp_certificates) as server:
        with pytest.raises(ValueError, match="must check the certificate"):
            connect_smtp(server.config, password=PASSWORD, ssl_context=context)


def test_a_server_that_cant_be_reached_is_transient() -> None:
    """Nothing listening is worth trying again later."""
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    server = make_smtp_server(
        {"name": "gone", "host": "127.0.0.1", "port": port, "username": USERNAME}
    )
    with pytest.raises(SendError, match="couldn't reach 127.0.0.1") as caught:
        connect_smtp(server, password=PASSWORD, timeout=5)
    assert caught.value.failure is Failure.TRANSIENT


@pytest.mark.parametrize(
    ("reply", "failure"),
    [("550 5.1.1 No such user", Failure.PERMANENT), ("450 4.2.1 Try later", Failure.TRANSIENT)],
    ids=["550", "450"],
)
def test_a_refused_recipient_stops_the_message_for_everyone(
    smtp_certificates: Certificates, reply: str, failure: Failure
) -> None:
    """No one gets a message that one of its recipients can't: it ends before DATA."""
    handler = Handler(refuse_recipients={"them@example.com": reply})
    with SmtpTestServer(smtp_certificates, handler=handler) as server:
        with connect_smtp(server.config, password=PASSWORD, ssl_context=server.client) as smtp:
            with pytest.raises(SendError, match="refused 1 recipient: them@example.com") as caught:
                smtp.submit(ENVELOPE, MESSAGE)
    assert caught.value.failure is failure
    assert "nothing was sent to anyone" in str(caught.value)
    assert server.handler.received == []


@pytest.mark.parametrize(
    ("reply", "failure"),
    [("451 4.3.0 Try again later", Failure.TRANSIENT), ("554 5.6.0 Rejected", Failure.PERMANENT)],
    ids=["451", "554"],
)
def test_a_message_the_server_doesnt_take_was_not_sent(
    smtp_certificates: Certificates, reply: str, failure: Failure
) -> None:
    """A reply other than 250 to the message itself means it wasn't taken."""
    with SmtpTestServer(smtp_certificates, handler=Handler(data_reply=reply)) as server:
        with connect_smtp(server.config, password=PASSWORD, ssl_context=server.client) as smtp:
            with pytest.raises(SendError, match="didn't take the message") as caught:
                smtp.submit(ENVELOPE, MESSAGE)
    assert caught.value.failure is failure
    assert caught.value.code == int(reply[:3])


@pytest.mark.parametrize(
    ("reply", "code"),
    [("OK: queued as GARBLED", None), ("252 2.0.0 Taken, maybe", 252), ("354 Go on", 354)],
    ids=["unreadable", "252", "354"],
)
def test_a_reply_to_the_message_that_neither_takes_nor_refuses_it_may_have_sent_it(
    smtp_certificates: Certificates, reply: str, code: int | None
) -> None:
    """After the message, only 250 takes it and only a 4xx or 5xx refuses it: any other answer,
    one smtplib can't read included, leaves it unknown, never "nothing was sent" (#461)."""
    with SmtpTestServer(smtp_certificates, handler=Handler(data_reply=reply)) as server:
        with connect_smtp(server.config, password=PASSWORD, ssl_context=server.client) as smtp:
            with pytest.raises(SendError, match="may have been sent") as caught:
                smtp.submit(ENVELOPE, MESSAGE)
    assert caught.value.failure is Failure.UNKNOWN
    assert caught.value.code == code
    assert "nothing was sent" not in str(caught.value)
    assert len(server.handler.received) == 1


def test_a_connection_lost_while_the_message_is_handed_over_may_have_sent_it(
    smtp_certificates: Certificates,
) -> None:
    """Once the message was on its way, a lost connection leaves it unknown, never transient,
    so nothing sends it again by itself."""
    with SmtpTestServer(smtp_certificates, handler=Handler(drop_after_data=True)) as server:
        smtp = connect_smtp(server.config, password=PASSWORD, ssl_context=server.client)
        with smtp, pytest.raises(SendError, match="may have been sent") as caught:
            smtp.submit(ENVELOPE, MESSAGE)
    assert caught.value.failure is Failure.UNKNOWN
    assert len(server.handler.received) == 1


@pytest.mark.parametrize("tls", ["implicit", "starttls"])
def test_a_server_that_never_answers_costs_the_connect_bound_not_the_messages(
    monkeypatch: pytest.MonkeyPatch, tls: str
) -> None:
    """However long a big message's handing over may take, connecting to a server that takes
    the connection and never says a word waits only CONNECT_TIMEOUT (#461)."""
    monkeypatch.setattr(send, "CONNECT_TIMEOUT", 0.5)
    with socket.socket() as silent:
        silent.bind(("127.0.0.1", 0))
        silent.listen(1)  # The system takes the connection; nothing ever answers on it.
        server = make_smtp_server(
            {
                "name": "silent",
                "host": "127.0.0.1",
                "port": silent.getsockname()[1],
                "tls": tls,
                "username": USERNAME,
            }
        )
        started = time.monotonic()
        with pytest.raises(SendError, match="couldn't reach 127.0.0.1") as caught:
            connect_smtp(server, password=PASSWORD, timeout=20)
        waited = time.monotonic() - started
    assert caught.value.failure is Failure.TRANSIENT
    assert waited < 10


def test_once_logged_in_a_reply_may_take_as_long_as_the_message_needs(
    smtp_certificates: Certificates,
) -> None:
    """The timeout a big message asks for holds from the login on, for handing it over."""
    with SmtpTestServer(smtp_certificates) as server:
        with connect_smtp(
            server.config, password=PASSWORD, ssl_context=server.client, timeout=600
        ) as smtp:
            assert smtp._smtp.sock.gettimeout() == 600
            smtp.submit(ENVELOPE, MESSAGE)
    assert len(server.handler.received) == 1


def test_the_client_names_no_machine_in_ehlo() -> None:
    """EHLO says an address literal, not the computer's name (D16)."""
    assert EHLO_NAME == "[127.0.0.1]"
    assert socket.gethostname() not in EHLO_NAME
