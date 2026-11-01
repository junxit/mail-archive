"""The read-only adapter against a real server: Dovecot, in CI's integration job.

The contract suite (``tests/contract/``) also runs against Dovecot. These tests add what only a
real server shows: TLS both ways, certificate checks, the guard's refusals leaving the mailbox
alone, and generated mail, edge cases included, coming back byte for byte.
"""

import socket
import ssl
from collections.abc import Callable, Iterator
from datetime import UTC, datetime

import pytest

from mail_archive.core.imap import ImapConnectionError, ImapLoginError
from mail_archive.core.imap_adapter import GuardedIMAPClient, PasswordLogin, connect
from mail_archive.core.imap_guard import ReadOnlyViolation
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.generator import MIN_SIZE, AccountShape, generate
from tests.integration.harness import (
    HOST,
    IMAP_PORT,
    IMAPS_PORT,
    NON_ASCII_PASSWORD,
    PASSWORD,
    DovecotContractServer,
    context,
    open_session,
)
from tests.messages import INVOICE, PLAIN

pytestmark = pytest.mark.integration

WHEN = datetime(2026, 9, 24, 7, 30, tzinfo=UTC)
FOLDERS = {
    "INBOX": None,
    "Drafts": "\\Drafts",
    "Junk": "\\Junk",
    "Sent": "\\Sent",
    "Trash": "\\Trash",
}


@pytest.fixture
def dovecot() -> Iterator[DovecotContractServer]:
    """A fresh user's mailbox on Dovecot.

    Yields:
        The server.
    """
    server = DovecotContractServer()
    try:
        yield server
    finally:
        server.close()


def test_dovecot_offers_what_sync_relies_on(dovecot: DovecotContractServer) -> None:
    """The harness has CONDSTORE, QRESYNC and SPECIAL-USE, and the rest the adapter uses."""
    with dovecot.connect() as session:
        capabilities = session.capabilities()
    assert {"CONDSTORE", "QRESYNC", "SPECIAL-USE", "ENABLE", "ESEARCH", "IDLE"} <= capabilities


def test_lists_folders_with_their_special_use_flags(dovecot: DovecotContractServer) -> None:
    """LIST shows INBOX and the four standard folders, each with its SPECIAL-USE flag."""
    with dovecot.connect() as session:
        folders = {folder.name: folder for folder in session.list_folders()}
    assert {name: folders[name].special_use for name in FOLDERS} == FOLDERS
    assert all(folder.selectable and folder.delimiter == "/" for folder in folders.values())


def test_examines_a_folder_read_only(dovecot: DovecotContractServer) -> None:
    """EXAMINE opens INBOX read-only and reports its counters, HIGHESTMODSEQ included."""
    uid = dovecot.append("INBOX", PLAIN, internal_date=WHEN)
    with dovecot.connect() as session:
        info = session.examine("INBOX")
    assert info.read_only
    assert info.exists == 1
    assert info.uidnext is not None
    assert info.uidnext > uid
    assert info.highest_modseq is not None


def test_fetches_mail_byte_for_byte_without_marking_it_read(
    dovecot: DovecotContractServer,
) -> None:
    """Every generated message, edge cases and a 10 MiB one included, reads back exactly.

    Its header row matches what the fake server makes of the same bytes, and nothing gets
    ``\\Seen``, as another session sees.
    """
    messages = list(generate(AccountShape.IMAP, seed=28, size=MIN_SIZE))
    raw = {dovecot.append("INBOX", m.raw, internal_date=m.internal_date): m.raw for m in messages}
    with dovecot.connect() as session:
        session.examine("INBOX")
        rows = session.fetch_headers(raw)
        fetched = session.fetch_messages(raw)
    assert [row.uid for row in rows] == sorted(raw)
    assert {message.uid: message.data for message in fetched} == raw
    assert all(message.size == len(message.data) for message in fetched)

    fake = FakeImapServer()
    for message in messages:
        fake.add_message("INBOX", message.raw, internal_date=message.internal_date)
    with fake.connect() as session:
        session.examine("INBOX")
        expected = session.fetch_headers(session.search_all_uids())
    for row, want in zip(rows, expected, strict=True):
        assert (row.size, row.internal_date) == (want.size, want.internal_date)
        assert row.envelope.message_id == want.envelope.message_id
        assert row.message_id == want.message_id
        assert [part.content_type for part in row.body.walk()] == [
            part.content_type for part in want.body.walk()
        ]
        assert row.body.has_attachment == want.body.has_attachment
        assert (row.references, row.list_unsubscribe, row.precedence, row.auto_submitted) == (
            want.references,
            want.list_unsubscribe,
            want.precedence,
            want.auto_submitted,
        )

    with dovecot.connect() as other:
        other.examine("INBOX")
        assert not any("\\Seen" in row.flags for row in other.fetch_flags(raw))


def plain_capabilities() -> bytes:
    """Ask Dovecot's plain port for its capabilities, without TLS.

    Returns:
        The untagged CAPABILITY reply.
    """
    with socket.create_connection((HOST, IMAP_PORT), timeout=10) as plain:
        reader = plain.makefile("rb")
        reader.readline()  # The greeting.
        plain.sendall(b"a CAPABILITY\r\n")
        lines = []
        while not (line := reader.readline()).startswith(b"a "):
            lines.append(line)
    return b"".join(lines)


def test_starttls_on_the_plain_port(dovecot: DovecotContractServer) -> None:
    """STARTTLS upgrades the plain connection before login, with the certificate checked.

    Dovecot refuses LOGIN in plain text there (LOGINDISABLED), so a login that succeeds on
    that port went over TLS.
    """
    assert b"LOGINDISABLED" in plain_capabilities()
    dovecot.append("INBOX", PLAIN, internal_date=WHEN)
    with open_session(dovecot.user, starttls=True) as session:
        assert isinstance(session._client.socket(), ssl.SSLSocket)
        assert "LOGINDISABLED" not in session.capabilities()
        assert session.status("INBOX").messages == 1


@pytest.mark.parametrize(("port", "tls"), [(IMAPS_PORT, "implicit"), (IMAP_PORT, "starttls")])
def test_an_untrusted_certificate_is_refused(
    dovecot: DovecotContractServer, port: int, tls: str
) -> None:
    """With only the system's CAs trusted, the harness's certificate fails, both ways."""
    with pytest.raises(ImapConnectionError, match="certificate"):
        connect(HOST, port, tls=tls, login=PasswordLogin(dovecot.user, PASSWORD))  # type: ignore[arg-type]


def test_a_wrong_password_is_refused(dovecot: DovecotContractServer) -> None:
    """Dovecot's refusal comes back as ImapLoginError, without the password in it."""
    with pytest.raises(ImapLoginError) as caught:
        connect(
            HOST,
            IMAPS_PORT,
            login=PasswordLogin(dovecot.user, "not the password"),
            ssl_context=context(),
        )
    assert "not the password" not in str(caught.value)


@pytest.mark.parametrize("starttls", [False, True], ids=["IMAPS", "STARTTLS"])
def test_a_password_outside_ascii_logs_in(dovecot: DovecotContractServer, starttls: bool) -> None:
    """Dovecot takes a password outside ASCII through AUTHENTICATE PLAIN, in UTF-8, either way.

    LOGIN can't carry it, so the adapter never sends it that way. The session opens the same
    mailbox that the ASCII password does.
    """
    dovecot.append("INBOX", PLAIN, internal_date=WHEN)
    with open_session(dovecot.user, starttls=starttls, password=NON_ASCII_PASSWORD) as session:
        assert session.status("INBOX").messages == 1


def test_a_wrong_password_outside_ascii_is_refused(dovecot: DovecotContractServer) -> None:
    """Dovecot checks the password that AUTHENTICATE PLAIN sends, and its refusal comes back
    as ImapLoginError, without the password in it."""
    wrong = NON_ASCII_PASSWORD.removesuffix("-𝄞")
    assert wrong != NON_ASCII_PASSWORD
    with pytest.raises(ImapLoginError, match="refused the login") as caught:
        open_session(dovecot.user, password=wrong)
    assert wrong not in str(caught.value)


# Writes that the guard refuses, each given the UID of a message in the open INBOX.
REFUSED: dict[str, Callable[[GuardedIMAPClient, int], object]] = {
    "STORE": lambda client, uid: client.add_flags([uid], [b"\\Seen"]),
    "STORE \\Deleted": lambda client, uid: client.delete_messages([uid]),
    "EXPUNGE": lambda client, uid: client.expunge(),
    "UID EXPUNGE": lambda client, uid: client.uid_expunge([uid]),
    "COPY": lambda client, uid: client.copy([uid], "Trash"),
    "MOVE": lambda client, uid: client.move([uid], "Trash"),
    "APPEND": lambda client, uid: client.append("INBOX", INVOICE),
    "CREATE": lambda client, uid: client.create_folder("Projects"),
    "DELETE": lambda client, uid: client.delete_folder("Junk"),
    "RENAME": lambda client, uid: client.rename_folder("Junk", "Spam"),
    "SELECT": lambda client, uid: client.select_folder("INBOX"),
    # EXAMINE opened INBOX read-only, so these two couldn't set \Seen even if they got through:
    # for them, the ReadOnlyViolation is the check, and the unchanged mailbox proves nothing.
    "FETCH BODY[]": lambda client, uid: client.fetch([uid], ["BODY[]"]),
    "FETCH RFC822": lambda client, uid: client.fetch([uid], ["RFC822"]),
}


@pytest.mark.parametrize("write", REFUSED.values(), ids=REFUSED.keys())
def test_refused_commands_leave_the_mailbox_alone(
    dovecot: DovecotContractServer, write: Callable[[GuardedIMAPClient, int], object]
) -> None:
    """Each write raises on the session's own connection, and Dovecot's mailbox is unchanged."""
    uid = dovecot.append("INBOX", PLAIN, internal_date=WHEN)
    with dovecot.connect() as session:
        session.examine("INBOX")
        with pytest.raises(ReadOnlyViolation):
            session._call(lambda: write(session._client, uid))
        with pytest.raises(ImapConnectionError):
            session.list_folders()
    with dovecot.connect() as check:
        assert {folder.name for folder in check.list_folders()} == set(FOLDERS)
        check.examine("INBOX")
        assert check.search_all_uids() == [uid]
        (row,) = check.fetch_flags([uid])
        assert row.flags == frozenset()
        assert check.status("Trash").messages == 0
