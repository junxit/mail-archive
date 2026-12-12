"""The outbox (#18): every message is staged in the vault before it is sent, and kept there after.

**Staging.** :func:`prepare` reads a message the user asked to send: it puts CRLF at the end of
every line, adds a ``Message-ID`` and a ``Date`` if the message has none, and reads who it is
from and to. :func:`stage` then writes it to its identity's account's outbox,
``Local/<account>/Outbox/`` in the vault (D2), as an ``L<hash>`` file with the ``S`` flag,
through :class:`~mail_archive.core.vault.LocalWriter`, and records it in ``vault.db``'s
``outbox`` table (vault migration 0017). From then on its bytes never change: the server is
handed them less their ``Bcc`` field (:func:`transmitted`), with every Bcc recipient in the
envelope, and the Sent folder gets them whole, so the Sent copy and the vault's keep Bcc.

**Life cycle.** A message moves only forward, each state recorded before the step it starts
(:class:`State`): staged, then sending before each attempt hands it to a server, then sent once
the server answers 250, then filed once it is in the Sent folder. A failure leaves it failed,
for the user's Retry or Discard. A message left sending, by a run that stopped or a connection
lost while the message was on its way, may have been sent: nothing sends it again by itself.
Only :func:`send_staged` sends, and only a message the caller names, which the user asked for
(its ``send`` command or Retry); a transient failure, before the message was handed over, is
tried again after a wait that doubles each time, within that same call.

**Filing.** :func:`file_sent` adds a sent message to the account's Sent folder with ``APPEND``,
on a writable session the caller opened for the job (D6), unless Gmail's own SMTP server sent
a Gmail account's message, which Gmail then files itself. The vault keeps the staged file as
the sent message's copy, byte for byte what was filed.

**Discarding.** :func:`discard` moves a message that wasn't sent, or may not have been, to the
vault bin, the only way a vault file leaves (D9, invariant 5), on the user's request.

**Who does what.** The caller holds :func:`~mail_archive.core.vault.vault_lock` to stage and to
discard, which write the vault's files, and :func:`outbox_lock` for as long as it works on one
message, from staging through sending and filing, so that no two runs send it at once, and so
that a list can tell a message another run is sending from one a run left behind
(:func:`is_held`). Nothing here imports Textual, and nothing runs on the UI thread (D6).
Subjects, addresses and server replies are untrusted text (D20); nothing here logs a message's
content or a password (D16).

Typical usage example:

    prepared = prepare(raw, now=now)
    with vault_lock(lock_dir, vault):
        message = stage(vault, vault_db, prepared, identity, undo_seconds=15, now=now)
    with outbox_lock(lock_dir, vault, message.id):
        message = send_staged(vault, vault_db, message.id, connect=connect)
"""

import email.header
import email.utils
import hashlib
import json
import logging
import re
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Protocol

import filelock

from mail_archive.config import SenderIdentity
from mail_archive.core import bin as vault_bin
from mail_archive.core.db import transaction
from mail_archive.core.identity import normalize_address, normalize_message_id
from mail_archive.core.imap import ImapError, WritableSession
from mail_archive.core.locks import hold_lock
from mail_archive.core.models import FolderInfo
from mail_archive.core.send import Envelope, Failure, SendError, SmtpConnection
from mail_archive.core.vault import (
    LOCAL,
    LocalWriter,
    Vault,
    local_file_name,
    read_file,
)
from mail_archive.core.writes import WriteRefused, append_message

logger = logging.getLogger(__name__)

#: The outbox's directory below ``Local/<account>/`` (D2).
OUTBOX = "Outbox"

#: The flags a message's file has: it is the user's own, so it is seen (D2's ``S``).
FLAGS = frozenset({"\\Seen"})

#: How many times :func:`send_staged` hands a message over, at most, when each attempt fails
#: before the message was on its way.
ATTEMPTS = 4

#: Seconds to wait before the second attempt; each wait after doubles it: 5, 10 and 20.
FIRST_WAIT = 5.0

#: Seconds a logged-in SMTP connection waits for each reply or write, before the message's size
#: adds time for handing it over (:func:`send_timeout`). Connecting and logging in have a bound
#: of their own, :data:`~mail_archive.core.send.CONNECT_TIMEOUT`, whatever the size.
SEND_TIMEOUT = 30.0

#: The slowest upload a message's handing over is given time for, in bytes a second.
SLOWEST_UPLOAD = 50_000

#: The names a Sent folder goes by on servers that don't mark it ``\Sent`` (RFC 6154).
SENT_NAMES = ("sent", "sent items", "sent messages", "sent mail", "inbox.sent", "inbox/sent")

#: Gmail's own SMTP servers for its users' mail, which put what they send for a Gmail account
#: in its Sent Mail themselves (:func:`files_itself`). Through any other, the message is added.
GMAIL_SMTP_HOSTS = frozenset({"smtp.gmail.com", "smtp.googlemail.com"})

_LINE_BREAK = re.compile(rb"\r\n|\r|\n")
_FIELD_NAME = re.compile(rb"[!-9;-~]+")
# An address a header and SMTP's envelope can carry as it is (config.py's _SENDER).
_ADDRESS = re.compile(r'[^\s@<>()\[\],;:"\\]+@[^\s@<>()\[\],;:"\\]+')
# A group with no members, as "undisclosed-recipients:;" writes one.
_EMPTY_GROUP = re.compile(r"\s*[^:;,<>@]+:\s*;\s*")
# A comment with no comment inside it, quoted pairs allowed (RFC 5322 §3.2.2).
_COMMENT = re.compile(r"\((?:[^()\\]|\\.)*\)")


class OutboxError(Exception):
    """A message can't be staged, sent, filed or discarded as asked. Untrusted text (D20)."""


class OutboxBusy(OutboxError):
    """Another run is working on the message: counting down, sending or filing it."""


class State(StrEnum):
    """Where a message is in its life cycle, as ``vault.db`` records it."""

    STAGED = "staged"
    SENDING = "sending"
    FAILED = "failed"
    SENT = "sent"
    FILED = "filed"
    DISCARDED = "discarded"


#: The states a message can be sent from: failed and staged ones, and, only when the user says to
#: send it again, a message left sending.
SENDABLE = frozenset({State.STAGED, State.FAILED})

#: The states a message can be discarded from: those it wasn't sent from, or may not have been.
DISCARDABLE = frozenset({State.STAGED, State.FAILED, State.SENDING})


@dataclass(frozen=True, slots=True)
class Prepared:
    """A message ready to stage (:func:`prepare`).

    Attributes:
        data: Its bytes, as they will be staged, filed, and, less any ``Bcc``, sent.
        sender: Its From address.
        recipients: Every recipient, from To, Cc and Bcc, each once, in that order.
        message_id: Its Message-ID, normalized.
        subject: Its Subject, decoded, or None. Untrusted (D20).
        added: The header fields :func:`prepare` added, such as ``("Message-ID", "Date")``.
        source_sha256: The sha256 of the message as it was given, its lines ending CRLF, before
            anything was added: the same file prepared again has the same, though a Message-ID
            added to it differs each time.
    """

    data: bytes
    sender: str
    recipients: tuple[str, ...]
    message_id: str
    subject: str | None
    added: tuple[str, ...]
    source_sha256: str


@dataclass(frozen=True, slots=True)
class OutboxMessage:
    """A message in the outbox, as ``vault.db`` records it.

    Attributes:
        id: Its number, which the user names it by.
        account: Its identity's account, whose outbox holds it.
        sender: Its identity's address, the envelope sender.
        smtp_server: The SMTP server it is sent through, by name.
        recipients: Who it is sent to, Bcc's included.
        file_name: Its file in ``Local/<account>/Outbox/cur/``.
        sha256: The sha256 of its bytes.
        size: Their length.
        message_id: Its Message-ID.
        subject: Its Subject, or None. Untrusted (D20).
        state: Where it is in its life cycle.
        send_after: When its undo window ended, or ends.
        attempts: How many times it was handed to a server.
        error: Why its last attempt, or its filing, failed, or None. Untrusted (D20).
        reply: What the server said once it took it, or None. Untrusted (D20).
        sent_folder: The Sent folder it was added to, or None.
        sent_uid: Its UID there, from ``APPENDUID``, or None.
        staged_at: When it was staged.
        sent_at: When the server took it, or None.
        filed_at: When it was filed, or None.
    """

    id: int
    account: str
    sender: str
    smtp_server: str
    recipients: tuple[str, ...]
    file_name: str
    sha256: str
    size: int
    message_id: str
    subject: str | None
    state: State
    send_after: datetime
    attempts: int
    error: str | None
    reply: str | None
    sent_folder: str | None
    sent_uid: int | None
    staged_at: datetime
    sent_at: datetime | None
    filed_at: datetime | None

    @property
    def path(self) -> str:
        """Its file's path in the vault, relative to it, ``/`` between levels."""
        return f"{LOCAL}/{self.account}/{OUTBOX}/cur/{self.file_name}"


def _now() -> datetime:
    """The current time, in UTC."""
    return datetime.now(UTC)


def _seconds(moment: datetime) -> int:
    return int(moment.timestamp())


def _moment(seconds: int | None) -> datetime | None:
    return None if seconds is None else datetime.fromtimestamp(seconds, UTC)


# --- Preparing ----------------------------------------------------------------------------------


def prepare(raw: bytes, *, now: datetime | None = None) -> Prepared:
    """Read a message to be sent, and make it ready to stage.

    Every line ends with CRLF, as SMTP and ``APPEND`` need, and the message ends with one. A
    message without a ``Message-ID`` gets one, made of random digits and its From address's
    domain, and one without a ``Date`` gets the current time, both as the first fields of its
    header; nothing else changes.

    Args:
        raw: The message, as an ``.eml`` file holds it.
        now: The time for an added ``Date``; the current time when None.

    Returns:
        The message, ready to stage.

    Raises:
        OutboxError: If it can't be sent as it is: it has no header, a line of its header isn't
            a field, it holds a NUL byte or a ``Resent-`` field, its From doesn't name exactly
            one address, an address can't be read, it has no recipient, or it holds more than
            one Message-ID or Date, or one that can't be read.
    """
    data = _LINE_BREAK.sub(b"\r\n", raw)
    if not data.endswith(b"\r\n"):
        data += b"\r\n"
    if b"\0" in data:
        raise OutboxError("it holds a NUL byte, which mail can't carry")
    header, _ = _split(data)
    fields = _fields(header)
    names = [name for name, _ in fields]
    if any(name.startswith("resent-") for name in names):
        raise OutboxError("it has Resent- fields; sending a message on again isn't supported")
    senders = _addresses(fields, "from")
    if names.count("from") != 1 or len(senders) != 1:
        raise OutboxError("its From must name exactly one address")
    sender = senders[0]
    recipients = _recipients(fields)
    if not recipients:
        raise OutboxError("it has no recipient in To, Cc or Bcc")
    added: list[bytes] = []
    message_id = _one(fields, "message-id")
    if message_id is None:
        domain = sender.rpartition("@")[2]
        made = f"<{secrets.token_hex(16)}@{domain if domain.isascii() else 'mail.invalid'}>"
        added.append(f"Message-ID: {made}".encode())
        message_id = made
    normalized = normalize_message_id(message_id)
    if normalized is None:
        raise OutboxError("its Message-ID is empty")
    if _one(fields, "date") is None:
        moment = (now or _now()).astimezone()
        added.append(f"Date: {email.utils.format_datetime(moment)}".encode())
    source_sha256 = hashlib.sha256(data).hexdigest()
    data = b"".join(field + b"\r\n" for field in added) + data
    return Prepared(
        data=data,
        sender=sender,
        recipients=recipients,
        message_id=normalized,
        subject=_subject(fields),
        added=tuple(field.split(b":", 1)[0].decode() for field in added),
        source_sha256=source_sha256,
    )


def transmitted(data: bytes) -> bytes:
    """Give a staged message's bytes as the server is handed them: without their Bcc field.

    Bcc recipients are in the envelope; the header that would name them to everyone is left out,
    each of its folded lines with it. Every other byte stays as it is, so a message without Bcc
    goes exactly as staged.

    Args:
        data: The staged bytes.

    Returns:
        The bytes to hand over.
    """
    header, body = _split(data)
    kept = b"".join(field + b"\r\n" for name, field in _fields(header) if name != "bcc")
    return kept if body is None else kept + b"\r\n" + body


def _split(data: bytes) -> tuple[bytes, bytes | None]:
    """Split a message, CRLF throughout, into its header, each field ending CRLF, and its body,
    which is None when no blank line ends the header."""
    if data.startswith(b"\r\n"):
        raise OutboxError("it has no header")
    end = data.find(b"\r\n\r\n")
    if end < 0:
        return data, None
    return data[: end + 2], data[end + 4 :]


def _fields(header: bytes) -> list[tuple[str, bytes]]:
    """List a header's fields: each one's name, in lowercase, and its lines, CRLF between them."""
    fields: list[tuple[str, bytes]] = []
    for line in header.split(b"\r\n")[:-1]:
        if line[:1] in (b" ", b"\t"):
            if not fields:
                raise OutboxError("its header starts with a folded line")
            name, lines = fields[-1]
            fields[-1] = (name, lines + b"\r\n" + line)
            continue
        name, colon, _ = line.partition(b":")
        if not colon or not _FIELD_NAME.fullmatch(name):
            raise OutboxError("a line of its header isn't a header field")
        fields.append((name.decode("ascii").lower(), line))
    return fields


def _value(field: bytes) -> str:
    """A field's value, unfolded, as text."""
    value = field.split(b":", 1)[1]
    return re.sub(rb"\r\n(?=[ \t])", b"", value).decode("utf-8", "replace").strip()


def _one(fields: Sequence[tuple[str, bytes]], name: str) -> str | None:
    """The value of a field a message may have once, or None if it has none."""
    values = [_value(field) for each, field in fields if each == name]
    if len(values) > 1:
        raise OutboxError(f"it has {len(values)} {name.title()} fields, but may have one")
    return values[0] if values else None


def _addresses(fields: Sequence[tuple[str, bytes]], name: str) -> list[str]:
    """Read the addresses of each field of a name, refusing any that can't be sent to.

    A Bcc may name no one, only white space and comments (RFC 5322 §3.6.3); To, Cc and From
    may not.
    """
    found: list[str] = []
    for each, field in fields:
        if each != name:
            continue
        value = _value(field)
        if name == "bcc" and _blank(value):
            continue
        for _, address in email.utils.getaddresses([value]):
            if not address and _EMPTY_GROUP.fullmatch(value):
                continue
            if not _ADDRESS.fullmatch(address):
                shown = address or value
                raise OutboxError(f"its {name.title()} holds {shown!r}, which isn't an address")
            found.append(address)
    return found


def _blank(value: str) -> bool:
    """Say whether a field's value is only white space and comments, RFC 5322's CFWS."""
    while True:
        stripped = _COMMENT.sub("", value)  # The innermost comments, each time round.
        if stripped == value:
            return not value.strip()
        value = stripped


def _recipients(fields: Sequence[tuple[str, bytes]]) -> tuple[str, ...]:
    """Everyone a message goes to, from To, Cc and Bcc in that order, each address once."""
    seen: dict[str | None, str] = {}
    for name in ("to", "cc", "bcc"):
        for address in _addresses(fields, name):
            seen.setdefault(normalize_address(address), address)
    return tuple(seen.values())


def _subject(fields: Sequence[tuple[str, bytes]]) -> str | None:
    """A message's Subject, with any encoded words decoded, for lists."""
    values = [_value(field) for name, field in fields if name == "subject"]
    if not values:
        return None
    try:
        return str(email.header.make_header(email.header.decode_header(values[0])))
    except ValueError, LookupError:
        return values[0]


# --- Staging ------------------------------------------------------------------------------------


def stage(
    vault: Vault,
    vault_db: sqlite3.Connection,
    prepared: Prepared,
    identity: SenderIdentity,
    *,
    undo_seconds: int,
    now: datetime | None = None,
) -> OutboxMessage:
    """Stage a message in its identity's account's outbox, ready to send.

    Its file is written in the outbox's ``tmp/`` and linked into ``cur/``, flushed and read
    back, before ``vault.db`` records it, so a message the outbox lists is always whole on
    disk. A file of the same bytes already there, as a run that stopped before recording it
    left, is the message's. The caller holds the vault's lock.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        prepared: The message, from :func:`prepare`.
        identity: The identity it is sent from: its From address must be the identity's.
        undo_seconds: How long its undo window is.
        now: When it is staged; the current time when None.

    Returns:
        The message, staged.

    Raises:
        OutboxError: If its From isn't the identity's address, or the outbox holds a message
            that wasn't discarded with its Message-ID, or from the same file: one without a
            Message-ID gets a new one each time it is prepared, so its bytes tell.
        VaultError: If the vault is gone, or its outbox's directory can't be used.
        OSError: If the file can't be written.
    """
    if normalize_address(prepared.sender) != normalize_address(identity.email):
        raise OutboxError(
            f"its From, {prepared.sender}, isn't the identity's address, {identity.email}"
        )
    found = vault_db.execute(
        "SELECT id, state FROM outbox WHERE message_id = ? AND state != 'discarded'",
        (prepared.message_id,),
    ).fetchone()
    if found is not None:
        raise OutboxError(
            f"the outbox holds this message already (its Message-ID {prepared.message_id}), as "
            f"message {found[0]}, {found[1]}"
        )
    found = vault_db.execute(
        "SELECT id, state FROM outbox WHERE source_sha256 = ? AND state != 'discarded'",
        (prepared.source_sha256,),
    ).fetchone()
    if found is not None:
        raise OutboxError(
            f"the outbox holds this message already (the same file, before a Message-ID was "
            f"added to it), as message {found[0]}, {found[1]}"
        )
    moment = now or _now()
    sha256 = hashlib.sha256(prepared.data).hexdigest()
    writer = LocalWriter(vault, identity.account, OUTBOX)
    written = writer.write(local_file_name(sha256, FLAGS), prepared.data, sha256)
    writer.sync()
    writer.verify(written)
    with transaction(vault_db):
        cursor = vault_db.execute(
            "INSERT INTO outbox (account, sender, smtp_server, recipients, file_name, sha256, "
            "size, source_sha256, message_id, subject, send_after, staged_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                identity.account,
                identity.email,
                identity.smtp_server,
                json.dumps(list(prepared.recipients)),
                written.name,
                sha256,
                written.size,
                prepared.source_sha256,
                prepared.message_id,
                prepared.subject,
                _seconds(moment + timedelta(seconds=undo_seconds)),
                _seconds(moment),
                _seconds(moment),
            ),
        )
    message = outbox_message(vault_db, cursor.lastrowid)
    logger.info(
        "staged outbox message %d for account %s: %d recipients, %d bytes",
        message.id,
        identity.account,
        len(prepared.recipients),
        written.size,
    )
    return message


# --- Reading ------------------------------------------------------------------------------------

_COLUMNS = (
    "id, account, sender, smtp_server, recipients, file_name, sha256, size, message_id, subject, "
    "state, send_after, attempts, error, reply, sent_folder, sent_uid, staged_at, sent_at, "
    "filed_at"
)


def _message(row: tuple) -> OutboxMessage:
    (
        number,
        account,
        sender,
        server,
        recipients,
        file_name,
        sha256,
        size,
        message_id,
        subject,
        state,
        send_after,
        attempts,
        error,
        reply,
        sent_folder,
        sent_uid,
        staged_at,
        sent_at,
        filed_at,
    ) = row
    return OutboxMessage(
        id=number,
        account=account,
        sender=sender,
        smtp_server=server,
        recipients=tuple(json.loads(recipients)),
        file_name=file_name,
        sha256=sha256,
        size=size,
        message_id=message_id,
        subject=subject,
        state=State(state),
        send_after=_moment(send_after),
        attempts=attempts,
        error=error,
        reply=reply,
        sent_folder=sent_folder,
        sent_uid=sent_uid,
        staged_at=_moment(staged_at),
        sent_at=_moment(sent_at),
        filed_at=_moment(filed_at),
    )


def outbox_message(vault_db: sqlite3.Connection, message_id: int) -> OutboxMessage:
    """Read one message of the outbox.

    Args:
        vault_db: ``vault.db``.
        message_id: Its number.

    Returns:
        The message.

    Raises:
        OutboxError: If the outbox has no message of that number.
    """
    row = vault_db.execute(
        f"SELECT {_COLUMNS} FROM outbox WHERE id = ?",  # noqa: S608 - a constant
        (message_id,),
    ).fetchone()
    if row is None:
        raise OutboxError(f"the outbox has no message {message_id}")
    return _message(row)


def outbox_messages(
    vault_db: sqlite3.Connection, states: Sequence[State] | None = None
) -> list[OutboxMessage]:
    """List the outbox's messages, oldest first.

    Args:
        vault_db: ``vault.db``.
        states: Only those in these states; every one when None.

    Returns:
        The messages.
    """
    rows = vault_db.execute(
        f"SELECT {_COLUMNS} FROM outbox ORDER BY staged_at, id"  # noqa: S608 - a constant
    ).fetchall()
    messages = [_message(row) for row in rows]
    return messages if states is None else [each for each in messages if each.state in states]


def staged_bytes(vault: Vault, message: OutboxMessage) -> bytes:
    """Read a staged message's file, and check that it holds the bytes that were staged.

    Args:
        vault: The vault.
        message: The message.

    Returns:
        Its bytes.

    Raises:
        OutboxError: If the file is missing, can't be read, or holds other bytes than were
            staged: then nothing is sent or filed.
    """
    try:
        data = read_file(vault.root / message.path)
    except FileNotFoundError:
        raise OutboxError(f"its file, {message.path}, is missing from the vault") from None
    except OSError as error:
        raise OutboxError(f"its file, {message.path}, can't be read: {error.strerror}") from None
    if hashlib.sha256(data).hexdigest() != message.sha256:
        raise OutboxError(
            f"its file, {message.path}, holds other bytes than were staged, so it is left as it is"
        )
    return data


# --- Locks --------------------------------------------------------------------------------------


def _lock_path(lock_dir: Path, vault: Vault, message_id: int) -> Path:
    return lock_dir / f"outbox-{vault.id}-{message_id}.lock"


@contextmanager
def outbox_lock(lock_dir: Path, vault: Vault, message_id: int) -> Iterator[None]:
    """Hold a message's lock while working on it, or fail at once if another run holds it.

    The system releases it if the run dies, so a message whose lock is free and that is still
    staged or sending is one a run left behind (:func:`is_held`).

    Args:
        lock_dir: The app data dir's lock directory.
        vault: The vault.
        message_id: The message's number.

    Yields:
        Nothing; the lock is held until the block ends.

    Raises:
        OutboxBusy: If another run holds it.
    """
    busy = OutboxBusy(
        f"another mail-archive is working on outbox message {message_id}; try again once it "
        "finishes"
    )
    with hold_lock(_lock_path(lock_dir, vault, message_id), busy):
        yield


def is_held(lock_dir: Path, vault: Vault, message_id: int) -> bool:
    """Say whether another run is working on a message: counting down, sending or filing it.

    Args:
        lock_dir: The app data dir's lock directory.
        vault: The vault.
        message_id: The message's number.

    Returns:
        True if its lock is held.
    """
    path = _lock_path(lock_dir, vault, message_id)
    if not path.exists():
        return False
    lock = filelock.FileLock(path, mode=0o600, fallback_to_soft=False)
    try:
        lock.acquire(blocking=False)
    except filelock.Timeout:
        return True
    lock.release()
    return False


def forget_lock(lock_dir: Path, vault: Vault, message_id: int) -> None:
    """Remove a message's lock file once it is filed or discarded, while holding the lock.

    Args:
        lock_dir: The app data dir's lock directory.
        vault: The vault.
        message_id: The message's number.
    """
    _lock_path(lock_dir, vault, message_id).unlink(missing_ok=True)


# --- Sending ------------------------------------------------------------------------------------


class Connect(Protocol):
    """How :func:`send_staged` connects to a message's SMTP server and logs in: the run's SMTP
    opener, with the server and the password bound, as ``partial(open_smtp, server,
    password=password)`` binds them."""

    def __call__(self, *, timeout: float) -> SmtpConnection:
        """Connect and log in.

        Args:
            timeout: Seconds to wait for each reply or write once logged in, as the message is
                handed over (:func:`send_timeout`). Connecting and logging in wait no longer
                than :data:`~mail_archive.core.send.CONNECT_TIMEOUT`, whatever the size.

        Returns:
            The connection, to be used in a ``with`` block.

        Raises:
            SendError: If the server can't be reached, or refuses the login.
        """
        ...


def send_timeout(size: int) -> float:
    """Seconds a logged-in SMTP connection gives each reply or write, for a message of a size:
    enough to hand it over at :data:`SLOWEST_UPLOAD`. Connecting doesn't wait this long.

    Args:
        size: The message's length in bytes.

    Returns:
        The timeout.
    """
    return SEND_TIMEOUT + size / SLOWEST_UPLOAD


def send_staged(
    vault: Vault,
    vault_db: sqlite3.Connection,
    message_id: int,
    *,
    connect: Connect,
    resend: bool = False,
    attempts: int = ATTEMPTS,
    first_wait: float = FIRST_WAIT,
    sleep: Callable[[float], object] = time.sleep,
    clock: Callable[[], datetime] = _now,
    waiting: Callable[[OutboxMessage, float], object] | None = None,
) -> OutboxMessage:
    """Send a message of the outbox, as the user asked: its ``send`` command, or Retry.

    Before each attempt the message is recorded as sending, so that a run that stops before the
    attempt ends leaves it so, and nothing sends it again by itself. An attempt that fails
    before the message was handed over, for a reason that may pass (:attr:`Failure.TRANSIENT`),
    is tried again after a wait, up to ``attempts`` in all, the message recorded as failed
    while it waits; one that fails for good leaves it failed. One that loses the connection
    while the message is on its way (:attr:`Failure.UNKNOWN`) leaves it sending: it may have
    been sent. Once the server takes it, it is recorded as sent, ready to file. The caller holds
    the message's :func:`outbox_lock`.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        message_id: The message's number.
        connect: Connects to its SMTP server and logs in, given the timeout to use: the
            run's SMTP opener (:class:`~mail_archive.core.send.SmtpOpener`), with the server
            and password bound (:class:`Connect`).
        resend: Send a message left sending, which may have been sent already. Only the user
            says so.
        attempts: How many times to hand it over, at most.
        first_wait: Seconds to wait before the second attempt; each wait after doubles.
        sleep: Waits a number of seconds; :func:`time.sleep` unless a test's clock.
        clock: The current time.
        waiting: Called before each wait, with the message as recorded and the seconds.

    Returns:
        The message, as recorded once the call ends: sent, failed, or sending.

    Raises:
        OutboxError: If the message isn't one that can be sent (it is sent, filed or discarded,
            or sending without ``resend``), or its file is missing or changed. Nothing is sent.
    """
    message = outbox_message(vault_db, message_id)
    if message.state is State.SENDING and not resend:
        raise OutboxError(
            f"message {message_id} may have been sent already: mail-archive stopped, or lost "
            "the connection, while it was on its way"
        )
    if message.state not in SENDABLE | {State.SENDING}:
        raise OutboxError(f"message {message_id} is {message.state}, so there's nothing to send")
    wire = transmitted(staged_bytes(vault, message))
    envelope = Envelope(message.sender, message.recipients)
    timeout = send_timeout(len(wire))
    wait = first_wait
    for attempt in range(1, attempts + 1):
        message = _begin(vault_db, message, clock())
        try:
            with connect(timeout=timeout) as connection:
                reply = connection.submit(envelope, wire)
                # Recorded before the connection closes, since saying QUIT can take a while.
                sent = _record(vault_db, message, clock(), state=State.SENT, reply=reply)
        except SendError as error:
            if error.failure is Failure.UNKNOWN:
                logger.warning("outbox message %d may have been sent: %s", message.id, error)
                return _record(vault_db, message, clock(), error=str(error))
            final = error.failure is Failure.PERMANENT or attempt == attempts
            logger.warning(
                "outbox message %d wasn't sent (attempt %d of %d): %s",
                message.id,
                attempt,
                attempts,
                error,
            )
            message = _record(vault_db, message, clock(), state=State.FAILED, error=str(error))
            if final:
                return message
            if waiting is not None:
                waiting(message, wait)
            sleep(wait)
            wait *= 2
            continue
        logger.info("outbox message %d was sent", sent.id)
        return sent
    raise AssertionError("unreachable: the last attempt returns")  # pragma: no cover


def _begin(vault_db: sqlite3.Connection, message: OutboxMessage, now: datetime) -> OutboxMessage:
    """Record a message as sending, before an attempt hands it over, if no one else has meanwhile.

    Raises:
        OutboxError: If its row changed since it was read, as another run's would.
    """
    with transaction(vault_db):
        changed = vault_db.execute(
            "UPDATE outbox SET state = 'sending', attempts = attempts + 1, error = NULL, "
            "updated_at = ? WHERE id = ? AND state = ? AND attempts = ?",
            (_seconds(now), message.id, message.state, message.attempts),
        ).rowcount
    if changed != 1:
        raise OutboxError(f"message {message.id} changed while it was being sent; nothing was sent")
    return outbox_message(vault_db, message.id)


def _record(
    vault_db: sqlite3.Connection,
    message: OutboxMessage,
    now: datetime,
    *,
    state: State | None = None,
    error: str | None = None,
    reply: str | None = None,
) -> OutboxMessage:
    """Record what an attempt came to: a new state, why it failed, or what the server said."""
    sets = ["error = ?", "updated_at = ?"]
    values: list[object] = [error, _seconds(now)]
    if state is not None:
        sets.append("state = ?")
        values.append(state)
    if state is State.SENT:
        sets += ["reply = ?", "sent_at = ?"]
        values += [reply, _seconds(now)]
    with transaction(vault_db):
        vault_db.execute(
            f"UPDATE outbox SET {', '.join(sets)} WHERE id = ?",  # noqa: S608 - constants
            (*values, message.id),
        )
    return outbox_message(vault_db, message.id)


def note_problem(vault_db: sqlite3.Connection, message_id: int, problem: str) -> OutboxMessage:
    """Record why a step failed, such as filing a sent message, leaving its state as it is.

    Args:
        vault_db: ``vault.db``.
        message_id: The message's number.
        problem: What went wrong. Untrusted text (D20).

    Returns:
        The message, as recorded.
    """
    with transaction(vault_db):
        vault_db.execute(
            "UPDATE outbox SET error = ?, updated_at = ? WHERE id = ?",
            (problem, _seconds(_now()), message_id),
        )
    return outbox_message(vault_db, message_id)


# --- Filing -------------------------------------------------------------------------------------


def sent_folder(folders: Sequence[FolderInfo]) -> str | None:
    """Find the Sent folder: the one marked ``\\Sent`` (RFC 6154), else one by a usual name.

    Args:
        folders: The server's folders.

    Returns:
        Its name, or None if the server has none.
    """
    selectable = [each for each in folders if not each.has_attribute("\\Noselect")]
    marked = [each.name for each in selectable if each.special_use == "\\Sent"]
    if marked:
        return marked[0]
    named = {each.name.lower(): each.name for each in selectable}
    return next((named[name] for name in SENT_NAMES if name in named), None)


def files_itself(capabilities: Iterable[str], smtp_host: str) -> bool:
    """Say whether the provider files a sent message in Sent itself: a Gmail account's message
    that Gmail's own SMTP server sent. Sent through any other server, a Gmail account's message
    is added to its Sent Mail as any account's is.

    Args:
        capabilities: The account's IMAP server's capabilities.
        smtp_host: The host of the SMTP server the message went through.

    Returns:
        True if nothing is to be added.
    """
    return "X-GM-EXT-1" in capabilities and smtp_host.lower().rstrip(".") in GMAIL_SMTP_HOSTS


def file_sent(
    vault: Vault,
    vault_db: sqlite3.Connection,
    message_id: int,
    session: WritableSession,
    *,
    smtp_host: str,
    clock: Callable[[], datetime] = _now,
) -> OutboxMessage:
    """Add a sent message to its account's Sent folder, and record it as filed.

    The staged bytes go as they are, Bcc and all, with ``\\Seen`` and the time it was sent, so
    the Sent copy is byte for byte the vault's. Gmail files what its own SMTP server sends for a
    Gmail account itself, so then nothing is added (:func:`files_itself`). The session is the
    account's, writable, opened for this job (D6).

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        message_id: The message's number.
        session: A writable session on the account's server.
        smtp_host: The host of the SMTP server the message went through.
        clock: The current time.

    Returns:
        The message, filed.

    Raises:
        OutboxError: If it isn't sent, its file is missing or changed, the server has no Sent
            folder, or it refused the ``APPEND``. The message stays sent, with the problem
            recorded.
    """
    message = outbox_message(vault_db, message_id)
    if message.state is State.FILED:
        return message
    if message.state is not State.SENT:
        raise OutboxError(f"message {message_id} is {message.state}, so it can't be filed")
    try:
        if files_itself(session.capabilities(), smtp_host):
            folder, uidvalidity, uid = None, None, None
        else:
            data = staged_bytes(vault, message)
            folder = sent_folder(session.list_folders())
            if folder is None:
                raise OutboxError("the server has no Sent folder to add it to")
            appended = append_message(
                session, folder, data, flags=FLAGS, internal_date=message.sent_at
            )
            uidvalidity, uid = appended.uidvalidity, appended.uid
    except (OutboxError, WriteRefused, ImapError, ValueError) as error:
        problem = f"couldn't add it to the Sent folder: {error}"
        note_problem(vault_db, message_id, problem)
        raise OutboxError(problem) from None
    now = clock()
    with transaction(vault_db):
        vault_db.execute(
            "UPDATE outbox SET state = 'filed', sent_folder = ?, sent_uidvalidity = ?, "
            "sent_uid = ?, error = NULL, filed_at = ?, updated_at = ? WHERE id = ?",
            (folder, uidvalidity, uid, _seconds(now), _seconds(now), message_id),
        )
    logger.info("filed outbox message %d", message_id)
    return outbox_message(vault_db, message_id)


# --- Discarding ---------------------------------------------------------------------------------


def discard(
    vault: Vault, vault_db: sqlite3.Connection, message_id: int, *, now: datetime | None = None
) -> OutboxMessage:
    """Discard a message that wasn't sent, or may not have been: move its file to the vault bin.

    The user asks for this, which is the only way a vault file leaves (D9, invariant 5). Should
    a run have stopped once the file was in the bin but before the record said so, the bin's
    entry for it is taken as the discard's. The caller holds the vault's lock and the message's.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        message_id: The message's number.
        now: When it is discarded; the current time when None.

    Returns:
        The message, discarded.

    Raises:
        OutboxError: If it was sent, or discarded already.
        BinError: If its file can't be moved to the bin.
    """
    message = outbox_message(vault_db, message_id)
    if message.state not in DISCARDABLE:
        raise OutboxError(f"message {message_id} is {message.state}, so it can't be discarded")
    moment = now or _now()
    entry = vault_db.execute(
        "SELECT id FROM bin WHERE path = ? AND sha256 = ? ORDER BY id DESC",
        (message.path, message.sha256),
    ).fetchone()
    if entry is None or (vault.root / message.path).exists():
        entry_id = vault_bin.put(
            vault,
            vault_db,
            message.path,
            vault_bin.Reason.REMOVED,
            note={"outbox": message.id, "discarded": True},
            now=moment,
        ).id
    else:
        entry_id = entry[0]
    with transaction(vault_db):
        vault_db.execute(
            "UPDATE outbox SET state = 'discarded', bin_entry = ?, updated_at = ? WHERE id = ?",
            (entry_id, _seconds(moment), message_id),
        )
    logger.info("discarded outbox message %d to the vault bin", message_id)
    return outbox_message(vault_db, message_id)
