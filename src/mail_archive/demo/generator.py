"""Deterministic synthetic mail for the tests, the benchmarks and the demo mailbox.

``generate()`` fills one account with realistic mail and yields it as plain data: the raw RFC 5322
bytes, with CRLF line endings, plus the folder that holds each message, its flags, its
INTERNALDATE and, on Gmail, its labels and ids. The same shape, seed, size and end date always
give the same messages, byte for byte and in the same order, in any process (decisions D12).

The mail spans about three years before ``end``. It has plain and HTML parts and attachments;
threads that run across folders, Sent included, with replies that quote their parents; and many
senders and domains. Every person and organization is invented. Every address and host is
reserved: example.com, example.org and their subdomains, the .test and .invalid TLDs (RFC 2606),
and the documentation IP ranges (RFC 5737, RFC 3849).

There are two account shapes (D12):

- ``AccountShape.GMAIL``, a personal Gmail-style account. Each message lives in All Mail, Trash
  or Spam, and its ``gm_labels`` place it in INBOX and the label folders, as Gmail's IMAP does.
- ``AccountShape.IMAP``, a work account on a plain IMAP server, with nested folders and ``.`` as
  the hierarchy delimiter.

Edge cases. Every mailbox holds each of these, at a seed-dependent place in the timeline. The
messages that exercise one are tagged with its name in ``GeneratedMessage.case``. They are in
INBOX (on Gmail, labeled ``\\Inbox``), except that ``auth-fail`` is filed as junk and the second
``duplicate-message-id`` message is archived. Ordinary mail shares some of the traits (encoded
words, list headers, passing ``Authentication-Results``); the tagged messages are the canonical
examples.

- ``encoded-headers``: RFC 2047 encoded words in the subject and display names, in UTF-8 (B and
  Q) and ISO-8859-1, with CJK and an emoji; a long subject folded over several words; and an
  RFC 2231 attachment name.
- ``missing-message-id``: no Message-ID header.
- ``duplicate-message-id``: two different messages that share one Message-ID.
- ``large-attachment``: a 10 MiB attachment.
- ``unknown-charset``: a body labeled ``unknown-8bit``, and a subject encoded word in a charset
  that no decoder knows.
- ``mislabeled-charset``: Windows-1252 bytes in a body labeled UTF-8.
- ``raw-8bit-headers``: raw Latin-1 bytes in the subject and the From name, and raw UTF-8 in a
  Cc name, with no encoded words.
- ``tracking-pixel``: a remote 1x1 image, a hidden remote image and an inline 1x1 GIF, beside an
  ordinary banner image.
- ``link-text-mismatch``: link text that names a different registrable domain from the link's
  target, beside links whose text and target agree. It pairs example.com with example.org,
  because .test names have no registrable domain under the Public Suffix List.
- ``punycode-link``: links to a punycode host and to a raw Unicode host that both mix Latin and
  Cyrillic, beside an all-Latin punycode host and a plain one.
- ``ip-literal-link``: links to IPv4, IPv6 and decimal IPv4 hosts, beside a named one.
- ``userinfo-link``: links with userinfo before the host.
- ``non-web-link``: ``javascript:``, ``data:``, ``file:``, ``ftp:`` and ``mailto:`` links.
- ``control-characters``: escape sequences (CSI, OSC) and C0 and C1 control characters in the
  subject, the From name and the body; and in the subject's encoded words, every bidirectional
  control (U+202A to U+202E and U+2066 to U+2069), among them an override that makes a file
  name display with its extension reversed.
- ``mailing-list``: a newsletter with List-Id, List-Unsubscribe, List-Unsubscribe-Post,
  List-Archive, ``Precedence: bulk``, and a Reply-To on its own domain.
- ``auto-submitted``: an out-of-office reply with ``Auto-Submitted: auto-replied``. Ordinary
  notifications carry ``Auto-Submitted: auto-generated``.
- ``auth-pass``: ``Authentication-Results`` from the account's provider in which SPF, DKIM and
  DMARC pass.
- ``auth-fail``: ``Authentication-Results`` in which all three fail, filed as junk.
- ``auth-forged``: a forged ``Authentication-Results`` that claims a pass, lower in the header
  stack than the provider's own failing one, with the provider's authserv-id.
- ``impersonation``: two From display names that impersonate. One holds a different address; the
  other is a frequent correspondent's name on an unknown address.
- ``reply-to-mismatch``: a Reply-To on a different registrable domain from the From address.
- ``deep-nesting``: a forwarded thread as an attached message that holds an attached message,
  and so on, 300 levels deep.

Deliberately broken (``BROKEN_CASES``). These five register defects with the stdlib ``email``
package under ``policy.default``, decode to replacement characters, fail to decode, or nest
their parts deeper than a reader should follow, on purpose. Every other message parses without
defects:

- ``raw-8bit-headers``: the From and Cc headers register ``UndecodableBytesDefect``, and the
  subject decodes to U+FFFD.
- ``unknown-charset``: ``get_content()`` raises ``LookupError``, and the subject decodes to
  U+FFFD.
- ``mislabeled-charset``: the body doesn't decode as the UTF-8 it claims to be.
- ``control-characters``: the From header registers ``NonPrintableDefect``.
- ``deep-nesting``: three times as deep as Dovecot parses a message, or the search index reads
  one (``mail_archive.core.search.MAX_PART_DEPTH``). Python's parser still reads it whole; one
  that recursed once a level, without a limit, would run out of stack not far below.

Typical usage example:

    from mail_archive.demo.generator import AccountShape, account_spec, generate

    folders = [folder.name for folder in account_spec(AccountShape.IMAP).folders]
    for message in generate(AccountShape.IMAP, seed=7, size=5_000):
        assert message.folder in folders
        print(message.folder, message.flags, message.internal_date, len(message.raw))

Attributes:
    EDGE_CASES: Each edge case's name, mapped to a one-line description.
    BROKEN_CASES: The edge cases whose messages are malformed on purpose.
    MIN_SIZE: The smallest size ``generate()`` accepts: one slot per edge-case message.
    DEFAULT_END: The default end of the timeline.
    LARGE_ATTACHMENT_SIZE: The size of the ``large-attachment`` file, in bytes.
    DEEP_NESTING: How many attached messages deep the ``deep-nesting`` message goes.
"""

import base64
import binascii
import bisect
import hashlib
import html
import itertools
import random
import re
import struct
import textwrap
import unicodedata
import zlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import cache
from types import MappingProxyType
from typing import NamedTuple
from urllib.parse import quote

from mail_archive.demo import _vocabulary as vocab

__all__ = [
    "BROKEN_CASES",
    "DEEP_NESTING",
    "DEFAULT_END",
    "EDGE_CASES",
    "LARGE_ATTACHMENT_SIZE",
    "MIN_SIZE",
    "AccountShape",
    "AccountSpec",
    "FolderSpec",
    "GeneratedMessage",
    "account_spec",
    "generate",
]


class AccountShape(StrEnum):
    """The two kinds of account the generator fills (decisions D12)."""

    GMAIL = "gmail"
    IMAP = "imap"


@dataclass(frozen=True, slots=True)
class FolderSpec:
    """A folder, as an IMAP LIST response describes it.

    Attributes:
        name: The folder's name, decoded from modified UTF-7.
        delimiter: The hierarchy delimiter.
        flags: Its LIST attributes: a SPECIAL-USE attribute (RFC 6154), or ``\\Noselect``.
    """

    name: str
    delimiter: str
    flags: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AccountSpec:
    """Who owns a generated account, and how its server is laid out.

    Attributes:
        shape: The account shape.
        owner_name: The owner's display name.
        owner_address: The owner's address: the "me" in ``from:me``.
        authserv_id: The authserv-id the owner's provider writes in ``Authentication-Results``.
        folders: Every folder on the server, in LIST order.
    """

    shape: AccountShape
    owner_name: str
    owner_address: str
    authserv_id: str
    folders: tuple[FolderSpec, ...]


@dataclass(frozen=True, slots=True)
class GeneratedMessage:
    """One message, as the server stores it.

    Attributes:
        raw: The RFC 5322 bytes, with CRLF line endings, as ``BODY.PEEK[]`` returns them.
        folder: The folder that holds the message. On Gmail it is All Mail, Trash or Spam.
        flags: The IMAP system flags, sorted.
        internal_date: When the server received the message (INTERNALDATE), in UTC.
        gm_msgid: ``X-GM-MSGID`` on Gmail, else None.
        gm_thrid: ``X-GM-THRID`` on Gmail, else None.
        gm_labels: ``X-GM-LABELS`` on Gmail, system labels first, else empty.
        case: The edge case this message exists to exercise, or None.
    """

    raw: bytes
    folder: str
    flags: tuple[str, ...]
    internal_date: datetime
    gm_msgid: int | None = None
    gm_thrid: int | None = None
    gm_labels: tuple[str, ...] = ()
    case: str | None = None


EDGE_CASES: Mapping[str, str] = MappingProxyType(
    {
        "encoded-headers": "RFC 2047 encoded words in the subject and names, RFC 2231 file name",
        "missing-message-id": "no Message-ID header",
        "duplicate-message-id": "two different messages share one Message-ID",
        "large-attachment": "a 10 MiB attachment",
        "unknown-charset": "a body and a subject in charsets no decoder knows",
        "mislabeled-charset": "Windows-1252 bytes in a body labeled UTF-8",
        "raw-8bit-headers": "raw 8-bit bytes in headers, with no encoded words",
        "tracking-pixel": "remote and inline 1x1 images, and a hidden image",
        "link-text-mismatch": "link text naming a different domain from the link's target",
        "punycode-link": "links to punycode and mixed-script hosts",
        "ip-literal-link": "links to IPv4, IPv6 and decimal IPv4 hosts",
        "userinfo-link": "links with userinfo before the host",
        "non-web-link": "javascript:, data:, file:, ftp: and mailto: links",
        "control-characters": (
            "escape sequences, control characters and bidirectional controls in headers and body"
        ),
        "mailing-list": "list headers and Precedence: bulk",
        "auto-submitted": "an out-of-office reply with Auto-Submitted: auto-replied",
        "auth-pass": "Authentication-Results in which SPF, DKIM and DMARC pass",
        "auth-fail": "Authentication-Results in which SPF, DKIM and DMARC fail",
        "auth-forged": "a forged passing Authentication-Results below the provider's failing one",
        "impersonation": "display names that impersonate another sender",
        "reply-to-mismatch": "a Reply-To on a different domain from From",
        "deep-nesting": "attached messages nested 300 levels deep",
    }
)

BROKEN_CASES = frozenset(
    {
        "raw-8bit-headers",
        "unknown-charset",
        "mislabeled-charset",
        "control-characters",
        "deep-nesting",
    }
)

#: How deep the ``deep-nesting`` message nests its attached messages.
DEEP_NESTING = 300

# Edge cases that need more than one message.
_EDGE_COPIES = {"duplicate-message-id": 2, "impersonation": 2}

MIN_SIZE = sum(_EDGE_COPIES.get(name, 1) for name in EDGE_CASES)

DEFAULT_END = datetime(2026, 10, 1, tzinfo=UTC)

LARGE_ATTACHMENT_SIZE = 10 * 2**20

_SPAN_DAYS = 1096  # about three years
_OWNER_TZ = -300  # the owner's UTC offset, in minutes
_FRESH = timedelta(days=10)  # younger mail is more often unread
_RECENT = timedelta(days=45)  # younger mail is more often still in INBOX
_YEAR = timedelta(days=365)  # older mail is more often moved to Archive

_ALL_MAIL = "[Gmail]/All Mail"
_GMAIL_TRASH = "[Gmail]/Trash"
_GMAIL_SPAM = "[Gmail]/Spam"
_REPLY_PREFIXES = ("Re: ", "RE: ")

_ACCOUNTS = {
    AccountShape.GMAIL: AccountSpec(
        shape=AccountShape.GMAIL,
        owner_name=vocab.OWNER_NAME,
        owner_address="robin.ashdown@example.com",
        authserv_id="mx.example.com",
        folders=(
            FolderSpec("INBOX", "/"),
            FolderSpec("Family", "/"),
            FolderSpec("Projects", "/"),
            FolderSpec("Projects/Garden", "/"),
            FolderSpec("Projects/Renovation", "/"),
            FolderSpec("Receipts", "/"),
            FolderSpec("Travel", "/"),
            FolderSpec("[Gmail]", "/", ("\\Noselect",)),
            FolderSpec(_ALL_MAIL, "/", ("\\All",)),
            FolderSpec("[Gmail]/Drafts", "/", ("\\Drafts",)),
            FolderSpec("[Gmail]/Important", "/", ("\\Important",)),
            FolderSpec("[Gmail]/Sent Mail", "/", ("\\Sent",)),
            FolderSpec(_GMAIL_SPAM, "/", ("\\Junk",)),
            FolderSpec("[Gmail]/Starred", "/", ("\\Flagged",)),
            FolderSpec(_GMAIL_TRASH, "/", ("\\Trash",)),
        ),
    ),
    AccountShape.IMAP: AccountSpec(
        shape=AccountShape.IMAP,
        owner_name=vocab.OWNER_NAME,
        owner_address="robin.ashdown@fennick.test",
        authserv_id="mx.fennick.test",
        folders=(
            FolderSpec("INBOX", "."),
            FolderSpec("Archive", ".", ("\\Archive",)),
            FolderSpec("Clients", "."),
            FolderSpec("Clients.Café Rosière", "."),
            FolderSpec("Clients.Harbor Lane", "."),
            FolderSpec("Drafts", ".", ("\\Drafts",)),
            FolderSpec("Junk", ".", ("\\Junk",)),
            FolderSpec("Projects", "."),
            FolderSpec("Projects.Lighthouse", "."),
            FolderSpec("Projects.Lighthouse.Specs", "."),
            FolderSpec("Projects.Orchard", "."),
            FolderSpec("Receipts", "."),
            FolderSpec("Sent", ".", ("\\Sent",)),
            FolderSpec("Trash", ".", ("\\Trash",)),
        ),
    ),
}


def account_spec(shape: AccountShape) -> AccountSpec:
    """Return the owner and the folder layout of an account shape.

    Args:
        shape: The account shape.

    Returns:
        The account's owner, provider and folders. They don't depend on the seed.
    """
    return _ACCOUNTS[AccountShape(shape)]


def generate(
    shape: AccountShape, *, seed: int, size: int, end: datetime = DEFAULT_END
) -> Iterator[GeneratedMessage]:
    """Generate one account's mail, oldest first.

    Every argument feeds the output: the same shape, seed, size and end always give the same
    messages, byte for byte and in the same order.

    Args:
        shape: The account shape.
        seed: Any integer.
        size: How many messages to yield, at least ``MIN_SIZE``.
        end: A timezone-aware time. Every INTERNALDATE falls in the three years before it.

    Returns:
        An iterator over ``size`` messages, in INTERNALDATE order.

    Raises:
        ValueError: If ``size`` is below ``MIN_SIZE``, or ``end`` is naive.
    """
    shape = AccountShape(shape)
    if size < MIN_SIZE:
        raise ValueError(f"size must be at least {MIN_SIZE}, one per edge-case message")
    if end.utcoffset() is None:
        raise ValueError("end must be timezone-aware")
    end = end.astimezone(UTC).replace(microsecond=0)
    return _Mailbox(shape, seed, size, end).messages()


# Weighted choices and template filling.


class _Weighted[T]:
    """A fixed set of values, each picked with a probability proportional to its weight."""

    __slots__ = ("_cumulative", "_values")

    def __init__(self, pairs: Sequence[tuple[T, int]]) -> None:
        self._values = tuple(value for value, _ in pairs)
        self._cumulative = tuple(itertools.accumulate(weight for _, weight in pairs))

    def pick(self, r: Callable[[], float]) -> T:
        return self._values[bisect.bisect(self._cumulative, r() * self._cumulative[-1])]


def _pick[T](values: Sequence[T], r: Callable[[], float]) -> T:
    return values[int(r() * len(values))]


def _skewed[T](values: Sequence[T], r: Callable[[], float]) -> T:
    """Pick a value, favoring the front: the first of 70 comes up about one time in eight.

    It squares by multiplying, not with ``**``: IEEE multiplication rounds the same everywhere,
    and the C library's ``pow()`` need not.
    """
    u = r()
    return values[int(len(values) * u * u)]


def _shuffle[T](items: list[T], r: Callable[[], float]) -> None:
    """Shuffle in place with Fisher-Yates, using only ``random()``, whose output is stable."""
    for i in range(len(items) - 1, 0, -1):
        j = int(r() * (i + 1))
        items[i], items[j] = items[j], items[i]


class _Fills(dict[str, str]):
    """Template fields, drawn from ``vocab.FILLERS`` as a template asks for them.

    With ``keep``, the first value drawn for a field is reused for every later use, so a
    subject and its body agree on a tracking code.
    """

    def __init__(self, r: Callable[[], float], *, keep: bool = False, **fixed: str) -> None:
        super().__init__(fixed)
        self._r = r
        self._keep = keep

    def __missing__(self, key: str) -> str:
        value = _pick(vocab.FILLERS[key], self._r)
        if self._keep:
            self[key] = value
        return value


def _fill(template: str, r: Callable[[], float]) -> str:
    return template.format_map(_Fills(r))


# Header encoding.

_Q_SAFE = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789")
_Q = tuple("_" if b == 0x20 else chr(b) if b in _Q_SAFE else f"={b:02X}" for b in range(256))
_ATOMS = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~ -]+")


def _encoded_words(text: str, room: int, *, q: bool = False, charset: str = "utf-8") -> str:
    """Encode text as RFC 2047 encoded words, folded so that no line passes 76 characters.

    Args:
        text: The text to encode.
        room: The characters left on the header's first line.
        q: Use the Q encoding rather than B.
        charset: The charset to encode the text in.

    Returns:
        The encoded words, separated by folding whitespace.
    """
    head = f"=?{charset}?{'q' if q else 'b'}?"
    overhead = len(head) + 2
    words: list[str] = []
    chunk: list[bytes] = []
    used = 0
    budget = room - overhead
    for char in text:
        data = char.encode(charset)
        cost = sum(len(_Q[b]) for b in data) if q else len(data)
        limit = budget if q else budget // 4 * 3
        if chunk and used + cost > limit:
            words.append(_encoded_word(head, b"".join(chunk), q))
            chunk, used = [], 0
            budget = 75 - overhead
        chunk.append(data)
        used += cost
    words.append(_encoded_word(head, b"".join(chunk), q))
    return "\r\n ".join(words)


def _encoded_word(head: str, data: bytes, q: bool) -> str:
    body = "".join(_Q[b] for b in data) if q else base64.b64encode(data).decode("ascii")
    return f"{head}{body}?="


def _fold(text: str, room: int) -> str:
    """Fold ASCII text at spaces so that lines stay within 78 characters where they can."""
    if len(text) <= room:
        return text
    lines: list[str] = []
    line = ""
    width = room
    for word in text.split(" "):
        if line and len(line) + 1 + len(word) > width:
            lines.append(line)
            line, width = word, 77
        else:
            line = f"{line} {word}" if line else word
    lines.append(line)
    return "\r\n ".join(lines)


def _unstructured(text: str, room: int, *, q: bool = False) -> str:
    """Return an unstructured header value: folded ASCII, or encoded words."""
    if text.isascii():
        return _fold(text, room)
    return _encoded_words(text, room, q=q)


def _mailbox(name: str, address: str, *, q: bool = True, charset: str = "utf-8") -> str:
    """Format a name and address as an RFC 5322 mailbox.

    Names that are plain atoms go as they are, other ASCII names are quoted, and non-ASCII names
    become encoded words.
    """
    if not name:
        return address
    if name.isascii():
        if _ATOMS.fullmatch(name):
            return f"{name} <{address}>"
        escaped = name.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}" <{address}>'
    # A mailbox may follow a header name of up to 10 characters ("Reply-To: ") on its first line.
    words = _encoded_words(name, 76 - 10, q=q, charset=charset)
    _, folded, last = words.rpartition("\r\n")
    width = len(last) + (0 if folded else 10)
    gap = " " if width + len(address) + 3 <= 76 else "\r\n "
    return f"{words}{gap}<{address}>"


def _address_list(header: str, mailboxes: Sequence[str]) -> str:
    line = ", ".join(mailboxes)
    if len(header) + 2 + len(line) <= 78 and "=?" not in line:
        return line
    return ",\r\n ".join(mailboxes)


_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _date(moment: datetime, tz: int, pad: bool = True) -> str:
    """Format a moment as an RFC 5322 date, at a UTC offset given in minutes."""
    local = moment + timedelta(minutes=tz)
    sign = "-" if tz < 0 else "+"
    hours, minutes = divmod(abs(tz), 60)
    day = f"{local.day:02d}" if pad else str(local.day)
    return (
        f"{_DAYS[local.weekday()]}, {day} {_MONTHS[local.month - 1]} {local.year} "
        f"{local.hour:02d}:{local.minute:02d}:{local.second:02d} {sign}{hours:02d}{minutes:02d}"
    )


def _spoken_date(moment: datetime, tz: int) -> str:
    """Format a moment the way a reply's attribution line does: "Tue, Sep 3, 2024 at 9:05 AM"."""
    local = moment + timedelta(minutes=tz)
    hour = local.hour % 12 or 12
    noon = "AM" if local.hour < 12 else "PM"
    return (
        f"{_DAYS[local.weekday()]}, {_MONTHS[local.month - 1]} {local.day}, {local.year} "
        f"at {hour}:{local.minute:02d} {noon}"
    )


# MIME entities: (Content-* header lines, body). Each part's body ends with CRLF.

type _Entity = tuple[bytes, bytes]


def _transfer_encode(data: bytes, cte: str) -> bytes:
    if cte == "quoted-printable":
        return binascii.b2a_qp(data, istext=True)
    if cte == "base64":
        return base64.encodebytes(data).replace(b"\n", b"\r\n")
    return data


def _leaf(content_type: str, data: bytes, cte: str, *extra: str) -> _Entity:
    lines = [f"Content-Type: {content_type}", f"Content-Transfer-Encoding: {cte}", *extra]
    return ("\r\n".join(lines) + "\r\n").encode("ascii"), _transfer_encode(data, cte)


def _multipart(subtype: str, boundary: str, parts: Sequence[_Entity]) -> _Entity:
    mark = b"--" + boundary.encode("ascii")
    body = b"".join(mark + b"\r\n" + head + b"\r\n" + data for head, data in parts)
    head = f'Content-Type: multipart/{subtype}; boundary="{boundary}"\r\n'.encode("ascii")
    return head, body + mark + b"--\r\n"


def _message(head: Sequence[str], entity: _Entity) -> bytes:
    """Join the top-level headers and the body. Headers must already be 7-bit."""
    return ("\r\n".join(head) + "\r\n").encode("ascii") + entity[0] + b"\r\n" + entity[1]


def _attachment(name: str, content_type: str, body: bytes) -> _Entity:
    head = (
        f'Content-Type: {content_type}; name="{name}"\r\n'
        f'Content-Disposition: attachment; filename="{name}"\r\n'
        "Content-Transfer-Encoding: base64\r\n"
    )
    return head.encode("ascii"), body


# Deterministic file contents. They come from SHAKE-256 and hand-built formats rather than a
# compressor, so they are identical on every platform.

_MAGIC = {
    "pdf": b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n",
    "jpeg": b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00",
    "zip": b"PK\x03\x04\x14\x00\x00\x00\x08\x00",
}

# The smallest transparent GIF: 1x1 pixels, two colors.
_PIXEL_GIF = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff"
    b"!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
)


def _base64_lines(data: bytes) -> bytes:
    return base64.encodebytes(data).replace(b"\n", b"\r\n")


@cache
def _file_body(kind: str, size: int) -> bytes:
    """Return the base64 body of a deterministic file of the given kind and size."""
    if kind == "csv":
        rows = (
            f"2025-{1 + i % 12:02d}-{1 + i % 28:02d},site-{i % 17},{i * 7919 % 1000}"
            for i in range(size)
        )
        data = ("date,site,reading\r\n" + "\r\n".join(rows) + "\r\n").encode("ascii")
    else:
        magic = _MAGIC[kind]
        data = magic + hashlib.shake_256(f"{kind}/{size}".encode()).digest(size - len(magic))
    return _base64_lines(data)


@cache
def _png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """Return a valid one-color PNG: a 1-bit palette image in stored deflate blocks."""
    raw = (b"\x00" + bytes((width + 7) // 8)) * height
    blocks = []
    for start in range(0, len(raw), 0xFFFF):
        block = raw[start : start + 0xFFFF]
        final = int(start + 0xFFFF >= len(raw))
        blocks.append(struct.pack("<BHH", final, len(block), len(block) ^ 0xFFFF) + block)
    stream = b"\x78\x01" + b"".join(blocks) + struct.pack(">I", zlib.adler32(raw))

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data)
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    header = struct.pack(">IIBBBBB", width, height, 1, 3, 0, 0, 0)
    return b"".join(
        (
            b"\x89PNG\r\n\x1a\n",
            chunk(b"IHDR", header),
            chunk(b"PLTE", bytes(rgb)),
            chunk(b"IDAT", stream),
            chunk(b"IEND", b""),
        )
    )


# Paragraph pools, built once per process from fixed seeds, so they don't vary with the seed.


class _Para(NamedTuple):
    text: str  # wrapped at 72 columns, with CRLF line breaks
    html: str  # escaped for HTML, on one line
    quoted: str  # the wrapped lines, each prefixed with "> "


@cache
def _pools() -> dict[str, tuple[_Para, ...]]:
    """Build 40 paragraphs per topic.

    Sentences are dealt from shuffled decks, so neighboring paragraphs rarely share one, and a
    message takes neighboring paragraphs.
    """
    pools = {}
    for name, topic in vocab.TOPICS.items():
        rng = random.Random(f"mail-archive pool {name}")  # noqa: S311 - test data, not secrets
        r = rng.random
        deck: list[str] = []
        paras = []
        for _ in range(40):
            count = 2 + int(r() * 3)
            chosen: list[str] = []
            while len(chosen) < count:
                if not deck:
                    deck = list(topic.sentences)
                    _shuffle(deck, r)
                sentence = deck.pop()
                if sentence not in chosen:
                    chosen.append(sentence)
            text = " ".join(_fill(sentence, r) for sentence in chosen)
            lines = textwrap.wrap(text, 72, break_on_hyphens=False)
            paras.append(
                _Para(
                    "\r\n".join(lines),
                    html.escape(text, quote=False),
                    "\r\n".join(f"> {line}" for line in lines),
                )
            )
        pools[name] = tuple(paras)
    return pools


_HTML_HEAD = '<!DOCTYPE html>\r\n<html>\r\n<head><meta charset="utf-8"></head>\r\n<body>\r\n'
_HTML_TAIL = "\r\n</body>\r\n</html>\r\n"
_QUOTE_STYLE = "margin:0 0 0 .8ex;border-left:1px solid #cccccc;padding-left:1ex"


def _ascii_fold(text: str) -> str:
    """Return the ASCII letters and digits of a Latin name: "Søren" gives "Soren"."""
    text = unicodedata.normalize("NFKD", text.translate(_FOLD))
    return "".join(char for char in text if char.isascii() and char.isalnum())


_FOLD = str.maketrans(
    {"ß": "ss", "ø": "o", "Ø": "O", "ł": "l", "Ł": "L", "æ": "ae", "đ": "d", "ı": "i", "œ": "oe"}
)


# The people and the plan.


class _Style(NamedTuple):
    """How one sender's mail client writes mail."""

    structure: str  # "plain", "alternative" or "html"
    cte: str  # how non-ASCII text is sent: "quoted-printable", "base64" or "8bit"
    ascii_charset: str  # the charset label on ASCII-only text
    q: bool  # Q-encode names and subjects, rather than B
    pad: bool  # "03 Sep" rather than "3 Sep" in the Date header
    reply_prefix: str


_OWNER_STYLE = _Style("alternative", "quoted-printable", "utf-8", True, False, "Re: ")


@dataclass(slots=True, eq=False)
class _Contact:
    full: str  # the person's name
    first: str  # what a greeting calls them
    address: str
    tz: int
    style: _Style
    mailbox: str  # the formatted From or To value
    signature: str | None = None

    @property
    def domain(self) -> str:
        return self.address.rpartition("@")[2]


class _TopicPlan(NamedTuple):
    name: str  # the vocab.TOPICS key
    group: str  # the contacts a conversation draws from
    folder: str | None = None  # where incoming mail is filed on IMAP, else INBOX
    label: str | None = None  # the Gmail user label
    extra: str | None = None  # a second group that joins group threads


@dataclass(slots=True, eq=False)
class _Conv:
    topic: _TopicPlan
    subject: str
    people: tuple[_Contact, ...]  # everyone but the owner
    target: int  # how many messages it runs to
    folder: str = "INBOX"
    thrid: int | None = None
    slots: list[_Slot] = field(default_factory=list)


@dataclass(slots=True, eq=False)
class _Slot:
    kind: str
    time: datetime
    gm_msgid: int | None = None
    gm_thrid: int | None = None
    case: str | None = None
    variant: int = 0
    sender: _Contact | None = None
    to: tuple[_Contact, ...] = ()
    cc: tuple[_Contact, ...] = ()
    conv: _Conv | None = None
    parent: _Slot | None = None
    refs: tuple[str, ...] = ()
    msgid: str | None = None
    reply: bool = False
    forward: bool = False
    folder: str = "INBOX"
    flags: list[str] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)
    paras: tuple[_Para, ...] = ()
    subject: str = ""


class _Profile(NamedTuple):
    kinds: _Weighted[str]
    topics: _Weighted[_TopicPlan]
    groups: dict[str, tuple[int, tuple[str, ...]]]  # name: (size, domains)
    primary: str  # the group the most frequent correspondent comes from
    newsletters: tuple[vocab.Newsletter, ...]
    notices: tuple[vocab.Notice, ...]
    shops: tuple[vocab.Shop, ...]
    files: tuple[vocab.File, ...]
    work: bool  # signatures, calendar invites and a work-style mix


_PROFILES = {
    AccountShape.GMAIL: _Profile(
        kinds=_Weighted(
            [("conv", 470), ("list", 220), ("notice", 140), ("receipt", 100), ("junk", 30),
             ("draft", 5)]
        ),
        topics=_Weighted(
            [
                (_TopicPlan("friends", "friends"), 32),
                (_TopicPlan("family", "family", label="Family"), 20),
                (_TopicPlan("travel", "friends", label="Travel"), 14),
                (_TopicPlan("club", "club"), 14),
                (_TopicPlan("garden", "garden", label="Projects/Garden"), 10),
                (_TopicPlan("renovation", "trades", label="Projects/Renovation"), 10),
            ]
        ),
        groups={
            "family": (7, vocab.PERSONAL_DOMAINS),
            "friends": (70, vocab.PERSONAL_DOMAINS),
            "club": (24, vocab.PERSONAL_DOMAINS),
            "garden": (12, vocab.PERSONAL_DOMAINS),
            "trades": (6, vocab.TRADE_DOMAINS),
        },
        primary="friends",
        newsletters=vocab.PERSONAL_NEWSLETTERS,
        notices=vocab.PERSONAL_NOTICES,
        shops=vocab.PERSONAL_SHOPS,
        files=vocab.PERSONAL_FILES,
        work=False,
    ),
    AccountShape.IMAP: _Profile(
        kinds=_Weighted(
            [("conv", 540), ("list", 90), ("notice", 250), ("receipt", 50), ("junk", 20),
             ("draft", 5)]
        ),
        topics=_Weighted(
            [
                (_TopicPlan("lighthouse", "colleagues", folder="Projects.Lighthouse"), 28),
                (_TopicPlan("orchard", "colleagues", folder="Projects.Orchard"), 18),
                (_TopicPlan("team", "colleagues"), 22),
                (_TopicPlan("harbor", "harbor", "Clients.Harbor Lane", extra="colleagues"), 12),
                (_TopicPlan("rosiere", "rosiere", "Clients.Café Rosière", extra="colleagues"), 10),
                (_TopicPlan("vendors", "vendors"), 10),
            ]
        ),
        groups={
            "colleagues": (80, ("fennick.test",)),
            "harbor": (8, ("harborlane.test",)),
            "rosiere": (6, ("cafe-rosiere.test",)),
            "vendors": (10, vocab.VENDOR_DOMAINS),
        },
        primary="colleagues",
        newsletters=vocab.WORK_NEWSLETTERS,
        notices=vocab.WORK_NOTICES,
        shops=vocab.WORK_SHOPS,
        files=vocab.WORK_FILES,
        work=True,
    ),
}  # fmt: skip

_PERSONAL_ZONES = (-300, -300, -300, -300, -300, -300, -360, -480, 0, 60, 120, 330, 540, 600)
_WORK_ZONES = (-300, -300, -300, -300, -300, -300, -300, -300, -480, 0, 60)
_HOURS = _Weighted(
    list(
        zip(
            range(24),
            (1, 1, 1, 1, 1, 1, 2, 4, 7, 10, 10, 9, 8, 9, 9, 8, 7, 6, 5, 5, 4, 3, 2, 1),
            strict=True,
        )
    )
)


def _thread_length(r: Callable[[], float]) -> int:
    """Draw how many messages a conversation runs to: mostly short, with a long tail."""
    u = r()
    if u < 0.42:
        return 1
    if u < 0.78:
        return 2 + int(r() * 3)
    if u < 0.95:
        return 5 + int(r() * 8)
    if u < 0.99:
        return 13 + int(r() * 18)
    return 31 + int(r() * 40)


def _references(parent: _Slot) -> tuple[str, ...]:
    """Return a reply's References: its parent's, then the parent, keeping the first and last 9."""
    refs = (*parent.refs, parent.msgid or "")
    return refs if len(refs) <= 10 else (refs[0], *refs[-9:])


def _label_key(label: str) -> tuple[bool, str]:
    return not label.startswith("\\"), label


class _Mailbox:
    """One generated account: the plan of every message, then the bytes of each in turn."""

    def __init__(self, shape: AccountShape, seed: int, size: int, end: datetime) -> None:
        self.account = _ACCOUNTS[shape]
        self.gmail = shape is AccountShape.GMAIL
        self.profile = _PROFILES[shape]
        # A string seed hashes all of its bits (Random.seed, version 2), so -1 and 1 differ.
        self.r = random.Random(f"mail-archive/{shape}/{seed}").random  # noqa: S311 - test data
        self.size = size
        self.end = end
        self.start = end - timedelta(days=_SPAN_DAYS)
        address = self.account.owner_address
        signature = (
            f"{vocab.OWNER_NAME}\r\nOperations Lead, Fennick Instruments\r\n+1 555 0100"
            if self.profile.work
            else None
        )
        self.me = _Contact(
            vocab.OWNER_NAME, "Robin", address, _OWNER_TZ, _OWNER_STYLE,
            _mailbox(vocab.OWNER_NAME, address), signature,
        )  # fmt: skip
        self.groups = self._people()
        self.open: list[_Conv] = []
        self.last_sent: _Slot | None = None
        self.last_gm = 0
        self.ips: dict[str, str] = {}
        self.duplicate_id: str | None = None

    def messages(self) -> Iterator[GeneratedMessage]:
        slots = self._plan()
        render = {
            "conv": self._render_letter,
            "draft": self._render_letter,
            "list": self._render_list,
            "notice": self._render_notice,
            "receipt": self._render_receipt,
            "junk": self._render_junk,
            "edge": self._render_edge,
        }
        for slot in slots:
            yield self._finish(slot, render[slot.kind](slot))

    def _finish(self, s: _Slot, raw: bytes) -> GeneratedMessage:
        flags = tuple(sorted(set(s.flags)))
        labels: tuple[str, ...] = ()
        if self.gmail:
            names = set(s.labels)
            if "\\Flagged" in flags:
                names.add("\\Starred")
            labels = tuple(sorted(names, key=_label_key))
        return GeneratedMessage(
            raw, s.folder, flags, s.time, s.gm_msgid, s.gm_thrid, labels, s.case
        )

    # People.

    def _people(self) -> dict[str, tuple[_Contact, ...]]:
        names: set[str] = set()
        addresses = {self.me.address}
        groups = {}
        for group, (count, domains) in self.profile.groups.items():
            groups[group] = tuple(
                self._person(group, i, domains, names, addresses) for i in range(count)
            )
        return groups

    def _person(
        self, group: str, index: int, domains: tuple[str, ...], names: set[str], addresses: set[str]
    ) -> _Contact:
        r = self.r
        while True:
            if r() < 0.08:
                full, local = _pick(vocab.OTHER_SCRIPT_NAMES, r)
                first, last = full.split(" ")[0], ""
            else:
                first = _pick(vocab.FIRST_NAMES, r)
                last = "Ashdown" if group == "family" and index < 4 else _pick(vocab.LAST_NAMES, r)
                full = f"{first} {last}"
                given, family = _ascii_fold(first).lower(), _ascii_fold(last).lower()
                u = r()
                if u < 0.6:
                    local = f"{given}.{family}"
                elif u < 0.7:
                    local = f"{given}{family}"
                elif u < 0.85:
                    local = f"{given[0]}.{family}"
                elif u < 0.95:
                    local = f"{given}_{family}"
                else:
                    local = given
            if full not in names:
                break
        names.add(full)
        domain = _pick(domains, r)
        address = f"{local}@{domain}"
        n = 2
        while address in addresses:
            address = f"{local}{n}@{domain}"
            n += 1
        addresses.add(address)
        style = _Style(
            "alternative" if (u := r()) < 0.62 else "plain" if u < 0.95 else "html",
            "quoted-printable" if (v := r()) < 0.65 else "base64" if v < 0.9 else "8bit",
            "utf-8" if r() < 0.7 else "us-ascii",
            r() < 0.5,
            r() < 0.5,
            "RE: " if r() < 0.12 else "Re: ",
        )
        display = full
        # The most frequent correspondent always shows their full name: the impersonation
        # edge case borrows it.
        if last and not (group == self.profile.primary and index == 0):
            u = r()
            if u < 0.05:
                display = ""
            elif u < 0.1 and self.profile.work:
                display = f"{last}, {first}"
            elif u < 0.15:
                display = f"{first} {chr(65 + int(r() * 26))}. {last}"
        signature = None
        if self.profile.work and r() < 0.7:
            company = vocab.COMPANIES.get(domain, "")
            title = _pick(vocab.TITLES, r)
            signature = f"{full}\r\n{title}, {company}\r\n+1 555 01{int(r() * 100):02d}"
        elif not self.profile.work and r() < 0.08:
            signature = "Sent from my phone"
        zones = _WORK_ZONES if self.profile.work else _PERSONAL_ZONES
        return _Contact(
            full, first, address, _pick(zones, r), style,
            _mailbox(display, address, q=style.q), signature,
        )  # fmt: skip

    # The plan: every message's time, place, flags and relations, decided in time order.

    def _plan(self) -> list[_Slot]:
        r = self.r
        edges = self._edge_positions()
        planners = {
            "conv": self._plan_conv,
            "list": self._plan_bulk,
            "notice": self._plan_bulk,
            "receipt": self._plan_bulk,
            "junk": self._plan_junk,
            "draft": self._plan_draft,
        }
        slots = []
        for index, offset in enumerate(self._timeline()):
            moment = self.start + timedelta(seconds=offset)
            edge = edges.get(index)
            if edge is not None:
                slots.append(self._plan_edge(moment, *edge))
            else:
                kind = self.profile.kinds.pick(r)
                slots.append(planners[kind](kind, moment))
        return slots

    def _timeline(self) -> list[int]:
        """Return each message's offset from the start in seconds, sorted.

        Weekends are quieter, and most mail arrives in the owner's working day.
        """
        r = self.r
        span = _SPAN_DAYS * 86400
        weekday = self.start.weekday()
        offsets = []
        for _ in range(self.size):
            day = int(r() * _SPAN_DAYS)
            if (weekday + day) % 7 >= 5 and r() < 0.55:
                day = int(r() * _SPAN_DAYS)
            hour = _HOURS.pick(r)
            offsets.append((day * 86400 + hour * 3600 + int(r() * 3600) - _OWNER_TZ * 60) % span)
        offsets.sort()
        return offsets

    def _edge_positions(self) -> dict[int, tuple[str, int]]:
        """Spread the edge-case messages over the timeline, one per equal share of it."""
        r = self.r
        cases: list[tuple[str, int]] = [
            (name, k) for name in EDGE_CASES for k in range(_EDGE_COPIES.get(name, 1))
        ]
        _shuffle(cases, r)
        positions = {}
        for i, case in enumerate(cases):
            low, high = i * self.size // len(cases), (i + 1) * self.size // len(cases)
            positions[low + int(r() * (high - low))] = case
        return positions

    def _slot(self, kind: str, moment: datetime) -> _Slot:
        s = _Slot(kind, moment)
        if self.gmail:
            ms = int(moment.timestamp()) * 1000 + int(self.r() * 1000)
            self.last_gm = max(self.last_gm + 1, (ms << 20) | int(self.r() * 0x100000))
            s.gm_msgid = s.gm_thrid = self.last_gm
        return s

    def _msgid(self, moment: datetime, domain: str) -> str:
        return f"{int(moment.timestamp()):x}.{int(self.r() * 2**52):013x}@{domain}"

    def _plan_conv(self, kind: str, moment: datetime) -> _Slot:
        r = self.r
        if self.open and r() < 0.7:
            u = r()  # cubed, to favor the conversations most recently active
            conv = self.open.pop(len(self.open) - 1 - int(len(self.open) * u * u * u))
            slots = conv.slots
            parent = slots[-2] if len(slots) > 2 and r() < 0.12 else slots[-1]
            s = self._reply(moment, conv, parent)
            slots.append(s)
            if len(slots) < conv.target:
                self.open.append(conv)
        else:
            conv = self._new_conv()
            s = self._first(moment, conv)
            conv.slots.append(s)
            if conv.target > 1:
                self.open.append(conv)
                if len(self.open) > 60:
                    del self.open[0]
        self._place_conv(s, moment)
        return s

    def _new_conv(self) -> _Conv:
        r = self.r
        topic = self.profile.topics.pick(r)
        group = self.groups[topic.group]
        people = [_skewed(group, r)]
        if r() < 0.3:
            for _ in range(1 + int(r() * 3)):
                person = _skewed(
                    self.groups[topic.extra] if topic.extra and r() < 0.5 else group, r
                )
                if person not in people:
                    people.append(person)
        subject = _fill(_pick(vocab.TOPICS[topic.name].subjects, r), r)
        conv = _Conv(topic, subject, tuple(people), _thread_length(r))
        if topic.folder and r() < 0.8:
            conv.folder = topic.folder
            if topic.name == "lighthouse" and r() < 0.25:
                conv.folder = "Projects.Lighthouse.Specs"
        return conv

    def _first(self, moment: datetime, conv: _Conv) -> _Slot:
        r = self.r
        s = self._slot("conv", moment)
        s.conv = conv
        primary, *rest = conv.people
        if r() < 0.3:
            s.sender, s.to, s.cc = self.me, (primary,), tuple(rest)
            if r() < 0.12:
                s.forward = True
                conv.subject = f"Fwd: {conv.subject}"
        else:
            s.sender, s.to, s.cc = primary, (self.me,), tuple(rest)
            if r() < 0.06:
                # A reply into a thread that began before this mailbox has any of it.
                s.refs = (self._msgid(moment - timedelta(days=2), primary.domain),)
                s.reply = True
        s.msgid = self._msgid(moment, s.sender.domain)
        conv.thrid = s.gm_msgid
        return s

    def _reply(self, moment: datetime, conv: _Conv, parent: _Slot) -> _Slot:
        r = self.r
        me = self.me
        s = self._slot("conv", moment)
        s.conv, s.parent, s.reply = conv, parent, True
        others = conv.people
        if parent.sender is me:
            pick = 0 if len(others) == 1 or r() < 0.6 else 1 + int(r() * (len(others) - 1))
            s.sender, s.to = others[pick], (me,)
            s.cc = tuple(p for p in others if p is not s.sender)
        elif r() < 0.55:
            s.sender, s.to = me, (parent.sender,)
            s.cc = tuple(p for p in others if p is not parent.sender)
            if "\\Answered" not in parent.flags:
                parent.flags.append("\\Answered")
        else:
            choices = [p for p in others if p is not parent.sender] or [parent.sender]
            s.sender, s.to = _pick(choices, r), (me,)
            s.cc = tuple(p for p in others if p is not s.sender)
        s.refs = _references(parent)
        s.msgid = self._msgid(moment, s.sender.domain)
        s.gm_thrid = conv.thrid
        return s

    def _place_conv(self, s: _Slot, moment: datetime) -> None:
        r = self.r
        age = self.end - moment
        outgoing = s.sender is self.me
        if outgoing or r() >= (0.35 if age < _FRESH else 0.02):
            s.flags.append("\\Seen")
        if r() < (0.01 if outgoing else 0.04):
            s.flags.append("\\Flagged")
        label = s.conv.topic.label if s.conv else None
        if self.gmail:
            s.folder = _ALL_MAIL
            if outgoing:
                s.labels.append("\\Sent")
            else:
                if age < _RECENT or r() < 0.3:
                    s.labels.append("\\Inbox")
                if r() < 0.35:
                    s.labels.append("\\Important")
            if label:
                s.labels.append(label)
        elif outgoing:
            s.folder = "Sent"
        else:
            s.folder = s.conv.folder if s.conv else "INBOX"
            if s.folder == "INBOX" and age > _YEAR and r() < 0.6:
                s.folder = "Archive"
        self._maybe_trash(s)
        if outgoing:
            self.last_sent = s

    def _maybe_trash(self, s: _Slot) -> None:
        if self.r() < 0.02:
            if self.gmail:
                s.folder = _GMAIL_TRASH
                s.labels = [label for label in s.labels if label not in ("\\Inbox", "\\Important")]
            else:
                s.folder = "Trash"

    def _plan_bulk(self, kind: str, moment: datetime) -> _Slot:
        r = self.r
        s = self._slot(kind, moment)
        age = self.end - moment
        if r() >= {"list": 0.4, "notice": 0.15, "receipt": 0.1}[kind]:
            s.flags.append("\\Seen")
        if r() < (0.03 if kind == "receipt" else 0.01):
            s.flags.append("\\Flagged")
        if self.gmail:
            s.folder = _ALL_MAIL
            if age < timedelta(days=30) or r() < (0.2 if kind == "list" else 0.3):
                s.labels.append("\\Inbox")
            if kind == "receipt":
                s.labels.append("Receipts")
        elif kind == "receipt" and r() < 0.7:
            s.folder = "Receipts"
        elif age > _YEAR and r() < 0.5:
            s.folder = "Archive"
        self._maybe_trash(s)
        return s

    def _plan_junk(self, kind: str, moment: datetime) -> _Slot:
        s = self._slot(kind, moment)
        if self.r() >= 0.85:
            s.flags.append("\\Seen")
        s.folder = _GMAIL_SPAM if self.gmail else "Junk"
        return s

    def _plan_draft(self, kind: str, moment: datetime) -> _Slot:
        r = self.r
        me = self.me
        s = self._slot(kind, moment)
        s.sender = me
        s.flags += ["\\Draft", "\\Seen"]
        if self.open and r() < 0.5:
            conv = _pick(self.open, r)
            parent = conv.slots[-1]
            s.conv, s.parent, s.reply = conv, parent, True
            s.to = (parent.sender,) if parent.sender is not me else (conv.people[0],)
            s.refs = _references(parent)
            s.gm_thrid = conv.thrid
        else:
            s.conv = self._new_conv()
            s.to = (s.conv.people[0],)
        s.msgid = self._msgid(moment, me.domain)
        if self.gmail:
            s.folder = _ALL_MAIL
            s.labels.append("\\Draft")
        else:
            s.folder = "Drafts"
        return s

    def _plan_edge(self, moment: datetime, case: str, variant: int) -> _Slot:
        r = self.r
        s = self._slot("edge", moment)
        s.case, s.variant = case, variant
        if r() < 0.5:
            s.flags.append("\\Seen")
        archived = case == "duplicate-message-id" and variant == 1
        if case == "auth-fail":
            s.folder = _GMAIL_SPAM if self.gmail else "Junk"
        elif self.gmail:
            s.folder = _ALL_MAIL
            if not archived:
                s.labels.append("\\Inbox")
        elif archived:
            s.folder = "Archive"
        if case == "duplicate-message-id":
            if self.duplicate_id is None:
                self.duplicate_id = self._msgid(moment, "mailer.hollowbeck.test")
            s.msgid = self.duplicate_id
        if case == "auto-submitted" and self.last_sent is not None:
            s.parent = self.last_sent
            s.refs = _references(self.last_sent)
            s.gm_thrid = self.last_sent.gm_thrid
        return s

    # Shared rendering.

    def _paras(self, topic: str, count: int) -> tuple[_Para, ...]:
        pool = _pools()[topic]
        start = int(self.r() * len(pool))
        return tuple(pool[(start + i) % len(pool)] for i in range(count))

    def _month(self, s: _Slot, back: int = 0) -> str:
        """Name the month of a message, or the month ``back`` months before it."""
        return vocab.FILLERS["month"][(s.time.month - 1 - back) % 12]

    def _ip(self, domain: str) -> str:
        ip = self.ips.get(domain)
        if ip is None:
            n = len(self.ips)
            ip = f"{('192.0.2', '198.51.100', '203.0.113')[n // 250 % 3]}.{n % 250 + 2}"
            self.ips[domain] = ip
        return ip

    def _trace(
        self, moment: datetime, domain: str, *, spf: str = "pass", dkim: str = "pass",
        dmarc: str = "pass", relay: tuple[str, str] | None = None,
    ) -> list[str]:  # fmt: skip
        """Return the Received and Authentication-Results headers the provider adds."""
        mx = self.account.authserv_id
        host, ip = relay or (f"mail.{domain}", self._ip(domain))
        sid = f"{int(self.r() * 2**48):012x}"
        return [
            f"Received: from {host} ({host} [{ip}])\r\n\tby {mx} with ESMTPS id {sid}\r\n"
            f"\tfor <{self.account.owner_address}>; {_date(moment, 0)}",
            f"Authentication-Results: {mx};\r\n\tdkim={dkim} header.d={domain};\r\n"
            f"\tspf={spf} smtp.mailfrom={domain};\r\n\tdmarc={dmarc} header.from={domain}",
        ]

    def _boundary(self, s: _Slot, part: str) -> str:
        return f"=_{s.time:%Y%m%d%H%M%S}_{part}_{int(self.r() * 2**32):08x}"

    def _text(self, subtype: str, text: str, style: _Style) -> _Entity:
        """Return a text part, encoded the way the sender's client would."""
        charset = "utf-8"
        cte = style.cte
        if text.isascii():
            charset, cte = style.ascii_charset, "7bit"
        if subtype == "html" and cte in {"7bit", "8bit"}:
            cte = "quoted-printable"  # HTML paragraphs are long lines
        return _leaf(f'text/{subtype}; charset="{charset}"', text.encode(), cte)

    def _body(
        self, s: _Slot, style: _Style, text: str, markup: str, files: Sequence[_Entity] = ()
    ) -> _Entity:
        if style.structure == "plain":
            main = self._text("plain", text, style)
        elif style.structure == "html":
            main = self._text("html", markup, style)
        else:
            parts = [self._text("plain", text, style), self._text("html", markup, style)]
            main = _multipart("alternative", self._boundary(s, "alt"), parts)
        if files:
            return _multipart("mixed", self._boundary(s, "mix"), [main, *files])
        return main

    def _file(self, s: _Slot) -> _Entity:
        spec = _pick(self.profile.files, self.r)
        content_type = spec.content_type
        if spec.kind == "csv":
            content_type += '; charset="us-ascii"'
        return _attachment(_fill(spec.name, self.r), content_type, _file_body(spec.kind, spec.size))

    # Conversations and drafts.

    def _render_letter(self, s: _Slot) -> bytes:
        r = self.r
        me = self.me
        sender = s.sender or me
        conv = s.conv  # every letter belongs to a conversation
        draft = s.kind == "draft"
        subject = conv.subject
        if s.reply and not subject.startswith(_REPLY_PREFIXES):
            subject = sender.style.reply_prefix + subject
        s.subject = subject
        delay = 0 if sender is me else 5 + int(r() * 400)
        head = [] if sender is me else self._trace(s.time, sender.domain)
        head += [
            f"Date: {_date(s.time - timedelta(seconds=delay), sender.tz, sender.style.pad)}",
            f"From: {sender.mailbox}",
            f"To: {_address_list('To', [p.mailbox for p in s.to])}",
        ]
        if s.cc:
            head.append(f"Cc: {_address_list('Cc', [p.mailbox for p in s.cc])}")
        head += [
            f"Subject: {_unstructured(subject, 67, q=sender.style.q)}",
            f"Message-ID: <{s.msgid}>",
        ]
        if s.refs:
            head.append(f"In-Reply-To: <{s.refs[-1]}>")
            head.append("References: " + "\r\n ".join(f"<{ref}>" for ref in s.refs))
        head.append("MIME-Version: 1.0")
        s.paras = self._paras(conv.topic.name, 1 if draft else 1 + int(r() * 2.6))
        text, markup = self._compose(s, sender, draft)
        files = [self._file(s)] if not draft and r() < 0.05 else []
        return _message(head, self._body(s, sender.style, text, markup, files))

    def _compose(self, s: _Slot, sender: _Contact, draft: bool) -> tuple[str, str]:
        """Write a letter's plain text and HTML: greeting, paragraphs, sign-off and quote."""
        r = self.r
        esc = html.escape
        if len(s.to) + len(s.cc) > 1 and r() < 0.6:
            greeting = _pick(vocab.GROUP_GREETINGS, r)
        else:
            greeting = _pick(vocab.GREETINGS, r).format(first=s.to[0].first)
        text = [greeting, ""]
        markup = [f"<p>{esc(greeting)}</p>"]
        for para in s.paras:
            text += [para.text, ""]
            markup.append(f"<p>{para.html}</p>")
        if s.forward:
            original = _pick(self.groups[s.conv.topic.group], r) if s.conv else self.me
            when = s.time - timedelta(days=1 + int(r() * 9))
            forwarded = self._paras(s.conv.topic.name if s.conv else "friends", 1)[0]
            block = [
                "---------- Forwarded message ---------",
                f"From: {original.full} <{original.address}>",
                f"Date: {_spoken_date(when, original.tz)}",
                f"Subject: {s.subject.removeprefix('Fwd: ')}",
                f"To: {self.me.full} <{self.me.address}>",
            ]
            text += [*block, "", forwarded.text, ""]
            markup.append("<p>" + "<br>".join(esc(line) for line in block) + "</p>")
            markup.append(f"<p>{forwarded.html}</p>")
        if not draft:
            signoff = _pick(vocab.SIGNOFFS, r)
            text += [signoff, sender.first]
            markup.append(f"<p>{esc(signoff)}<br>{esc(sender.first)}</p>")
            if sender.signature:
                text += ["", "-- ", sender.signature]
                lines = "<br>".join(esc(line) for line in sender.signature.split("\r\n"))
                markup.append(f'<p style="color:#666666">-- <br>{lines}</p>')
        parent = s.parent
        if parent is not None and parent.paras and parent.sender is not None:
            who = parent.sender
            line = f"On {_spoken_date(parent.time, sender.tz)}, {who.full} <{who.address}> wrote:"
            quoted = parent.paras[:2]
            text += ["", line, "\r\n>\r\n".join(para.quoted for para in quoted)]
            markup.append(f"<p>{esc(line)}</p>")
            inner = "".join(f"<p>{para.html}</p>" for para in quoted)
            markup.append(f'<blockquote style="{_QUOTE_STYLE}">{inner}</blockquote>')
        return "\r\n".join(text) + "\r\n", _HTML_HEAD + "\r\n".join(markup) + _HTML_TAIL

    # Automated mail.

    def _render_list(self, s: _Slot) -> bytes:
        r = self.r
        letter = _pick(self.profile.newsletters, r)
        domain = letter.address.rpartition("@")[2]
        slug = re.sub(r"[^a-z0-9]+", "-", letter.name.lower()).strip("-")
        token = f"{int(r() * 2**40):010x}"
        issue = 10 + int(r() * 300)
        site = f"www.{domain}"
        unsubscribe = f"https://{site}/unsubscribe?u={token}"
        headline = _pick(letter.headlines, r).format_map(_Fills(r, month=self._month(s)))
        s.msgid = self._msgid(s.time, domain)
        head = self._trace(s.time, domain)
        head += [
            f"Date: {_date(s.time - timedelta(seconds=30 + int(r() * 600)), 0)}",
            f"From: {_mailbox(letter.name, letter.address)}",
            f"To: {self.me.mailbox}",
            f"Subject: {_unstructured(headline, 67)}",
            f"Message-ID: <{s.msgid}>",
            f"List-Id: {letter.name} <{slug}.{domain}>",
            f"List-Unsubscribe: <{unsubscribe}>,\r\n"
            f" <mailto:unsubscribe@{domain}?subject=unsubscribe>",
            "List-Unsubscribe-Post: List-Unsubscribe=One-Click",
            "Precedence: bulk",
            "MIME-Version: 1.0",
        ]
        paras = self._paras(letter.topic, 2 + int(r() * 2))
        issue_url = f"https://{site}/issues/{issue}"
        text = "\r\n".join(
            [
                letter.name,
                headline,
                "",
                *itertools.chain.from_iterable((para.text, "") for para in paras),
                f"Read the full issue: {issue_url}",
                "",
                f"You are receiving this because you subscribed to {letter.name}.",
                f"Unsubscribe: {unsubscribe}",
                "",
            ]
        )
        logo_cid = f"logo.{token}@{domain}"
        inline = r() < 0.35
        source = f"cid:{logo_cid}" if inline else f"https://img.{domain}/logo.png"
        logo = f'<img src="{source}" width="120" height="40" alt="{letter.name}">'
        markup = (
            _HTML_HEAD
            + "\r\n".join(
                [
                    '<table role="presentation" width="600" cellpadding="16" cellspacing="0">',
                    f"<tr><td>{logo}</td></tr>",
                    f'<tr><td><img src="https://img.{domain}/banner/{issue}.png" width="600" '
                    f'height="160" alt="{html.escape(headline)}"></td></tr>',
                    f"<tr><td><h1>{html.escape(headline)}</h1>",
                    *(f"<p>{para.html}</p>" for para in paras),
                    f'<p><a href="{issue_url}">Read the full issue</a></p></td></tr>',
                    '<tr><td style="font-size:12px;color:#777777">',
                    f"You are receiving this because you subscribed to {letter.name}.<br>",
                    f'<a href="{unsubscribe}">Unsubscribe</a> &middot; '
                    f'<a href="https://{site}/preferences">Preferences</a></td></tr>',
                    "</table>",
                ]
            )
            + _HTML_TAIL
        )
        plain = self._text("plain", text, _OWNER_STYLE)
        rich = self._text("html", markup, _OWNER_STYLE)
        if inline:
            image = _leaf(
                "image/png", _png(120, 40, (52, 101, 164)), "base64",
                f"Content-ID: <{logo_cid}>", 'Content-Disposition: inline; filename="logo.png"',
            )  # fmt: skip
            rich = _multipart("related", self._boundary(s, "rel"), [rich, image])
        return _message(head, _multipart("alternative", self._boundary(s, "alt"), [plain, rich]))

    def _render_notice(self, s: _Slot) -> bytes:
        r = self.r
        if self.profile.work and r() < 0.25:
            return self._render_invite(s)
        notice = _pick(self.profile.notices, r)
        domain = notice.address.rpartition("@")[2]
        fills = _Fills(r, keep=True, month=self._month(s, back=1))
        subject = notice.subject.format_map(fills)
        lines = notice.body.format_map(fills).split("\n")
        s.msgid = self._msgid(s.time, domain)
        head = self._trace(s.time, domain) + [
            f"Date: {_date(s.time - timedelta(seconds=5 + int(r() * 60)), 0)}",
            f"From: {_mailbox(notice.name, notice.address)}",
            f"To: {self.me.mailbox}",
            f"Subject: {_unstructured(subject, 67)}",
            f"Message-ID: <{s.msgid}>",
            "Auto-Submitted: auto-generated",
            "MIME-Version: 1.0",
        ]
        text = "\r\n".join(lines) + "\r\n"
        if r() < 0.5:
            return _message(head, self._text("plain", text, _OWNER_STYLE))
        cells = [
            re.sub(r"(https://\S+)", r'<a href="\1">\1</a>', html.escape(line)) for line in lines
        ]
        markup = _HTML_HEAD + "\r\n".join(f"<p>{cell}</p>" for cell in cells) + _HTML_TAIL
        return _message(head, self._body(s, _OWNER_STYLE, text, markup))

    def _render_invite(self, s: _Slot) -> bytes:
        r = self.r
        organizer = _pick(self.groups["colleagues"], r)
        title = _fill(_pick(vocab.INVITE_TITLES, r), r)
        # A weekday between 9:00 and 14:00 in the owner's time zone (UTC-5).
        start = (s.time + timedelta(days=1 + int(r() * 9))).replace(minute=0, second=0)
        start = start.replace(hour=14 + int(r() * 6))
        if start.weekday() >= 5:
            start += timedelta(days=7 - start.weekday())
        finish = start + timedelta(minutes=30 * (1 + int(r() * 3)))
        when = _spoken_date(start, organizer.tz)
        subject = f"Invitation: {title} on {when}"
        uid = f"{int(r() * 2**52):013x}@fennick.test"
        s.msgid = self._msgid(s.time, organizer.domain)
        head = self._trace(s.time, organizer.domain) + [
            f"Date: {_date(s.time - timedelta(seconds=20), organizer.tz, organizer.style.pad)}",
            f"From: {organizer.mailbox}",
            f"To: {self.me.mailbox}",
            f"Subject: {_unstructured(subject, 67, q=organizer.style.q)}",
            f"Message-ID: <{s.msgid}>",
            "MIME-Version: 1.0",
        ]
        text = f"{organizer.full} invited you to {title}.\r\n\r\nWhen: {when}\r\n"
        stamp = f"{s.time:%Y%m%dT%H%M%SZ}"
        ics = "\r\n".join(
            [
                "BEGIN:VCALENDAR",
                "PRODID:-//mail-archive demo//EN",
                "VERSION:2.0",
                "METHOD:REQUEST",
                "BEGIN:VEVENT",
                f"UID:{uid}",
                f"DTSTAMP:{stamp}",
                f"DTSTART:{start:%Y%m%dT%H%M%SZ}",
                f"DTEND:{finish:%Y%m%dT%H%M%SZ}",
                f"SUMMARY:{title}",
                f"ORGANIZER:mailto:{organizer.address}",
                f"ATTENDEE;RSVP=TRUE:mailto:{self.me.address}",
                "END:VEVENT",
                "END:VCALENDAR",
                "",
            ]
        )
        cte = "7bit" if ics.isascii() else "quoted-printable"
        calendar = _leaf('text/calendar; charset="utf-8"; method=REQUEST', ics.encode(), cte)
        parts = [self._text("plain", text, organizer.style), calendar]
        return _message(head, _multipart("alternative", self._boundary(s, "cal"), parts))

    def _render_receipt(self, s: _Slot) -> bytes:
        r = self.r
        shop = _pick(self.profile.shops, r)
        domain = shop.address.rpartition("@")[2]
        order = str(1000 + int(r() * 9000))
        subject = _pick(vocab.RECEIPT_SUBJECTS, r).format(shop=shop.name, order=order)
        lines = [f"Thanks for your order, {self.me.first}.", "", f"Order #{order}", ""]
        total = 0
        for _ in range(1 + int(r() * 3)):
            quantity, cents = 1 + int(r() * 3), 199 + int(r() * 4800)
            total += quantity * cents
            item = _pick(shop.items, r)
            lines.append(f"{quantity} × {item}  {shop.currency}{cents // 100}.{cents % 100:02d}")
        lines += ["", f"Total: {shop.currency}{total // 100}.{total % 100:02d}", ""]
        lines.append(f"Questions? Visit https://www.{domain}/help")
        text = "\r\n".join(lines) + "\r\n"
        s.msgid = self._msgid(s.time, domain)
        head = self._trace(s.time, domain) + [
            f"Date: {_date(s.time - timedelta(seconds=5 + int(r() * 60)), 0)}",
            f"From: {_mailbox(shop.name, shop.address)}",
            f"To: {self.me.mailbox}",
            f"Subject: {_unstructured(subject, 67)}",
            f"Message-ID: <{s.msgid}>",
            "MIME-Version: 1.0",
        ]
        markup = (
            _HTML_HEAD
            + "\r\n".join(f"<p>{html.escape(line)}</p>" for line in lines if line)
            + _HTML_TAIL
        )
        files = []
        if r() < 0.25:
            invoice = _file_body("pdf", 15_000)
            files.append(_attachment(f"invoice-{order}.pdf", "application/pdf", invoice))
        return _message(head, self._body(s, _OWNER_STYLE, text, markup, files))

    def _render_junk(self, s: _Slot) -> bytes:
        r = self.r
        name, address, subject = _pick(vocab.JUNK, r)
        domain = address.rpartition("@")[2]
        code = f"{int(r() * 2**32):08x}"
        s.msgid = self._msgid(s.time, domain)
        head = self._trace(s.time, domain, spf="fail", dkim="none", dmarc="fail") + [
            f"Date: {_date(s.time - timedelta(seconds=5), 0)}",
            f"From: {_mailbox(name, address)}",
            f"To: {self.me.mailbox}",
            f"Subject: {subject}",
            f"Message-ID: <{s.msgid}>",
            "MIME-Version: 1.0",
        ]
        markup = (
            f"{_HTML_HEAD}<p>Dear customer,</p>\r\n<p>{html.escape(subject)}.</p>\r\n"
            f'<p><a href="https://claim.{domain}/{code}">Claim it now</a></p>{_HTML_TAIL}'
        )
        return _message(head, self._text("html", markup, _OWNER_STYLE))

    # Edge cases.

    def _render_edge(self, s: _Slot) -> bytes:
        builders: dict[str, Callable[[_Slot], bytes]] = {
            "encoded-headers": self._edge_encoded_headers,
            "missing-message-id": self._edge_missing_message_id,
            "duplicate-message-id": self._edge_duplicate_message_id,
            "large-attachment": self._edge_large_attachment,
            "unknown-charset": self._edge_unknown_charset,
            "mislabeled-charset": self._edge_mislabeled_charset,
            "raw-8bit-headers": self._edge_raw_8bit_headers,
            "tracking-pixel": self._edge_tracking_pixel,
            "link-text-mismatch": self._edge_links,
            "punycode-link": self._edge_links,
            "ip-literal-link": self._edge_links,
            "userinfo-link": self._edge_links,
            "non-web-link": self._edge_links,
            "control-characters": self._edge_control_characters,
            "mailing-list": self._edge_mailing_list,
            "auto-submitted": self._edge_auto_submitted,
            "auth-pass": self._edge_auth,
            "auth-fail": self._edge_auth,
            "auth-forged": self._edge_auth,
            "impersonation": self._edge_impersonation,
            "reply-to-mismatch": self._edge_reply_to_mismatch,
            "deep-nesting": self._edge_deep_nesting,
        }
        return builders[s.case or ""](s)

    def _edge_deep_nesting(self, s: _Slot) -> bytes:
        head = self._edge_head(
            s, "Matryoshka Lists <loops@matryoshka.test>", "matryoshka.test",
            "Fwd: the thread that never ends",
        )  # fmt: skip
        text = "Here is the whole thread, as it reached me, attached.\r\n"
        inner = (
            b'Subject: The last word\r\nContent-Type: text/plain; charset="utf-8"\r\n\r\n'
            b"And that is where the thread ends.\r\n"
        )
        for _ in range(DEEP_NESTING):
            inner = b"Subject: Fwd: the thread\r\nContent-Type: message/rfc822\r\n\r\n" + inner
        thread = (b"Content-Type: message/rfc822\r\nContent-Disposition: attachment\r\n", inner)
        return _message(
            head, _multipart("mixed", self._boundary(s, "mix"), [self._edge_text(s, text), thread])
        )

    def _edge_head(
        self, s: _Slot, sender: str, domain: str, subject: str, *extra: str,
        trace: Sequence[str] | None = None, to: str | None = None,
    ) -> list[str]:  # fmt: skip
        """Return an edge case's headers: trace, envelope, then any extra headers."""
        if s.msgid is None and s.case != "missing-message-id":
            s.msgid = self._msgid(s.time, domain)
        head = list(self._trace(s.time, domain) if trace is None else trace)
        head += [
            f"Date: {_date(s.time - timedelta(seconds=90), 60)}",
            f"From: {sender}",
            f"To: {to or self.me.mailbox}",
            f"Subject: {subject}",
        ]
        if s.msgid is not None:
            head.append(f"Message-ID: <{s.msgid}>")
        head += [*extra, "MIME-Version: 1.0"]
        return head

    def _edge_text(self, s: _Slot, text: str, markup: str | None = None) -> _Entity:
        """Return a plain part, or plain and HTML alternatives, in UTF-8 quoted-printable."""
        plain = _leaf('text/plain; charset="utf-8"', text.encode(), "quoted-printable")
        if markup is None:
            return plain
        rich = _leaf('text/html; charset="utf-8"', markup.encode(), "quoted-printable")
        return _multipart("alternative", self._boundary(s, "alt"), [plain, rich])

    def _edge_encoded_headers(self, s: _Slot) -> bytes:
        to = ",\r\n ".join(
            [self.me.mailbox, _mailbox("王小明", "wang.xiaoming@example.org", q=False)]
        )
        cc = _mailbox("Renée Lefèvre", "renee.lefevre@example.com", charset="iso-8859-1")
        subject = (
            "Réunion à Zürich 🎉 crème brûlée, jalapeños et café pour la soirée brisket, "
            "partie 2 sur 3"
        )
        head = self._edge_head(
            s, _mailbox("Zoë Faßbender", "zoe.fassbender@example.org"), "example.org",
            _encoded_words(subject, 67), f"Cc: {cc}", to=to,
        )  # fmt: skip
        text = (
            "Salut Robin,\r\n\r\nVoici le résumé pour la réunion à Zürich : crème brûlée,\r\n"
            "jalapeños, café et un brisket fumé pendant 12 heures. 🎉\r\n\r\nÀ bientôt,\r\nZoë\r\n"
        )
        markup = (
            f"{_HTML_HEAD}<p>{html.escape(text).replace(chr(13) + chr(10), '<br>')}</p>{_HTML_TAIL}"
        )
        name = quote("Résumé – Zoë Faßbender.pdf", safe="")
        attachment = (
            (
                f"Content-Type: application/pdf;\r\n name*=utf-8''{name}\r\n"
                f"Content-Disposition: attachment;\r\n filename*=utf-8''{name}\r\n"
                "Content-Transfer-Encoding: base64\r\n"
            ).encode("ascii"),
            _file_body("pdf", 12_000),
        )
        body = _multipart(
            "mixed", self._boundary(s, "mix"), [self._edge_text(s, text, markup), attachment]
        )
        return _message(head, body)

    def _edge_missing_message_id(self, s: _Slot) -> bytes:
        head = self._edge_head(
            s, "Hearthwise Thermostat <reports@hearthwise.test>", "hearthwise.test",
            "Weekly heating summary",
        )  # fmt: skip
        text = (
            "Your home used 14% less heating than last week.\r\n"
            "Average indoor temperature: 68°F\r\n"
        )
        return _message(head, self._edge_text(s, text))

    def _edge_duplicate_message_id(self, s: _Slot) -> bytes:
        subject, line = (
            ("Your order has shipped", "Order 5521 left our warehouse today.")
            if s.variant == 0
            else ("Your order was delivered", "Order 5521 was delivered at 2:14 PM.")
        )
        head = self._edge_head(
            s, "Hollowbeck Outfitters <shop@hollowbeck.test>", "hollowbeck.test", subject
        )
        return _message(head, self._edge_text(s, f"{line}\r\n\r\nThanks for shopping with us.\r\n"))

    def _edge_large_attachment(self, s: _Slot) -> bytes:
        head = self._edge_head(
            s, _mailbox("Mátyás Varga", "matyas.varga@example.org"), "example.org",
            "Survey scans from Tuesday",
        )  # fmt: skip
        text = (
            "Hi Robin,\r\n\r\nAll the scans from Tuesday's survey are in the attached archive.\r\n"
            "It's about 10 MB, sorry about the size.\r\n\r\nMátyás\r\n"
        )
        archive = _attachment(
            "survey-scans.zip", "application/zip", _file_body("zip", LARGE_ATTACHMENT_SIZE)
        )
        return _message(
            head, _multipart("mixed", self._boundary(s, "mix"), [self._edge_text(s, text), archive])
        )

    def _edge_unknown_charset(self, s: _Slot) -> bytes:
        head = self._edge_head(
            s, "Old Quay Theater <listings@oldquay.test>", "oldquay.test",
            "=?x-unknown?q?December_listings_=96_caf=E9_nights?=",
        )  # fmt: skip
        body = (
            "December at the Old Quay Theater – café nights every Friday.\r\n\r\n"
            "Fri 5: The Lantern Keeper\r\nFri 12: Night Ferry to Brightwater\r\n"
        ).encode("cp1252")
        return _message(head, _leaf('text/plain; charset="unknown-8bit"', body, "8bit"))

    def _edge_mislabeled_charset(self, s: _Slot) -> bytes:
        head = self._edge_head(
            s, "Delphine Moreau <delphine.moreau@example.org>", "example.org", "Notes from Thursday"
        )
        body = (
            "Hi Robin,\r\n\r\nHere are my notes, “as promised” – the café budget is €450.\r\n\r\n"
            "Delphine\r\n"
        ).encode("cp1252")
        return _message(head, _leaf('text/plain; charset="utf-8"', body, "8bit"))

    def _edge_raw_8bit_headers(self, s: _Slot) -> bytes:
        s.msgid = self._msgid(s.time, "example.com")
        lines = [
            *(line.encode("ascii") for line in self._trace(s.time, "example.com")),
            f"Date: {_date(s.time - timedelta(seconds=90), 60)}".encode("ascii"),
            "From: Hélène Marchetti <helene.marchetti@example.com>".encode("latin-1"),
            f"To: {self.me.mailbox}".encode("ascii"),
            "Cc: Søren Brønstad <soren.bronstad@example.org>".encode(),
            "Subject: Réunion vendredi : café et croissants".encode("latin-1"),
            f"Message-ID: <{s.msgid}>".encode("ascii"),
            b"MIME-Version: 1.0",
        ]
        text = "Bonjour Robin,\r\n\r\nOn se retrouve vendredi à 9 h au café.\r\n\r\nHélène\r\n"
        part_head, part_body = _leaf(
            'text/plain; charset="iso-8859-1"', text.encode("latin-1"), "quoted-printable"
        )
        return b"\r\n".join(lines) + b"\r\n" + part_head + b"\r\n" + part_body

    def _edge_tracking_pixel(self, s: _Slot) -> bytes:
        token = f"{int(self.r() * 2**40):010x}"
        cid = f"pixel.{token}@brightline.test"
        head = self._edge_head(
            s, "Brightline Offers <offers@brightline.test>", "brightline.test",
            "Your picks for this month are here",
            "List-Unsubscribe: <https://www.brightline.test/unsubscribe>", "Precedence: bulk",
        )  # fmt: skip
        text = "This month's picks: https://www.brightline.test/picks\r\n"
        markup = (
            f"{_HTML_HEAD}"
            '<p><img src="https://img.brightline.test/banner.png" width="600" height="240" '
            'alt="This month\'s picks"></p>\r\n'
            '<p><a href="https://www.brightline.test/picks">See this month\'s picks</a></p>\r\n'
            f'<img src="https://pixel.brightline.test/open/{token}.gif" width="1" height="1" '
            'alt="">\r\n'
            f'<img src="https://t.example.org/o.gif?u={token}" style="display:none" alt="">\r\n'
            f'<img src="cid:{cid}" width="1" height="1" alt="">'
            f"{_HTML_TAIL}"
        )
        pixel = _leaf(
            "image/gif", _PIXEL_GIF, "base64", f"Content-ID: <{cid}>",
            'Content-Disposition: inline; filename="p.gif"',
        )  # fmt: skip
        rich = _leaf('text/html; charset="utf-8"', markup.encode(), "quoted-printable")
        related = _multipart("related", self._boundary(s, "rel"), [rich, pixel])
        plain = _leaf('text/plain; charset="utf-8"', text.encode(), "7bit")
        return _message(head, _multipart("alternative", self._boundary(s, "alt"), [plain, related]))

    def _edge_links(self, s: _Slot) -> bytes:
        sender, domain, subject, links = _LINK_CASES[s.case or ""]
        head = self._edge_head(s, sender, domain, subject)
        text = "\r\n".join(f"{label} <{href}>" for href, label in links) + "\r\n"
        anchors = "\r\n".join(
            f'<p><a href="{html.escape(href)}">{html.escape(label)}</a></p>'
            for href, label in links
        )
        return _message(head, self._edge_text(s, text, f"{_HTML_HEAD}{anchors}{_HTML_TAIL}"))

    def _edge_control_characters(self, s: _Slot) -> bytes:
        # The name hides an OSC 8 hyperlink in encoded words. The subject carries raw ESC and
        # BEL, then every bidirectional control, in encoded words, since headers stay 7-bit.
        name = "IT Support \x1b]8;;https://203.0.113.9/\x1b\\Help Desk\x1b]8;;\x1b\\"
        # From their code points, so none sits in this file: LRE, RLE, PDF, LRO and RLO, then
        # LRI, RLI, FSI and PDI. Each embedding, override and isolate ends with its pop, and the
        # right-to-left override makes "invoicefdp.exe" display as "invoiceexe.pdf".
        lre, rle, pdf, lro, rlo = map(chr, range(0x202A, 0x202F))
        lri, rli, fsi, pdi = map(chr, range(0x2066, 0x206A))
        reordered = (
            f"for {lre}your{pdf} {rle}account{pdf}: {lro}open{pdf} {lri}the{pdi} {rli}reset{pdi} "
            f"{fsi}form{pdi} invoice{rlo}fdp.exe{pdf}"
        )
        subject = (
            "Password reset \x1b[2J\x1b[Hrequired\x07 \x1b[31mnow\x1b[0m\r\n "
            + _encoded_words(reordered, 75, q=True)
        )
        head = self._edge_head(
            s, f"{_encoded_words(name, 64, q=True)}\r\n <helpdesk@example.org>", "example.org",
            subject,
        )  # fmt: skip
        # Written as quoted-printable by hand: an encoder would pass the lone CR through raw.
        body = (
            b"A color change: =1B[31mred text=1B[0m\r\n"
            b"A C1 control sequence introducer: =C2=9B2J\r\n"
            b"Backspaces that hide text: suspended=08=08=08=08=08=08=08=08=08active\r\n"
            b"A carriage return that overwrites: all is well=0DYour account is locked\r\n"
            b"A NUL byte: before=00after\r\n"
            b"A DEL character: =7F\r\n"
            b"A window title change: =1B]0;Totally legit=07\r\n"
            b"A form feed: =0C\r\n"
        )
        part = (
            b'Content-Type: text/plain; charset="utf-8"\r\n'
            b"Content-Transfer-Encoding: quoted-printable\r\n"
        )
        return _message(head, (part, body))

    def _edge_mailing_list(self, s: _Slot) -> bytes:
        token = f"{int(self.r() * 2**40):010x}"
        month = vocab.FILLERS["month"][s.time.month - 1]
        head = self._edge_head(
            s, "Garden Notes <notes@lists.example.org>", "lists.example.org",
            f"Garden Notes: what to plant in {month}",
            "Reply-To: Garden Notes editors <editors@lists.example.org>",
            "List-Id: Garden Notes <garden-notes.lists.example.org>",
            f"List-Unsubscribe: <https://lists.example.org/unsubscribe/garden-notes?u={token}>,"
            "\r\n <mailto:garden-notes-unsubscribe@lists.example.org>",
            "List-Unsubscribe-Post: List-Unsubscribe=One-Click",
            "List-Archive: <https://lists.example.org/archive/garden-notes>",
            "List-Post: NO",
            "Precedence: bulk",
        )  # fmt: skip
        paras = self._paras("garden", 2)
        text = "\r\n\r\n".join(para.text for para in paras) + "\r\n"
        markup = _HTML_HEAD + "\r\n".join(f"<p>{para.html}</p>" for para in paras) + _HTML_TAIL
        return _message(head, self._edge_text(s, text, markup))

    def _edge_auto_submitted(self, s: _Slot) -> bytes:
        parent = s.parent
        if parent is not None and parent.to:
            person = parent.to[0]
            subject = f"Automatic reply: {parent.subject}"
        else:
            person = _pick(self.groups[self.profile.primary], self.r)
            subject = "Automatic reply: Catching up"
        extra = ["Auto-Submitted: auto-replied"]
        if s.refs:
            extra += [f"In-Reply-To: <{s.refs[-1]}>", f"References: <{s.refs[-1]}>"]
        head = self._edge_head(
            s, person.mailbox, person.domain, _unstructured(subject, 67, q=person.style.q), *extra
        )
        text = (
            "Thanks for your message. I'm out of the office until Monday with limited access\r\n"
            "to email. For anything urgent, please call the front desk.\r\n"
        )
        return _message(head, self._edge_text(s, text))

    def _edge_auth(self, s: _Slot) -> bytes:
        mx = self.account.authserv_id
        sender = "Account Alerts <alerts@example.com>"
        if s.case == "auth-pass":
            trace = self._trace(s.time, "example.com")
            subject = "Your monthly account summary"
        elif s.case == "auth-fail":
            trace = self._trace(
                s.time, "example.com", spf="fail", dkim="fail", dmarc="fail",
                relay=("mx.sendbulk.invalid", "203.0.113.66"),
            )  # fmt: skip
            subject = "Urgent: verify your account"
        else:
            trace = self._trace(
                s.time, "example.com", spf="fail", dkim="none", dmarc="fail",
                relay=("relay.mailer.invalid", "203.0.113.77"),
            )  # fmt: skip
            # Added by the sender before the message reached the provider, so it sits lower in
            # the stack. It copies the provider's authserv-id and claims a pass.
            trace += [
                "Received: from localhost (localhost [127.0.0.1])\r\n\tby relay.mailer.invalid; "
                f"{_date(s.time - timedelta(seconds=30), 0)}",
                f"Authentication-Results: {mx};\r\n\tdkim=pass header.d=example.com;\r\n"
                "\tspf=pass smtp.mailfrom=example.com;\r\n\tdmarc=pass header.from=example.com",
            ]
            subject = "Security notice for your account"
        head = self._edge_head(s, sender, "example.com", subject, trace=trace)
        text = "Your account summary is ready: https://www.example.com/account\r\n"
        return _message(head, self._edge_text(s, text))

    def _edge_impersonation(self, s: _Slot) -> bytes:
        if s.variant == 0:
            sender = '"alerts@example.com" <alerts@account-alerts.invalid>'
            domain, subject = "account-alerts.invalid", "Your account is on hold"
            text = "Your account is on hold until you confirm your details.\r\n"
        else:
            # The most frequent correspondent's name, on an address they have never used.
            known = self.groups[self.profile.primary][0]
            local = _ascii_fold(known.full.replace(" ", ".")).lower() or "friend"
            domain = "personal-mail.invalid"
            sender = _mailbox(known.full, f"{local}@{domain}")
            subject = "Quick favor"
            text = (
                "Are you at your desk? I need you to buy gift cards for a client today.\r\n"
                "Reply as soon as you can.\r\n"
            )
        return _message(self._edge_head(s, sender, domain, subject), self._edge_text(s, text))

    def _edge_reply_to_mismatch(self, s: _Slot) -> bytes:
        head = self._edge_head(
            s, "Order Desk <orders@shop.example.com>", "shop.example.com", "Refund for order 4471",
            "Reply-To: Refunds Team <refunds@example.org>",
        )  # fmt: skip
        text = "Your refund for order 4471 is waiting. Reply to this email to claim it.\r\n"
        return _message(head, self._edge_text(s, text))


# The link edge cases: sender, domain, subject, and (href, link text) pairs.
_LINK_CASES = {
    "link-text-mismatch": (
        "Account Services <service@example.com>", "example.com",
        "Action needed: confirm your billing details",
        (
            ("https://billing.example.org/confirm?id=7731", "https://www.example.com/billing"),
            ("https://www.example.com.example.org/sign-in", "www.example.com"),
            ("https://help.example.com/billing", "help.example.com"),
            ("https://www.example.com/privacy", "Privacy policy"),
        ),
    ),
    "punycode-link": (
        "Bramblewick Support <support@bramblewick.test>", "bramblewick.test",
        "Please sign in to keep your account",
        (
            # "brаmblewick" with a Cyrillic а (U+0430), in punycode and as raw Unicode.
            ("https://xn--brmblewick-0qi.test/sign-in", "https://bramblewick.test/sign-in"),
            ("https://brаmblewick.test/account", "bramblewick.test/account"),
            # "café.test": punycode, but all Latin.
            ("https://xn--caf-dma.test/menu", "café.test/menu"),
            ("https://bramblewick.test/help", "bramblewick.test/help"),
        ),
    ),
    "ip-literal-link": (
        "Delivery Desk <desk@example.org>", "example.org", "Your delivery could not be completed",
        (
            ("http://192.0.2.44/track/7731", "Track your delivery"),
            ("https://[2001:db8::7]/login", "Sign in to reschedule"),
            ("http://3221226028/notice", "View the notice"),  # 192.0.2.44 as one decimal number
            ("https://www.example.org/track/7731", "www.example.org/track/7731"),
        ),
    ),
    "userinfo-link": (
        "IT Help Desk <helpdesk@example.com>", "example.com", "Mailbox storage almost full",
        (
            ("https://www.example.com@198.51.100.23/upgrade", "https://www.example.com/upgrade"),
            ("https://support:temp-pass@help.example.org/ticket/88", "help.example.org/ticket/88"),
            ("https://www.example.com/upgrade", "www.example.com/upgrade"),
        ),
    ),
    "non-web-link": (
        "Shared Documents <share@example.org>", "example.org", "A document was shared with you",
        (
            ("javascript:alert(document.domain)", "Open the document"),
            ("data:text/html;base64,PGgxPlNpZ24gaW48L2gxPg==", "Preview"),
            ("file:///Users/Shared/invoice.pdf", "invoice.pdf"),
            ("ftp://files.example.org/pub/invoice.pdf", "Download over FTP"),
            ("mailto:share@example.org", "share@example.org"),
        ),
    ),
}  # fmt: skip
