"""A few synthetic messages, written out byte for byte, for the IMAP session tests.

The mail generator (#27) makes mail in bulk. These cover what the session tests check:
encoded headers, folding, the extra header fields, MIME trees with and without an attachment,
and Message-ID fields that a reader could take in more than one way. Every name is made up, and
every address is in a domain reserved for examples (RFC 2606).
"""


def crlf(text: str) -> bytes:
    """Encode a message written with ``\\n`` line endings as UTF-8 with CRLF line endings.

    Args:
        text: The message.

    Returns:
        Its bytes, as a server stores them.
    """
    return text.replace("\n", "\r\n").encode("utf-8")


def note(number: int) -> bytes:
    """Build a short text/plain message that differs for each number.

    Args:
        number: Which note.

    Returns:
        The message's bytes.
    """
    return crlf(
        f"""\
Date: Mon, 21 Sep 2026 08:{number % 60:02d}:00 +0000
From: Ines Moreau <ines@example.com>
To: tobias@example.org
Subject: Note {number}
Message-ID: <note-{number}@example.com>
MIME-Version: 1.0
Content-Type: text/plain; charset=utf-8

This is note {number}.
"""
    )


#: A plain message with none of the optional headers.
PLAIN = crlf(
    """\
Date: Thu, 24 Sep 2026 10:48:00 +0200
From: Ines Moreau <ines@example.com>
To: Tobias Klein <tobias@example.org>
Subject: Lunch on Friday?
Message-ID: <lunch-friday@example.com>
MIME-Version: 1.0
Content-Type: text/plain; charset=utf-8

Shall we try the new place by the river?
"""
)

#: A newsletter: RFC 2047 names and a folded subject, Reply-To, threading headers, and the
#: List-Unsubscribe, Precedence and Auto-Submitted fields, as multipart/alternative.
NEWSLETTER = crlf(
    """\
Date: Thu, 24 Sep 2026 11:12:00 +0200
From: =?UTF-8?Q?Boulangerie_L=C3=A9a?= <news@lea.example.net>
To: Tobias Klein <tobias@example.org>, "Moreau, Ines" <ines@example.com>
Cc: =?UTF-8?B?UmVuw6llIEZhdXJl?= <renee@example.net>
Reply-To: replies@lea.example.net
Subject: =?UTF-8?Q?Caf=C3=A9_menu?= for
 October
Message-ID: <menu-october@lea.example.net>
In-Reply-To: <menu-september@lea.example.net>
References: <menu-august@lea.example.net>
 <menu-september@lea.example.net>
List-Unsubscribe: <mailto:leave@lea.example.net>,
 <https://lea.example.net/leave>
Precedence: bulk
Auto-Submitted: auto-generated
MIME-Version: 1.0
Content-Type: multipart/alternative; boundary="alt"

--alt
Content-Type: text/plain; charset=utf-8

The October menu is here.
--alt
Content-Type: text/html; charset=utf-8

<p>The October menu is here.</p>
--alt--
"""
)

#: An invoice: multipart/mixed holding a multipart/alternative body and a PDF attachment.
INVOICE = crlf(
    """\
Date: Wed, 23 Sep 2026 09:30:00 +0000
From: Larkspur Utilities <billing@larkspur.example>
To: tobias@example.org
Subject: Invoice LU-2026-0917
Message-ID: <invoice-0917@larkspur.example>
MIME-Version: 1.0
Content-Type: multipart/mixed; boundary="mixed"

--mixed
Content-Type: multipart/alternative; boundary="alt"

--alt
Content-Type: text/plain; charset=utf-8

Your invoice is attached.
--alt
Content-Type: text/html; charset=utf-8

<p>Your invoice is attached.</p>
--alt--
--mixed
Content-Type: application/pdf; name="LU-2026-0917.pdf"
Content-Disposition: attachment; filename="LU-2026-0917.pdf"
Content-Transfer-Encoding: base64

JVBERi0xLjQgc3ludGhldGljIHRlc3QgYXR0YWNobWVudCwgbm90IGEgcmVhbCBkb2N1bWVudA==
--mixed--
"""
)


def with_message_ids(subject: str, *fields: str) -> bytes:
    """Build a short text/plain message whose header holds some Message-ID lines, as written.

    Args:
        subject: Its subject, which names it in its body too.
        *fields: Its Message-ID lines, in order, each without its line break. A line that
            starts with white space continues the one before it, as folding does.

    Returns:
        The message's bytes, with CRLF line endings.
    """
    lines = "".join(f"{field}\n" for field in fields)
    return crlf(
        "Date: Fri, 25 Sep 2026 08:00:00 +0000\n"
        "From: Ines Moreau <ines@example.com>\n"
        "To: tobias@example.org\n"
        f"Subject: {subject}\n"
        f"{lines}"
        "MIME-Version: 1.0\n"
        "Content-Type: text/plain; charset=utf-8\n"
        "\n"
        f"This is {subject.lower()}.\n"
    )


#: A message with two Message-ID fields, where RFC 5322 allows one. Servers differ on which one
#: their ENVELOPE reports: Dovecot's the last, and the fake server's the first, unless it is told
#: to report the last. The message's identity takes the first, as its vault copy's does (#68).
TWO_IDS = with_message_ids(
    "Two ids", "Message-ID: <first-of-two@example.com>", "Message-ID: <second-of-two@example.com>"
)

#: Messages whose Message-ID fields a reader could take in more than one way, by name, each with
#: the Message-ID that its identity uses: its first Message-ID field, unfolded and normalized, as
#: core/vault.py reads it from the message's bytes, even when that field is empty or holds no
#: ID it can read and another field follows. A field name counts in any letter case, but only
#: as written: one with a space, a tab, a form feed or a CR before its colon, or a vertical tab
#: before its name, is another field, so the plain one after it is the message's first. Servers
#: differ on those: for HEADER.FIELDS (MESSAGE-ID), Dovecot returns the ones with a space or a
#: tab before the colon, and Cyrus none of them. The CR is a bare one, with no LF after it, so
#: the Dovecot runs leave that case out: their mail goes in by imaplib's APPEND, which rewrites
#: each bare CR and bare LF to CRLF before sending, so Dovecot never gets those bytes
#: (``DovecotContractServer.carries()`` in tests/integration/harness.py).
MESSAGE_ID_CASES: dict[str, tuple[bytes, str | None]] = {
    "two": (TWO_IDS, "<first-of-two@example.com>"),
    "empty-first": (
        with_message_ids(
            "Empty first", "Message-ID:", "Message-ID: <after-an-empty-one@example.com>"
        ),
        None,
    ),
    "unreadable-first": (
        with_message_ids(
            "Unreadable first",
            "Message-ID: <>",
            "Message-ID: <after-an-unreadable-one@example.com>",
        ),
        None,
    ),
    "bare-first": (
        with_message_ids(
            "Bare first",
            "Message-ID: bare-first@example.com",
            "Message-ID: <after-a-bare-one@example.com>",
        ),
        "<bare-first@example.com>",
    ),
    "folded-first": (
        with_message_ids(
            "Folded first",
            "Message-ID:",
            " <folded-first@example.com>",
            "Message-ID: <after-a-folded-one@example.com>",
        ),
        "<folded-first@example.com>",
    ),
    "letter-case": (
        with_message_ids(
            "Letter case",
            "message-id: <lower-case@example.com>",
            "MESSAGE-ID: <upper-case@example.com>",
        ),
        "<lower-case@example.com>",
    ),
    "space-before-colon": (
        with_message_ids(
            "Space before colon",
            "Message-ID : <spaced@example.com>",
            "Message-ID: <unspaced@example.com>",
        ),
        "<unspaced@example.com>",
    ),
    "tab-before-colon": (
        with_message_ids(
            "Tab before colon",
            f"Message-ID{chr(0x09)}: <tabbed@example.com>",
            "Message-ID: <after-a-tab@example.com>",
        ),
        "<after-a-tab@example.com>",
    ),
    "form-feed-before-colon": (
        with_message_ids(
            "Form feed before colon",
            f"Message-ID{chr(0x0C)}: <form-feed@example.com>",
            "Message-ID: <after-a-form-feed@example.com>",
        ),
        "<after-a-form-feed@example.com>",
    ),
    "cr-before-colon": (
        with_message_ids(
            "CR before colon",
            f"Message-ID{chr(0x0D)}: <carriage-return@example.com>",
            "Message-ID: <after-a-carriage-return@example.com>",
        ),
        "<after-a-carriage-return@example.com>",
    ),
    "vertical-tab-before-name": (
        with_message_ids(
            "Vertical tab before name",
            f"{chr(0x0B)}Message-ID: <vertical-tab@example.com>",
            "Message-ID: <after-a-vertical-tab@example.com>",
        ),
        "<after-a-vertical-tab@example.com>",
    ),
}
