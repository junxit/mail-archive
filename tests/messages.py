"""A few synthetic messages, written out byte for byte, for the IMAP session tests.

The mail generator (#27) makes mail in bulk. These cover what the session tests check:
encoded headers, folding, the extra header fields, and MIME trees with and without an
attachment. Every name is made up, and every address is in a domain reserved for examples
(RFC 2606).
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
