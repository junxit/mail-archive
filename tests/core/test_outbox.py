"""The outbox (#18): staging in the vault, the life cycle, retries on a fake clock, filing to Sent,
discarding to the bin, and what a crash leaves: a message that may have been sent is never sent
again by itself."""

import email.utils
import hashlib
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Self

import pytest

from mail_archive.config import SenderIdentity
from mail_archive.core import bin as vault_bin
from mail_archive.core.outbox import (
    ATTEMPTS,
    OutboxError,
    State,
    discard,
    file_sent,
    is_held,
    outbox_lock,
    outbox_message,
    outbox_messages,
    prepare,
    send_staged,
    stage,
    transmitted,
)
from mail_archive.core.send import Envelope, Failure, SendError, connect_smtp
from mail_archive.core.vault import Vault, open_vault
from mail_archive.demo.fake_server import FakeImapServer
from tests.smtp_server import PASSWORD, Handler, SmtpTestServer
from tests.tls_imap import Certificates

NOW = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)
IDENTITY = SenderIdentity(email="jade@example.com", account="work", smtp_server="work")
SMTP_HOST = "smtp.example.com"  # Not Gmail's.

MESSAGE = (
    b"From: Jade <jade@example.com>\n"
    b"To: Ines <ines@example.com>, bo@example.com\n"
    b"Cc: cy@example.com\n"
    b"Bcc: secret@example.com,\n"
    b"  Ines@Example.com\n"
    b"Subject: =?utf-8?q?Caf=C3=A9?= on Friday\n"
    b"Message-ID: <friday@example.com>\n"
    b"Date: Thu, 10 Dec 2026 09:00:00 -0600\n"
    b"\n"
    b"Shall we?\n"
)


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    """A new vault."""
    return open_vault(tmp_path / "vault", create=True, check_mounts=False)


@pytest.fixture
def vault_db(vault: Vault) -> Iterator[sqlite3.Connection]:
    """Its vault.db."""
    with closing(vault.open_db()) as connection:
        yield connection


@dataclass
class Clock:
    """A fake clock: sleeping moves it on at once."""

    now: datetime = NOW
    waits: list[float] = field(default_factory=list)

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += timedelta(seconds=seconds)


class Crash(BaseException):
    """What killing the app mid-call looks like to the code under test: nothing after it runs."""


@dataclass
class FakeSmtp:
    """SMTP connections that record what they are handed, failing as told.

    Attributes:
        sent: Each message handed over, as its envelope and bytes, in order.
        failures: What each attempt raises, in turn, before falling back to taking the message:
            a :class:`SendError`, or :class:`Crash` once the message was handed over.
        opened: How many connections were opened.
    """

    sent: list[tuple[Envelope, bytes]] = field(default_factory=list)
    failures: list[BaseException] = field(default_factory=list)
    opened: int = 0

    def __call__(self, *, timeout: float) -> Self:
        self.opened += 1
        return self

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    def submit(self, envelope: Envelope, data: bytes) -> str:
        failure = self.failures.pop(0) if self.failures else None
        if isinstance(failure, Crash):
            self.sent.append((envelope, data))
        if failure is not None:
            raise failure
        self.sent.append((envelope, data))
        return "250 2.0.0 queued"

    def close(self) -> None:
        return None


def staged(
    vault: Vault, vault_db: sqlite3.Connection, raw: bytes = MESSAGE, *, undo_seconds: int = 15
) -> int:
    """Stage a message, as the send command does, and return its number."""
    prepared = prepare(raw, now=NOW)
    return stage(vault, vault_db, prepared, IDENTITY, undo_seconds=undo_seconds, now=NOW).id


def transient(text: str = "451 try later") -> SendError:
    return SendError(text, Failure.TRANSIENT, code=451)


# --- Preparing ----------------------------------------------------------------------------------


def test_preparing_ends_every_line_with_crlf_and_reads_the_envelope() -> None:
    """Each line ends with CRLF; recipients are To, Cc and Bcc in order, each address once."""
    prepared = prepare(MESSAGE, now=NOW)
    assert prepared.data == MESSAGE.replace(b"\n", b"\r\n")
    assert prepared.sender == "jade@example.com"
    assert prepared.recipients == (
        "ines@example.com",
        "bo@example.com",
        "cy@example.com",
        "secret@example.com",
    )
    assert prepared.message_id == "<friday@example.com>"
    assert prepared.subject == "Café on Friday"
    assert prepared.added == ()


def test_a_message_without_message_id_or_date_gets_them() -> None:
    """They go first in the header, and nothing else changes."""
    raw = b"From: jade@example.com\r\nTo: bo@example.com\r\n\r\nHi\r\n"
    prepared = prepare(raw, now=NOW)
    assert prepared.added == ("Message-ID", "Date")
    first, second, rest = prepared.data.split(b"\r\n", 2)
    assert first.startswith(b"Message-ID: <") and first.endswith(b"@example.com>")
    assert prepared.message_id == first.removeprefix(b"Message-ID: ").decode()
    assert second == f"Date: {email.utils.format_datetime(NOW.astimezone())}".encode()
    assert rest == raw
    assert prepare(raw, now=NOW).message_id != prepared.message_id


@pytest.mark.parametrize(
    ("raw", "problem"),
    [
        (b"\r\nBody only\r\n", "it has no header"),
        (b"To: bo@example.com\r\n\r\nHi\r\n", "From must name exactly one address"),
        (
            b"From: a@example.com, b@example.com\r\nTo: bo@example.com\r\n\r\n",
            "From must name exactly one address",
        ),
        (b"From: a@example.com\r\nSubject: none\r\n\r\n", "it has no recipient"),
        (b"From: a@example.com\r\nTo: Bo <bo>\r\n\r\n", "its To holds 'bo', which isn't an"),
        (b"From: a@example.com\r\nTo: bo@example.com\r\n\r\nNUL\0\r\n", "NUL byte"),
        (b"From: a@example.com\r\nResent-To: bo@example.com\r\n\r\n", "Resent- fields"),
        (b"From a@example.com Thu Dec 10 09:00:00 2026\r\nTo: bo@example.com\r\n\r\n", "isn't a"),
        (
            b"From: a@example.com\r\nTo: b@example.com\r\nMessage-ID: <1@x>\r\nMessage-ID: <2@x>"
            b"\r\n\r\n",
            "it has 2 Message-Id fields",
        ),
        (b"From: a@example.com\r\nTo: b@example.com\r\nMessage-ID:\r\n\r\n", "Message-ID is empty"),
    ],
)
def test_what_cant_be_sent_as_it_is_is_refused(raw: bytes, problem: str) -> None:
    """Each problem is named; nothing is changed to make the message fit."""
    with pytest.raises(OutboxError, match=problem):
        prepare(raw, now=NOW)


def test_undisclosed_recipients_name_no_one_and_bcc_does() -> None:
    """An empty group, as undisclosed-recipients:; writes one, is no recipient and no error."""
    raw = b"From: a@example.com\r\nTo: undisclosed-recipients:;\r\nBcc: b@example.com\r\n\r\n"
    assert prepare(raw, now=NOW).recipients == ("b@example.com",)


@pytest.mark.parametrize(
    "bcc",
    [b"Bcc:", b"Bcc: ", b"Bcc: (no one (at all))", b"Bcc:\r\n "],
    ids=["empty", "a space", "a comment", "folded"],
)
def test_an_empty_bcc_names_no_one_and_is_no_error(bcc: bytes) -> None:
    """RFC 5322 lets a Bcc name no one (§3.6.3): it adds no recipient, and goes nowhere."""
    raw = b"From: a@example.com\r\nTo: b@example.com\r\n" + bcc + b"\r\nSubject: x\r\n\r\nHi\r\n"
    prepared = prepare(raw, now=NOW)
    assert prepared.recipients == ("b@example.com",)
    assert bcc in prepared.data
    assert b"Bcc" not in transmitted(prepared.data)


def test_the_server_is_handed_the_message_without_its_bcc_field() -> None:
    """Bcc and its folded line go; every other byte stays; a message without Bcc goes as it is."""
    data = prepare(MESSAGE, now=NOW).data
    handed = transmitted(data)
    assert b"secret@example.com" not in handed
    assert b"Bcc" not in handed
    without = data.replace(b"Bcc: secret@example.com,\r\n  Ines@Example.com\r\n", b"")
    assert handed == without
    assert transmitted(without) == without


# --- Staging ------------------------------------------------------------------------------------


def test_staging_writes_the_message_to_the_accounts_outbox(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The file is Local/<account>/Outbox/cur/L<hash>:2,S.eml, holding exactly what was staged."""
    prepared = prepare(MESSAGE, now=NOW)
    message = stage(vault, vault_db, prepared, IDENTITY, undo_seconds=15, now=NOW)
    digest = hashlib.sha256(prepared.data).hexdigest()
    assert message.path == f"Local/work/Outbox/cur/L{digest[:16]}:2,S.eml"
    assert (vault.root / message.path).read_bytes() == prepared.data
    assert message.state is State.STAGED
    assert message.send_after == NOW + timedelta(seconds=15)
    assert message.recipients == prepared.recipients
    assert (message.sender, message.smtp_server, message.account) == (
        "jade@example.com",
        "work",
        "work",
    )
    assert list((vault.root / "Local/work/Outbox/tmp").iterdir()) == []


def test_the_same_message_is_never_staged_twice(vault: Vault, vault_db: sqlite3.Connection) -> None:
    """Its Message-ID is in the outbox already, so a second send by mistake is refused."""
    first = staged(vault, vault_db)
    with pytest.raises(OutboxError, match=f"as message {first}, staged"):
        staged(vault, vault_db)


def test_the_same_file_without_a_message_id_is_never_staged_twice(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Each preparing gives it a new Message-ID, so its bytes tell: the same file, whatever its
    line breaks, is refused while the first is in the outbox, and staged once that one was
    discarded (#461)."""
    raw = b"From: jade@example.com\nTo: bo@example.com\nSubject: Lunch\n\nFriday?\n"
    first = staged(vault, vault_db, raw)
    again = prepare(raw, now=NOW)
    assert again.message_id != outbox_message(vault_db, first).message_id
    with pytest.raises(OutboxError, match=f"the same file, .* as message {first}, staged"):
        stage(vault, vault_db, again, IDENTITY, undo_seconds=15, now=NOW)
    with pytest.raises(OutboxError, match="the same file"):
        staged(vault, vault_db, raw.replace(b"\n", b"\r\n"))
    assert len(outbox_messages(vault_db)) == 1
    discard(vault, vault_db, first, now=NOW)
    assert stage(vault, vault_db, again, IDENTITY, undo_seconds=15, now=NOW).state is State.STAGED


def test_a_message_from_another_address_isnt_the_identitys(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The identity sends only its own address's mail."""
    raw = MESSAGE.replace(b"jade@example.com", b"someone@example.com")
    with pytest.raises(OutboxError, match="isn't the identity's address"):
        staged(vault, vault_db, raw)
    assert outbox_messages(vault_db) == []


# --- Sending ------------------------------------------------------------------------------------


def test_a_message_is_sent_once_with_bcc_in_the_envelope_only(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The server gets the bytes less Bcc, every recipient in the envelope, and it's recorded."""
    number = staged(vault, vault_db)
    smtp, clock = FakeSmtp(), Clock()
    message = send_staged(vault, vault_db, number, connect=smtp, sleep=clock.sleep, clock=clock)
    assert message.state is State.SENT
    assert (message.attempts, message.reply, message.sent_at) == (1, "250 2.0.0 queued", NOW)
    [(envelope, data)] = smtp.sent
    assert envelope == Envelope("jade@example.com", message.recipients)
    assert "secret@example.com" in envelope.recipients
    assert data == transmitted((vault.root / message.path).read_bytes())
    assert clock.waits == []


def test_a_transient_failure_is_tried_again_after_waits_that_double(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Two failures before the message went: waits of 5 and 10 seconds, then it's sent."""
    number = staged(vault, vault_db)
    smtp, clock = FakeSmtp(failures=[transient(), transient()]), Clock()
    seen: list[tuple[State, float]] = []
    message = send_staged(
        vault,
        vault_db,
        number,
        connect=smtp,
        sleep=clock.sleep,
        clock=clock,
        waiting=lambda waited, seconds: seen.append((waited.state, seconds)),
    )
    assert message.state is State.SENT
    assert message.attempts == 3
    assert clock.waits == [5.0, 10.0]
    assert seen == [(State.FAILED, 5.0), (State.FAILED, 10.0)]
    assert len(smtp.sent) == 1


def test_transient_failures_that_dont_pass_leave_it_failed(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """After every attempt fails, it waits in the outbox, failed, for the user's Retry."""
    number = staged(vault, vault_db)
    smtp, clock = FakeSmtp(failures=[transient() for _ in range(ATTEMPTS)]), Clock()
    message = send_staged(vault, vault_db, number, connect=smtp, sleep=clock.sleep, clock=clock)
    assert (message.state, message.attempts) == (State.FAILED, ATTEMPTS)
    assert message.error == "451 try later"
    assert clock.waits == [5.0, 10.0, 20.0]
    assert smtp.sent == []
    retried = send_staged(vault, vault_db, number, connect=FakeSmtp(), clock=clock)
    assert (retried.state, retried.attempts, retried.error) == (State.SENT, ATTEMPTS + 1, None)


def test_a_permanent_failure_isnt_tried_again(vault: Vault, vault_db: sqlite3.Connection) -> None:
    """A refusal for good fails at once, with no wait."""
    number = staged(vault, vault_db)
    refused = SendError("535 login refused", Failure.PERMANENT, code=535)
    smtp, clock = FakeSmtp(failures=[refused]), Clock()
    message = send_staged(vault, vault_db, number, connect=smtp, sleep=clock.sleep, clock=clock)
    assert (message.state, message.attempts, message.error) == (
        State.FAILED,
        1,
        "535 login refused",
    )
    assert clock.waits == []


def test_a_connection_lost_on_the_way_leaves_it_sending_for_the_user(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """It may have been sent: no attempt follows, and only the user's resend sends it again."""
    number = staged(vault, vault_db)
    lost = SendError("lost the connection; it may have been sent", Failure.UNKNOWN)
    smtp, clock = FakeSmtp(failures=[lost]), Clock()
    message = send_staged(vault, vault_db, number, connect=smtp, sleep=clock.sleep, clock=clock)
    assert (message.state, message.attempts) == (State.SENDING, 1)
    assert "may have been sent" in (message.error or "")
    assert clock.waits == []
    with pytest.raises(OutboxError, match="may have been sent already"):
        send_staged(vault, vault_db, number, connect=smtp, clock=clock)
    resent = send_staged(vault, vault_db, number, connect=smtp, resend=True, clock=clock)
    assert (resent.state, resent.attempts) == (State.SENT, 2)


def test_a_message_left_sending_by_a_crash_is_never_sent_again_by_itself(
    vault: Vault, tmp_path: Path
) -> None:
    """Killed while the message was on its way, the run leaves it sending. After a restart, with
    the clock days on, every undo window and wait long past, sending other mail never sends it,
    and neither does anything else but the user's resend."""
    smtp, clock = FakeSmtp(failures=[Crash()]), Clock()
    lock_dir = tmp_path / "locks"
    with closing(vault.open_db()) as vault_db:
        number = staged(vault, vault_db, undo_seconds=0)
        with outbox_lock(lock_dir, vault, number), pytest.raises(Crash):
            send_staged(vault, vault_db, number, connect=smtp, sleep=clock.sleep, clock=clock)
    assert len(smtp.sent) == 1  # Handed over once, before the crash.

    clock.now += timedelta(days=3)
    with closing(vault.open_db()) as vault_db:  # The restart.
        crashed = outbox_message(vault_db, number)
        assert (crashed.state, crashed.attempts) == (State.SENDING, 1)
        assert not is_held(lock_dir, vault, number)  # No run is sending it: it was left.
        other = staged(vault, vault_db, MESSAGE.replace(b"friday@", b"saturday@"))
        with outbox_lock(lock_dir, vault, other):
            send_staged(vault, vault_db, other, connect=smtp, sleep=clock.sleep, clock=clock)
        with pytest.raises(OutboxError, match="may have been sent already"):
            send_staged(vault, vault_db, number, connect=smtp, sleep=clock.sleep, clock=clock)
        assert outbox_message(vault_db, number).state is State.SENDING
    assert [data.count(b"friday@example.com") for _, data in smtp.sent] == [1, 0]
    assert clock.waits == []


def test_killed_during_the_undo_window_it_waits_to_be_sent_or_cancelled(
    vault: Vault, tmp_path: Path
) -> None:
    """A run that stopped while counting down leaves the message staged, its lock free; after a
    restart it is ready to send, or to cancel, and nothing sends it unasked."""
    lock_dir = tmp_path / "locks"
    with closing(vault.open_db()) as vault_db:
        number = staged(vault, vault_db, undo_seconds=300)
        with outbox_lock(lock_dir, vault, number):
            assert is_held(lock_dir, vault, number)  # Counting down.
    with closing(vault.open_db()) as vault_db:  # The restart.
        message = outbox_message(vault_db, number)
        assert message.state is State.STAGED
        assert not is_held(lock_dir, vault, number)
        assert (vault.root / message.path).is_file()
        smtp = FakeSmtp()
        sent = send_staged(vault, vault_db, number, connect=smtp)
        assert sent.state is State.SENT
        assert len(smtp.sent) == 1


def test_a_changed_file_is_never_sent(vault: Vault, vault_db: sqlite3.Connection) -> None:
    """The bytes sent are the bytes staged, or nothing is sent."""
    number = staged(vault, vault_db)
    path = vault.root / outbox_message(vault_db, number).path
    path.chmod(0o600)
    path.write_bytes(path.read_bytes() + b"changed\r\n")
    smtp = FakeSmtp()
    with pytest.raises(OutboxError, match="holds other bytes than were staged"):
        send_staged(vault, vault_db, number, connect=smtp)
    assert (smtp.opened, outbox_message(vault_db, number).state) == (0, State.STAGED)


def test_a_staged_message_never_changes_in_the_records(
    vault_db: sqlite3.Connection, vault: Vault
) -> None:
    """vault.db refuses to change what was staged, or to move a message back."""
    number = staged(vault, vault_db)
    with pytest.raises(sqlite3.IntegrityError, match="never changes"):
        vault_db.execute("UPDATE outbox SET recipients = '[]' WHERE id = ?", (number,))
    vault_db.execute("UPDATE outbox SET state = 'sending' WHERE id = ?", (number,))
    vault_db.execute("UPDATE outbox SET state = 'sent' WHERE id = ?", (number,))
    with pytest.raises(sqlite3.IntegrityError, match="moves only forward"):
        vault_db.execute("UPDATE outbox SET state = 'staged' WHERE id = ?", (number,))
    with pytest.raises(sqlite3.IntegrityError, match="moves only forward"):
        vault_db.execute("UPDATE outbox SET state = 'discarded' WHERE id = ?", (number,))


# --- Filing -------------------------------------------------------------------------------------


def sent_message(vault: Vault, vault_db: sqlite3.Connection) -> int:
    number = staged(vault, vault_db)
    send_staged(vault, vault_db, number, connect=FakeSmtp(), clock=Clock())
    return number


def sent_folder_messages(server: FakeImapServer, folder: str) -> list:
    with server.connect() as session:
        session.examine(folder)
        return session.fetch_messages(session.search_all_uids())


def test_a_sent_message_is_added_to_sent_byte_for_byte_with_bcc(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The Sent copy is the staged bytes, Bcc and all, seen, and the vault keeps the same."""
    server = FakeImapServer()
    server.add_folder("Sent Items", special_use="\\Sent")
    number = sent_message(vault, vault_db)
    with server.connect_writable() as session:
        message = file_sent(vault, vault_db, number, session, smtp_host=SMTP_HOST, clock=Clock())
    [copy] = sent_folder_messages(server, "Sent Items")
    vault_copy = (vault.root / message.path).read_bytes()
    assert copy.data == vault_copy
    assert b"Bcc: secret@example.com" in vault_copy
    assert "\\Seen" in copy.flags
    assert (message.state, message.sent_folder, message.sent_uid) == (
        State.FILED,
        "Sent Items",
        copy.uid,
    )


@pytest.mark.parametrize("smtp_host", ["smtp.gmail.com", "SMTP.GoogleMail.com."])
def test_gmail_files_what_its_own_smtp_server_sent_itself(
    vault: Vault, vault_db: sqlite3.Connection, smtp_host: str
) -> None:
    """On Gmail, sent through Gmail's SMTP server, nothing is added: it is in Sent Mail already."""
    server = FakeImapServer(gmail=True)
    number = sent_message(vault, vault_db)
    with server.connect_writable() as session:
        message = file_sent(vault, vault_db, number, session, smtp_host=smtp_host, clock=Clock())
    assert (message.state, message.sent_folder) == (State.FILED, None)
    assert server.calls.count("append") == 0
    assert sent_folder_messages(server, "[Gmail]/Sent Mail") == []


def test_a_gmail_accounts_mail_sent_through_another_smtp_server_is_added_to_sent_mail(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Gmail files only what its own SMTP server sends: through any other, the message is added
    to Sent Mail as on any server, or the account would have no Sent copy (#461)."""
    server = FakeImapServer(gmail=True)
    number = sent_message(vault, vault_db)
    with server.connect_writable() as session:
        message = file_sent(vault, vault_db, number, session, smtp_host=SMTP_HOST, clock=Clock())
    [copy] = sent_folder_messages(server, "[Gmail]/Sent Mail")
    assert copy.data == (vault.root / message.path).read_bytes()
    assert (message.state, message.sent_folder, message.sent_uid) == (
        State.FILED,
        "[Gmail]/Sent Mail",
        copy.uid,
    )


def test_a_server_without_a_sent_folder_leaves_it_sent_with_the_problem(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """It went, so it stays sent; the problem is recorded, for the user's Retry of the filing."""
    server = FakeImapServer()
    number = sent_message(vault, vault_db)
    with server.connect_writable() as session, pytest.raises(OutboxError, match="no Sent folder"):
        file_sent(vault, vault_db, number, session, smtp_host=SMTP_HOST, clock=Clock())
    message = outbox_message(vault_db, number)
    assert message.state is State.SENT
    assert "couldn't add it to the Sent folder" in (message.error or "")
    server.add_folder("Sent")
    with server.connect_writable() as session:
        filed = file_sent(vault, vault_db, number, session, smtp_host=SMTP_HOST)
    assert filed.state is State.FILED


# --- Discarding ---------------------------------------------------------------------------------


@pytest.mark.parametrize("state", [State.STAGED, State.FAILED, State.SENDING])
def test_discarding_moves_the_file_to_the_vault_bin(
    vault: Vault, vault_db: sqlite3.Connection, state: State
) -> None:
    """The user's Discard is the only way the file leaves, and it goes to the bin, never gone."""
    number = staged(vault, vault_db)
    failures = {
        State.FAILED: [SendError("550 no", Failure.PERMANENT, code=550)],
        State.SENDING: [SendError("lost", Failure.UNKNOWN)],
    }.get(state)
    if failures is not None:
        send_staged(vault, vault_db, number, connect=FakeSmtp(failures=failures), clock=Clock())
    message = discard(vault, vault_db, number, now=NOW)
    assert message.state is State.DISCARDED
    assert not (vault.root / message.path).exists()
    [entry] = vault_bin.entries(vault_db)
    assert (entry.path, entry.sha256) == (message.path, message.sha256)
    assert entry.note == {"discarded": True, "outbox": number}


def test_mail_that_went_cant_be_discarded(vault: Vault, vault_db: sqlite3.Connection) -> None:
    """A sent message's file is the vault's copy of it; Discard leaves it."""
    number = sent_message(vault, vault_db)
    with pytest.raises(OutboxError, match="is sent, so it can't be discarded"):
        discard(vault, vault_db, number)
    assert (vault.root / outbox_message(vault_db, number).path).is_file()


# --- Over the wire ------------------------------------------------------------------------------


@pytest.mark.parametrize("starttls", [False, True], ids=["implicit TLS", "STARTTLS"])
def test_bcc_recipients_get_it_the_header_doesnt_name_them_and_the_copies_do(
    vault: Vault, vault_db: sqlite3.Connection, smtp_certificates: Certificates, starttls: bool
) -> None:
    """Through aiosmtpd, over either TLS: the Bcc recipient is in RCPT TO, no Bcc header goes
    out, and the Sent copy and the vault copy both keep it."""
    imap = FakeImapServer()
    imap.add_folder("Sent", special_use="\\Sent")
    number = staged(vault, vault_db)
    with SmtpTestServer(smtp_certificates, starttls=starttls) as server:

        def connect(*, timeout: float) -> object:
            return connect_smtp(
                server.config, password=PASSWORD, timeout=timeout, ssl_context=server.client
            )

        sent = send_staged(vault, vault_db, number, connect=connect)
    assert sent.state is State.SENT
    [received] = server.handler.received
    assert "secret@example.com" in received.recipients
    assert b"Bcc" not in received.data.split(b"\r\n\r\n")[0]
    assert b"secret@example.com" not in received.data
    with imap.connect_writable() as session:
        filed = file_sent(vault, vault_db, number, session, smtp_host=server.config.host)
    [copy] = sent_folder_messages(imap, "Sent")
    vault_copy = (vault.root / filed.path).read_bytes()
    assert b"Bcc: secret@example.com" in copy.data
    assert copy.data == vault_copy
    assert received.data == transmitted(vault_copy)


def test_a_reply_that_cant_be_read_after_the_message_never_sends_it_twice(
    vault: Vault, vault_db: sqlite3.Connection, smtp_certificates: Certificates
) -> None:
    """A server that took the message but answered "OK: queued", which smtplib can't read, may
    have sent it: the message stays sending, and a plain retry refuses to send it again (#461)."""
    number = staged(vault, vault_db, undo_seconds=0)
    handler = Handler(data_reply="OK: queued as GARBLED")
    with SmtpTestServer(smtp_certificates, handler=handler) as server:

        def connect(*, timeout: float) -> object:
            return connect_smtp(
                server.config, password=PASSWORD, timeout=timeout, ssl_context=server.client
            )

        clock = Clock()
        first = send_staged(vault, vault_db, number, connect=connect, sleep=clock.sleep)
        assert (first.state, first.attempts) == (State.SENDING, 1)
        assert "may have been sent" in (first.error or "")
        with pytest.raises(OutboxError, match="may have been sent already"):
            send_staged(vault, vault_db, number, connect=connect, sleep=clock.sleep)
    assert len(handler.received) == 1
    assert clock.waits == []
