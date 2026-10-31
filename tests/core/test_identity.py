"""Message identity and address normalization: the one place every other module uses."""

import random

import pytest

from mail_archive.core.identity import message_identity, normalize_address, normalize_message_id


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("<lunch-friday@example.com>", "<lunch-friday@example.com>"),
        ("  <lunch-friday@example.com>  ", "<lunch-friday@example.com>"),
        ("<lunch-friday@example.com> (added by a gateway)", "<lunch-friday@example.com>"),
        ("(comment) <lunch-friday@example.com>", "<lunch-friday@example.com>"),
        ("<lunch-\r\n friday@example.com>", "<lunch-friday@example.com>"),
        ("< lunch-friday@example.com >", "<lunch-friday@example.com>"),
        ("<a@example.com> <b@example.com>", "<a@example.com>"),
        ("<<a@example.com>>", "<a@example.com>"),
        ("<a@example.com", "<a@example.com>"),
        ("lunch-friday@example.com", "<lunch-friday@example.com>"),
        ("lunch-friday@example.com trailing words", "<lunch-friday@example.com>"),
        ("<Mixed.Case@Example.COM>", "<Mixed.Case@Example.COM>"),
        ("<1234567890>", "<1234567890>"),
        ("<>", None),
        ("   ", None),
        ("", None),
        (None, None),
    ],
)
def test_message_ids_are_normalized(value: str | None, expected: str | None) -> None:
    """The first <...>, without white space inside; case is kept, since it matters."""
    assert normalize_message_id(value) == expected


def test_normalizing_a_message_id_twice_changes_nothing() -> None:
    """Normalized IDs are stored, then normalized again by readers: that must be a no-op."""
    shuffle = random.Random(3)  # noqa: S311 - test data, not security
    alphabet = "<> @ab.\t\r\n()"
    for _ in range(20_000):
        value = "".join(shuffle.choice(alphabet) for _ in range(shuffle.randrange(12)))
        once = normalize_message_id(value)
        assert normalize_message_id(once) == once, value


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("ines@example.com", "ines@example.com"),
        ("Ines.Moreau@Example.COM", "ines.moreau@example.com"),
        ("  <ines@example.com> ", "ines@example.com"),
        ("ines+news@example.com", "ines+news@example.com"),
        ("in.es@gmail.example", "in.es@gmail.example"),
        ("Ren" + chr(0xC9) + "e@example.com", "ren" + chr(0xE9) + "e@example.com"),
        ("undisclosed", "undisclosed"),
        ("", None),
        ("<>", None),
        (None, None),
    ],
)
def test_addresses_are_normalized(value: str | None, expected: str | None) -> None:
    """Addresses are trimmed and lowercased, and nothing else about them changes."""
    assert normalize_address(value) == expected


def test_gmail_messages_are_identified_by_x_gm_msgid() -> None:
    """On Gmail the X-GM-MSGID wins, whatever the Message-ID and size."""
    key = message_identity(gm_msgid=1_800_000_000_000_000_001, message_id="<a@x>", size=10)
    assert key == "gm:1800000000000000001"
    assert key == message_identity(gm_msgid=1_800_000_000_000_000_001, message_id=None, size=99)


def test_other_messages_are_identified_by_message_id_and_size() -> None:
    """Elsewhere, the normalized Message-ID plus the size; two sizes are two messages."""
    key = message_identity(gm_msgid=None, message_id=" <a@example.com> ", size=1234)
    assert key == "mid:1234:<a@example.com>"
    assert key == message_identity(gm_msgid=None, message_id="<a@example.com>", size=1234)
    assert key != message_identity(gm_msgid=None, message_id="<a@example.com>", size=1235)


def test_a_message_without_a_message_id_has_no_identity() -> None:
    """Off Gmail, without a Message-ID there's nothing to match on but where it came from."""
    assert message_identity(gm_msgid=None, message_id=None, size=10) is None
    assert message_identity(gm_msgid=None, message_id="<>", size=10) is None
