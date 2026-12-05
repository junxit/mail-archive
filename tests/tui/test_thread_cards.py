"""The thread view's cards carry only what their messages need (#164), driven with Pilot: a
card's line, with its note below it, and its body, whose runs of text are one widget each and
whose folds are a widget each; its links and its attachments only once a message of its has
some, kept, hidden, for the messages to come.

The mailbox is made for them: one account on the fake server, whose INBOX holds a conversation
of five messages, newest, so that the app opens on it, with a link in one, an attachment in
another and an HTML part alone in a third; and the 50 messages of the garden conversation
(:mod:`tests.tui.test_conversations`), which have none of those.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mail_archive.backends import Backends
from mail_archive.demo.fake_server import FakeImapServer
from tests.messages import crlf
from tests.tui.test_conversations import ME, garden_server, made_backends

#: When the gate conversation's first message arrived: after the garden conversation's last.
GATE_START = datetime(2026, 9, 5, 9, 0, tzinfo=UTC)

#: The gate conversation's messages' bodies, by number: plain text, but for the fourth's HTML
#: part, each with the lines its Content-Type and MIME parts take.
GATE_BODIES = (
    (
        "Content-Type: text/plain; charset=utf-8",
        "",
        "Shall we mend the garden gate on Saturday?",
        "The latch sticks again.",
        "",
        "-- ",
        "Dana",
    ),
    (
        "Content-Type: text/plain; charset=utf-8",
        "",
        "Yes. This is the hinge I mean:",
        "https://hardware.example.com/hinge",
        "",
        "On Sat, Sep 5, 2026, Dana wrote:",
        "> Shall we mend the garden gate on Saturday?",
        "",
        "-- ",
        "Tobias",
    ),
    (
        'Content-Type: multipart/mixed; boundary="mixed"',
        "",
        "--mixed",
        "Content-Type: text/plain; charset=utf-8",
        "",
        "Here is a drawing of the latch.",
        "",
        "--mixed",
        'Content-Type: application/pdf; name="latch.pdf"',
        'Content-Disposition: attachment; filename="latch.pdf"',
        "Content-Transfer-Encoding: base64",
        "",
        "JVBERi0xLjQgc3ludGhldGljIHRlc3QgYXR0YWNobWVudA==",
        "--mixed--",
    ),
    (
        "Content-Type: text/html; charset=utf-8",
        "",
        '<p>The <a href="https://hardware.example.com/paint">paint</a> came today.</p>',
    ),
    (
        "Content-Type: text/plain; charset=utf-8",
        "",
        "See you at nine.",
    ),
)

#: How many messages the gate conversation holds.
GATE_LENGTH = len(GATE_BODIES)


def gate_message(number: int) -> bytes:
    """The gate conversation's message of a number: each after the first replies to the one
    before it."""
    me = number % 2 == 1
    name, address = ("Tobias Klein", ME) if me else ("Dana Ortiz", "dana@example.com")
    when = GATE_START + timedelta(hours=number)
    lines = [
        f"Date: {when.strftime('%a, %d %b %Y %H:%M:%S +0000')}",
        f"From: {name} <{address}>",
        f"To: {'dana@example.com' if me else ME}",
        f"Subject: {'Re: ' if number else ''}Mending the gate",
        f"Message-ID: <gate-{number}@example.com>",
    ]
    if number:
        lines.append("References: " + " ".join(f"<gate-{n}@example.com>" for n in range(number)))
        lines.append(f"In-Reply-To: <gate-{number - 1}@example.com>")
    lines += ["MIME-Version: 1.0", *GATE_BODIES[number], ""]
    return crlf("\n".join(lines))


def cards_server() -> FakeImapServer:
    """The fake server with the made mailbox: the garden conversation, and the gate
    conversation, newest."""
    server = garden_server()
    for number in range(GATE_LENGTH):
        when = GATE_START + timedelta(hours=number)
        server.add_message("INBOX", gate_message(number), internal_date=when)
    return server


@pytest.fixture
def cards_mailbox(tmp_path: Path) -> Iterator[Backends]:
    """The made mailbox's backends.

    Yields:
        The backends.
    """
    yield made_backends(tmp_path / "cards", cards_server())
