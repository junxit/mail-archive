"""Tests for the session protocol's errors and the helpers that every implementation shares."""

from datetime import UTC, datetime, timedelta, timezone

import pytest

from mail_archive.core.imap import (
    HEADER_FIELDS,
    ImapCommandError,
    ImapConnectionError,
    ImapError,
    decode_text,
    iter_header_fields,
    parse_date,
    parse_header_fields,
    unfold,
)


def test_errors_share_one_base_class() -> None:
    """Callers can catch every session error as ImapError."""
    assert issubclass(ImapConnectionError, ImapError)
    assert issubclass(ImapCommandError, ImapError)
    assert not issubclass(ImapCommandError, ImapConnectionError)


def test_header_fields_cover_threading_and_automated_mail() -> None:
    """References feeds threading; the other three tell automated mail apart."""
    assert HEADER_FIELDS == ("REFERENCES", "LIST-UNSUBSCRIBE", "PRECEDENCE", "AUTO-SUBMITTED")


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
