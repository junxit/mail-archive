"""Tests for the session protocol's errors and the helpers that every implementation shares."""

import random
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone

import pytest

from mail_archive.core.identity import normalize_message_id
from mail_archive.core.imap import (
    HEADER_FIELDS,
    ImapCommandError,
    ImapConnectionError,
    ImapError,
    decode_bytes,
    decode_text,
    first_message_id,
    iter_header_fields,
    message_id_fields,
    parse_date,
    parse_header_fields,
    unfold,
)
from mail_archive.core.vault import message_id_of
from tests.scripted_imap import cyrus_header_fields, dovecot_header_fields

#: How two servers pick the fields of ``BODY[HEADER.FIELDS (...)]``, as their sources read.
PICKERS = {"dovecot": dovecot_header_fields, "cyrus": cyrus_header_fields}

TAB, VT, FF, CR, NUL = (bytes([code]) for code in (9, 11, 12, 13, 0))


def test_errors_share_one_base_class() -> None:
    """Callers can catch every session error as ImapError."""
    assert issubclass(ImapConnectionError, ImapError)
    assert issubclass(ImapCommandError, ImapError)
    assert not issubclass(ImapCommandError, ImapConnectionError)


def test_header_fields_cover_threading_automated_mail_and_identity() -> None:
    """References feeds threading, three tell automated mail apart, and Message-ID identifies."""
    assert HEADER_FIELDS == (
        "REFERENCES",
        "LIST-UNSUBSCRIBE",
        "PRECEDENCE",
        "AUTO-SUBMITTED",
        "MESSAGE-ID",
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("", ""),
        ("  Lunch on Friday?  ", "Lunch on Friday?"),
        (b"Lunch on\r\n Friday?", "Lunch on Friday?"),
        (b"Lunch on\n\tFriday?", "Lunch on\tFriday?"),
        ("=?UTF-8?Q?Caf=C3=A9_menu?=", "Café menu"),
        ("=?utf-8?b?Q2Fmw6k=?= and more", "Café and more"),
        ("Hello =?utf-8?q?W=C3=B6rld?=", "Hello Wörld"),
        ("=?utf-8?q?split_?= =?utf-8?q?word?=", "split word"),
        ("=?iso-8859-1?q?r=E9sum=E9?=", "résumé"),
        ("=?utf-8*en?q?with_language?=", "with language"),
        ("=?x-unknown?q?abc?=", "abc"),
        ("=?utf-8?b?!!!?= tail", "tail"),
        ("not =?encoded", "not =?encoded"),
        ("Grüße".encode(), "Grüße"),
        ("Grüße".encode("latin-1"), "Grüße"),
        # Strictly, an encoded word needs white space before it; mailers often leave it out.
        ("Fran=?utf-8?q?=C3=A7ois?=", "François"),
    ],
)
def test_decode_text(value: bytes | str | None, expected: str | None) -> None:
    """Header text is unfolded, decoded from RFC 2047 and stripped, and decoding never fails."""
    assert decode_text(value) == expected


def test_decode_text_keeps_text_between_encoded_words() -> None:
    """Unencoded text, non-ASCII included, survives next to encoded words."""
    assert decode_text("Grüße =?utf-8?q?aus_K=C3=B6ln?=") == "Grüße aus Köln"
    assert decode_text("日本 =?utf-8?q?x?=") == "日本 x"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # Text outside encoded words stays as written: no escape sequence in it is decoded.
        ("=?utf-8?q?hi?= \\uZZ", "hi \\uZZ"),
        ("=?utf-8?q?hi?= \\u202e!", "hi \\u202e!"),
        # Charsets that would decode escapes, or can't replace what they can't read.
        ("=?unicode_escape?q?\\u202e?=", "\\u202e"),
        ("=?raw-unicode-escape?q?\\u202e?=", "\\u202e"),
        ("=?idna?q?xn--abc?=", "xn--abc"),
        ("=?undefined?q?abc?=", "abc"),
        # Charset names the codec registry can't even look up.
        (b"=?utf-8\x00?q?hi?=", "hi"),
        ("=?utf-8\ud800?q?hi?=", "hi"),
        # A word that can't be decoded is kept as written, and the others still decode.
        ("=?utf-8?b?A?= and =?utf-8?q?ok?=", "=?utf-8?b?A?= and ok"),
    ],
)
def test_decode_text_never_fails_or_decodes_escapes(value: str, expected: str) -> None:
    """Hostile header text can't raise, and can't turn into control characters."""
    assert decode_text(value) == expected


@pytest.mark.parametrize(
    ("data", "charset", "expected"),
    [
        (b"r\xe9sum\xe9", "iso-8859-1", "résumé"),
        (b"caf\xc3\xa9", "utf-8*en", "café"),
        (b"\xff\xfea\x00", "utf-16", "a"),
        # Unknown, not a text encoding, or special to Python: read as UTF-8.
        (b"caf\xc3\xa9", "x-unknown", "café"),
        (b"caf\xc3\xa9", "", "café"),
        (b"abc", "rot13", "abc"),
        (b"abc", "zlib", "abc"),
        (b"abc", "undefined", "abc"),
        (b"abc", "idna", "abc"),
        (b"\\u202e", "unicode-escape", "\\u202e"),
        (b"\\u202e", "raw_unicode_escape", "\\u202e"),
        (b"hi", "utf-8\x00", "hi"),
        (b"hi", "utf-8" + chr(0xE9), "hi"),
        # Undecodable bytes and unpaired surrogates become U+FFFD.
        (b"caf\xff", "utf-8", "caf" + chr(0xFFFD)),
        (b"+2AA-", "utf-7", chr(0xFFFD)),
    ],
)
def test_decode_bytes_never_fails_or_decodes_escapes(
    data: bytes, charset: str, expected: str
) -> None:
    """Bytes in any charset that mail can name decode as an encoded word in it would."""
    assert decode_bytes(data, charset) == expected


def test_decode_text_replaces_unpaired_surrogates() -> None:
    """A word that decodes to an unpaired surrogate gives U+FFFD, so the text can be stored.

    UTF-7 can encode a surrogate alone: ``+2AA-`` is U+D800, ``+3gA-`` U+DE00. Such a subject
    used to stop every sync of its account. A surrogate pair is one character, and stays one.
    Every character here is made from its code point, so none of them sits in this file.
    """
    replacement = chr(0xFFFD)
    assert decode_text(b"=?utf-7?Q?+2AA-?=") == replacement
    assert decode_text("=?utf-7?B?KzJBQS0=?=") == replacement
    assert decode_text("Invoice =?utf-7?Q?+3gA-?= 4471") == f"Invoice {replacement} 4471"
    assert decode_text("=?utf-7?Q?+2D3eAA-?=") == chr(0x1F600)
    assert decode_text("Hello " + chr(0xDC80)) == "Hello " + replacement
    decode_text(b"=?utf-7?Q?+2AA-?=").encode("utf-8")  # Encodable now.


# Pieces of hostile header text: encoded-word syntax, escapes, NULs, lone surrogates, and
# charsets that are unknown, not text encodings, or special to Python.
_PIECES = (
    "=?", "?=", "?q?", "?b?", "?Q?", "?B?", "\\", "\\u", "u202e", "\x00", "\ud800", "\udfff",
    "*", " ", "\t", "=", "_", "utf-8", "idna", "undefined", "unicode_escape", "utf-16", "utf-7",
    "x-unknown", "zlib", "rot13", "é", "日", "\x85", "QUJD", "=C3=A9", "=FF", "*en",
)  # fmt: skip


def test_decode_text_returns_text_for_any_input() -> None:
    """A few thousand random, mostly broken, encoded words: decode_text returns text for each.

    Text that can be encoded as UTF-8, so stored and printed: no unpaired surrogate gets through.
    """
    rng = random.Random(28)  # noqa: S311 - test data, not secrets
    for count in range(3_000):
        text = "".join(
            rng.choice(_PIECES)
            if rng.random() < 0.5
            else "=?"
            + "".join(rng.choice(_PIECES) for _ in range(rng.randint(0, 3)))
            + rng.choice(("?q?", "?b?", "?x?"))
            + "".join(rng.choice(_PIECES) for _ in range(rng.randint(0, 4)))
            + "?="
            for _ in range(rng.randint(1, 5))
        )
        value = text.encode("utf-8", "surrogatepass") if count % 3 == 0 else text
        decoded = decode_text(value)
        assert isinstance(decoded, str)
        decoded.encode("utf-8")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        (b"<a@example.com>\r\n <b@example.com>", "<a@example.com> <b@example.com>"),
        ("  <a@example.com>  ", "<a@example.com>"),
        (b"=?utf-8?q?left_alone?=", "=?utf-8?q?left_alone?="),
    ],
)
def test_unfold(value: bytes | str | None, expected: str | None) -> None:
    """Structured values are unfolded and stripped, and never decoded."""
    assert unfold(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (
            b"Thu, 24 Sep 2026 11:12:00 +0200",
            datetime(2026, 9, 24, 11, 12, tzinfo=timezone(timedelta(hours=2))),
        ),
        (
            "24 Sep 2026 11:12:00 -0530",
            datetime(2026, 9, 24, 11, 12, tzinfo=timezone(-timedelta(hours=5, minutes=30))),
        ),
        ("Thu, 24 Sep 2026 11:12:00 -0000", datetime(2026, 9, 24, 11, 12, tzinfo=UTC)),
        ("Thu, 24 Sep 2026 11:12:00", datetime(2026, 9, 24, 11, 12, tzinfo=UTC)),
        ("Thu, 24 Sep 2026 11:12:00 GMT", datetime(2026, 9, 24, 11, 12, tzinfo=UTC)),
        ("not a date", None),
        ("Thu, 31 Sep 2026 11:12:00 +0000", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_date(value: bytes | str | None, expected: datetime | None) -> None:
    """Dates get a time zone, UTC when they have none, and bad dates give None."""
    parsed = parse_date(value)
    assert parsed == expected
    if expected is not None:
        assert parsed is not None
        assert parsed.utcoffset() == expected.utcoffset()


def test_iter_header_fields_splits_a_header() -> None:
    """Fields come in order with lowercase names and their folding; the body is not read."""
    message = (
        b"Subject: Lunch\r\n on Friday\r\n"
        b"not a field\r\n"
        b"X-Empty:\r\n"
        b"FROM : ines@example.com\r\n"
        b"\r\n"
        b"Body-Line: not a header\r\n"
    )
    assert list(iter_header_fields(message)) == [
        ("subject", b" Lunch\r\n on Friday"),
        ("x-empty", b""),
        ("from", b" ines@example.com"),
    ]
    assert list(iter_header_fields(b"")) == []


def test_parse_header_fields_reads_a_header_fields_reply() -> None:
    """Values are unfolded, names lowercased, and the first of a repeated field wins."""
    block = (
        b"References: <a@example.com>\r\n\t<b@example.com>\r\n"
        b"Precedence: bulk\r\n"
        b"precedence: list\r\n"
        b"List-Unsubscribe: <mailto:leave@example.com>\r\n"
        b"\r\n"
    )
    assert parse_header_fields(block) == {
        "references": "<a@example.com>\t<b@example.com>",
        "precedence": "bulk",
        "list-unsubscribe": "<mailto:leave@example.com>",
    }
    assert parse_header_fields(b"\r\n") == {}


def test_message_id_fields_lists_every_message_id_field() -> None:
    """Each Message-ID field, unfolded, in order, an empty one included; the body is not read."""
    message = (
        b"message-id: <a@example.com>\r\n"
        b"Subject: Hi\r\n"
        b"Message-ID:\r\n <b@example.com>\r\n"
        b"Message-ID:\r\n"
        b"\r\n"
        b"Message-ID: <in-the-body@example.com>\r\n"
    )
    assert message_id_fields(message) == ["<a@example.com>", "<b@example.com>", ""]
    assert message_id_fields(b"Subject: Hi\r\n\r\n") == []
    assert message_id_fields(b"\r\n") == []


def test_message_id_fields_match_a_name_exactly_in_any_letter_case() -> None:
    """A field counts only when the bytes before its colon are Message-ID, in any letter case.

    Nothing is stripped: white space before the colon, or any other byte around the name, makes
    another field, as Cyrus reads it, though iter_header_fields() strips the white space.
    """
    header = (
        b"Message-ID : <spaced@example.com>\r\n"
        b"Message-ID\t: <tabbed@example.com>\r\n"
        b"MESSAGE-id: <mixed@example.com>\r\n"
        b"\r\n"
    )
    assert message_id_fields(header) == ["<mixed@example.com>"]
    assert [name for name, _ in iter_header_fields(header)] == ["message-id"] * 3


#: Message-ID fields written with something more before their colon, or before their name.
#: Dovecot returns those with spaces or tabs before the colon for HEADER.FIELDS (MESSAGE-ID),
#: and those with a NUL after the name, which ends a name for it; Cyrus returns none of them.
ODD_NAMES = {
    "space-before-colon": b"Message-ID ",
    "tab-before-colon": b"Message-ID" + TAB,
    "ff-before-colon": b"Message-ID" + FF,
    "cr-before-colon": b"Message-ID" + CR,
    "vt-before-name": VT + b"Message-ID",
    "nul-after-name": b"Message-ID" + NUL,
}


@pytest.mark.parametrize("pick", PICKERS.values(), ids=PICKERS.keys())
@pytest.mark.parametrize("name", ODD_NAMES.values(), ids=ODD_NAMES.keys())
@pytest.mark.parametrize("then_plain", [False, True], ids=["alone", "then-plain"])
def test_a_field_with_more_around_its_name_is_no_message_id_on_any_server(
    pick: Callable[[bytes, list[str]], bytes], name: bytes, then_plain: bool
) -> None:
    """The vault and a server's section agree that an odd field isn't the message's Message-ID.

    Read from what Dovecot or Cyrus returns for HEADER.FIELDS (MESSAGE-ID), the first Message-ID
    field is the one the vault reads from the message's bytes: none when the odd field is the
    only one, the plain one when one follows. A reader that stripped the name, as the vault's
    used to, would read the odd field from the bytes, which Cyrus never returns, and Dovecot
    returns only some of.
    """
    lines = [b"Subject: Hi", name + b": <odd@example.com>"]
    if then_plain:
        lines.append(b"Message-ID: <plain@example.com>")
    raw = b"".join(line + b"\r\n" for line in lines) + b"\r\nHello.\r\n"
    expected = "<plain@example.com>" if then_plain else None
    assert message_id_of(raw) == expected
    assert normalize_message_id(first_message_id(pick(raw, ["MESSAGE-ID"]))) == expected


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (b"Message-ID: <a@example.com>\r\nMessage-ID: <b@example.com>\r\n\r\n", "<a@example.com>"),
        (b"Message-ID:\r\n <folded@example.com>\r\n\r\n", "<folded@example.com>"),
        (b"Message-ID:\r\nMessage-ID: <b@example.com>\r\n\r\n", None),
        (b"Message-ID: \t\r\nMessage-ID: <b@example.com>\r\n\r\n", None),
        (b"Message-ID: <>\r\nMessage-ID: <b@example.com>\r\n\r\n", "<>"),
        (b"Subject: Hi\r\n\r\nMessage-ID: <in-the-body@example.com>\r\n", None),
        (b"\r\n", None),
        (b"Message-ID: <no-blank-line@example.com>", "<no-blank-line@example.com>"),
    ],
)
def test_first_message_id_takes_the_first_field_empty_or_not(
    header: bytes, expected: str | None
) -> None:
    """The first Message-ID field wins, unfolded but not normalized; an empty one means none.

    A second field never stands in for a first that is empty, as the vault reads it too. The
    body is never read.
    """
    assert first_message_id(header) == expected


# Pieces of headers that read their Message-ID fields in different ways: names in any letter
# case, or with white space, a form feed or a CR before the colon, or a vertical tab before the
# name; values empty, folded, bare, broken or 8-bit; other fields between them; and line endings
# of CRLF or LF alone.
_NAMES = (
    b"Message-ID",
    b"message-id",
    b"MESSAGE-ID",
    b"Message-Id ",
    b"Message-ID" + TAB,
    b"Message-ID" + FF,
    b"Message-ID" + CR,
    VT + b"Message-ID",
    b"Message-IDs",
    b"X-Message-ID",
)
_VALUES = (
    b"",
    b" ",
    b" <a@example.com>",
    b"<b@example.com>",
    b" <>",
    b" bare@example.com",
    b" <c@example.com> (a comment)",
    b"\r\n <folded@example.com>",
    b"\n\t<lf-folded@example.com>",
    b" <d@\r\n example.com>",
    " <é@example.com>".encode(),
    " <é@example.com>".encode("latin-1"),
)
_OTHERS = (b"Subject: Hi", b"References: <r@example.com>", b"not a field", b" stray continuation")


def test_first_message_id_reads_any_header_as_the_vault_does() -> None:
    """A few thousand random headers: each server's section gives the vault's Message-ID.

    The vault reads a message's Message-ID from its bytes (message_id_of()), and header rows
    read it from the HEADER.FIELDS (MESSAGE-ID) section the server returns. For each header,
    the first Message-ID field read from what Dovecot or Cyrus would return, normalized, is
    the vault's, and so is the one read from the message itself. The contract suite checks the
    same on Dovecot itself.
    """
    rng = random.Random(68)  # noqa: S311 - test data, not secrets
    for _ in range(3_000):
        ending = rng.choice((b"\r\n", b"\n"))
        lines = [
            rng.choice(_NAMES) + b":" + rng.choice(_VALUES)
            if rng.random() < 0.6
            else rng.choice(_OTHERS)
            for _ in range(rng.randint(0, 5))
        ]
        message = ending.join(lines) + ending + ending + b"Message-ID: <body@example.com>" + ending
        expected = message_id_of(message)
        assert normalize_message_id(first_message_id(message)) == expected, message
        for name, pick in PICKERS.items():
            section = pick(message, ["MESSAGE-ID"])
            assert normalize_message_id(first_message_id(section)) == expected, (name, message)
