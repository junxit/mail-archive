"""Reading a message for the reader (#8): the text part, HTML to text, links, folds, charsets and
attachments, over hand-written messages and the generator's whole corpus."""

import re
import stat
import subprocess
import sys
import time
from functools import cache
from pathlib import Path

import pytest

from mail_archive.core import mime
from mail_archive.core.mime import (
    MAX_LINKS,
    MAX_SHOWN,
    AttachmentError,
    Block,
    Fold,
    Part,
    attachment_data,
    decode,
    fold,
    free_path,
    link_target,
    render,
    save_attachment,
    unsafe_name,
)
from mail_archive.core.search import MAX_PART_DEPTH, BodyText, index_vault, search, stale_bodies
from mail_archive.core.state import attach_vault
from mail_archive.core.text import safe_text
from mail_archive.demo.generator import (
    LARGE_ATTACHMENT_SIZE,
    MIN_SIZE,
    AccountShape,
    GeneratedMessage,
    generate,
)
from tests.core.test_state import Mailbox
from tests.messages import crlf

# --- Messages -----------------------------------------------------------------------------------

HEAD = """\
Date: Thu, 24 Sep 2026 11:12:00 -0500
From: Dana Ortiz <dana@example.com>
To: Robin Ashdown <robin@example.org>, Sam Lee <sam@example.org>
Cc: Priya Nair <priya@example.net>
Subject: Venue confirmed for Friday
Message-ID: <venue@example.com>
MIME-Version: 1.0
"""

ALTERNATIVE = crlf(
    HEAD
    + """\
Content-Type: multipart/mixed; boundary="mixed"

--mixed
Content-Type: multipart/alternative; boundary="alt"

--alt
Content-Type: text/plain; charset=utf-8

The venue is booked. Details: https://venue.example.com/booking.
--alt
Content-Type: multipart/related; boundary="rel"

--rel
Content-Type: text/html; charset=utf-8

<html><head><style>p { color: red }</style><script>alert("hi")</script></head>
<body><p>The venue is <b>booked</b>. See <a href="https://venue.example.com/booking">the
booking</a> and <a href="https://maps.example.com/venue">the map</a>, or
<a href="https://venue.example.com/booking">book again</a>.</p>
<p><a href="#top">Back to top</a></p>
<img src="cid:logo@example.com" alt="Venue logo">
<img src="https://tracker.example.net/pixel.gif" width="1" height="1">
<p>Only the HTML says gazebo.</p>
</body></html>
--rel
Content-Type: image/png
Content-ID: <logo@example.com>
Content-Disposition: inline; filename="logo.png"
Content-Transfer-Encoding: base64

iVBORw0KGgo=
--rel--
--alt--
--mixed
Content-Type: application/pdf; name="floor plan.pdf"
Content-Disposition: attachment; filename="floor plan.pdf"
Content-Transfer-Encoding: base64

JVBERi0xLjQKJcfsj6IK
--mixed
Content-Type: message/rfc822

From: Hugo <hugo@example.org>
Subject: The earlier offer

The earlier offer, attached.
--mixed--
"""
)


def message(content_type: str, body: str, *, extra: str = "") -> bytes:
    """A one-part message with a body of a type."""
    return crlf(f"{HEAD}Content-Type: {content_type}\n{extra}\n{body}")


def body_text(raw: bytes, **options: bool) -> str:
    """The text the reader shows, every block's, folded or not."""
    return "\n".join(block.text for block in render(raw, **options).blocks)


# --- The text part ------------------------------------------------------------------------------


def test_plain_text_is_shown_unless_html_is_preferred() -> None:
    """A message with both shows its plain text, or its HTML converted, when preferred."""
    plain = render(ALTERNATIVE)
    assert plain.shown is Part.PLAIN
    assert "The venue is booked." in body_text(ALTERNATIVE)
    assert "gazebo" not in body_text(ALTERNATIVE)
    html = render(ALTERNATIVE, prefer_html=True)
    assert html.shown is Part.HTML
    text = body_text(ALTERNATIVE, prefer_html=True)
    assert "The venue is booked." in text
    assert "gazebo" in text
    assert "alert" not in text and "color: red" not in text  # Scripts and styles are dropped.


def test_a_message_with_one_kind_shows_that_one() -> None:
    """HTML alone shows, plain preferred or not; and so does plain text alone."""
    html = message("text/html; charset=utf-8", "<p>Only <i>HTML</i> here.</p>")
    assert render(html).shown is Part.HTML
    assert body_text(html) == "Only HTML here."
    plain = message("text/plain; charset=utf-8", "Only plain here.")
    assert render(plain, prefer_html=True).shown is Part.PLAIN
    assert body_text(plain, prefer_html=True) == "Only plain here."


def test_a_message_with_no_text_shows_none() -> None:
    """An image alone is an attachment, and there is no body."""
    raw = message("image/png", "iVBORw0KGgo=", extra="Content-Transfer-Encoding: base64\n")
    shown = render(raw)
    assert shown.shown is Part.NONE and shown.blocks == ()
    assert [attachment.content_type for attachment in shown.attachments] == ["image/png"]


def test_the_headers_are_the_messages_own() -> None:
    """From, To, Cc, Date (the header's, D18) and Subject, decoded."""
    headers = render(ALTERNATIVE).headers
    assert headers.sender == (("Dana Ortiz", "dana@example.com"),)
    assert headers.to == (("Robin Ashdown", "robin@example.org"), ("Sam Lee", "sam@example.org"))
    assert headers.cc == (("Priya Nair", "priya@example.net"),)
    assert headers.date == 1790266320  # 2026-09-24 16:12 UTC.
    assert headers.subject == "Venue confirmed for Friday"


def test_a_long_body_is_cut() -> None:
    """A body past MAX_SHOWN characters is cut there, and says so."""
    raw = message("text/plain; charset=utf-8", ("x" * 99 + "\n") * (MAX_SHOWN // 100 + 10))
    shown = render(raw)
    assert shown.truncated
    assert sum(len(line) + 1 for block in shown.blocks for line in block.lines) <= MAX_SHOWN + 1


def test_a_long_html_body_says_it_was_cut_though_its_lines_end_in_spaces() -> None:
    """Lines that end in spaces, as preformatted text's can, are shown without them, so the
    lines fit once stripped: an HTML body cut short says so all the same."""
    html = "<pre>" + ("x" * 99 + " \n") * 2700 + "</pre>"
    shown = render(message("text/html; charset=utf-8", html))
    assert shown.truncated and shown.blocks


# --- Charsets -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "charset", "text"),
    [
        ("Café".encode(), "utf-8", "Café"),
        ("Café".encode("cp1252"), "utf-8", "Café"),  # Mislabeled: Windows-1252 said to be UTF-8.
        ("“quoted”".encode("cp1252"), "iso-8859-1", "“quoted”"),  # Read as browsers read it.
        ("Café".encode(), None, "Café"),
        ("Café".encode("cp1252"), None, "Café"),
        ("Café".encode(), "us-ascii", "Café"),
        ("Café".encode(), "unknown-8bit", "Café"),
        ("日本語".encode("shift_jis"), "shift_jis", "日本語"),
        ("Grüße".encode("iso-8859-15"), "iso-8859-15", "Grüße"),
        (b"\\u202e", "unicode-escape", "\\u202e"),  # Never decodes an escape into a control.
        (b"+2AA-", "utf-7", "�"),  # A lone surrogate, which can't be printed, is replaced.
        (b"\x81\x8d", "base64", "��"),  # Not a text encoding.
    ],
)
def test_charsets_decode_with_fallbacks(data: bytes, charset: str | None, text: str) -> None:
    """A part's charset, then UTF-8, then Windows-1252, never failing."""
    assert decode(data, charset) == text


# --- HTML ---------------------------------------------------------------------------------------


def test_html_links_are_numbered_after_their_text_and_listed() -> None:
    """Each link's marker follows its text; the same target keeps its number; a link to a place
    in the page isn't listed."""
    shown = render(ALTERNATIVE, prefer_html=True)
    text = body_text(ALTERNATIVE, prefer_html=True)
    assert re.search(r"the booking \[1\] and the map \[2\], or book again \[1\]", text), text
    assert "Back to top" in text and "[3]" not in text
    assert [(link.number, link.url) for link in shown.links] == [
        (1, "https://venue.example.com/booking"),
        (2, "https://maps.example.com/venue"),
    ]
    assert shown.links[0].texts == ("the booking", "book again")


def test_images_show_by_their_alt_text_and_nothing_remote_is_loaded() -> None:
    """An image shows as its alt text; a remote one is never fetched (nothing here can), and a
    tracking pixel without alt text shows nothing."""
    text = body_text(ALTERNATIVE, prefer_html=True)
    assert "[Venue logo]" in text
    assert "tracker" not in text and "pixel" not in text


def test_an_unclosed_link_ends_where_the_next_starts() -> None:
    """Markers land after each link's text even when the HTML doesn't close them."""
    raw = message(
        "text/html; charset=utf-8",
        '<p><a href="https://one.example.com/">One<a href="https://two.example.com/">Two</p>',
    )
    assert body_text(raw) == "One [1]Two [2]"


def test_html_quotes_fold_with_their_attribution() -> None:
    """A blockquote folds, with the "On … wrote:" line before it; the reply stays shown."""
    raw = message(
        "text/html; charset=utf-8",
        "<div>Sounds good, see you there.</div>"
        '<div class="gmail_quote">On Tue, Sep 22, 2026 at 9:00 AM Sam Lee &lt;sam@example.org&gt;'
        " wrote:<br><blockquote><p>Shall we meet at the venue?</p>"
        "<blockquote><p>An older question.</p></blockquote></blockquote></div>",
    )
    blocks = render(raw).blocks
    assert [block.fold for block in blocks] == [None, Fold.QUOTE]
    assert blocks[0].text == "Sounds good, see you there."
    assert blocks[1].lines[0].startswith("On Tue, Sep 22, 2026")
    assert "An older question." in blocks[1].text


def test_html_nested_too_deeply_for_libxml2_still_shows_its_text() -> None:
    """Past libxml2's depth limit inscriptis makes nothing of it, so the fallback reads it."""
    depth = 400
    html = "<div>" * depth + "Deep inside." + "</div>" * depth
    assert body_text(message("text/html; charset=utf-8", html)) == "Deep inside."


def test_html_with_control_characters_and_nul_bytes_renders() -> None:
    """lxml can't take them, so they go first; they'd never be drawn anyway (D20)."""
    html = "<p>Before\x00\x1b[31mred\x1b[0m\x07after</p>"
    assert body_text(message("text/html; charset=utf-8", html)) == "Before[31mred[0mafter"


def test_tables_lay_out_a_row_a_line_and_hidden_text_stays_hidden() -> None:
    """A table's cells show a row a line, a space apart; lists show their bullets, unindented;
    and what a style hides stays hidden."""
    html = (
        '<div style="display:none">Preview text</div><table><tr><th>Item</th><th>Qty</th></tr>'
        "<tr><td>Widget</td><td>2</td></tr></table><ul><li>One<ul><li>Two</li></ul></li></ul>"
    )
    expected = ["Item Qty", "Widget 2", "* One", "+ Two"]
    assert body_text(message("text/html; charset=utf-8", html)).splitlines() == expected
    assert mime.html_text(html).splitlines() == expected


#: HTML that inscriptis, as it lays parts out by default, turned into millions of characters: a
#: table whose cells it pads to their column's width and their row's height, lists nested 250
#: deep that indent each line four spaces a level, a list item's value of 4,000 digits that
#: numbers every item after it, closed or not, and styles' padding and margins.
CRAFTED_HTML = {
    "table": "<table><tr>"
    + ("<td>" + "x" * 60 + "</td>") * 50
    + "</tr>"
    + ("<tr><td>" + "<br>" * 1200 + "</td>" + "<td></td>" * 49 + "</tr>") * 6
    + "</table>",
    "nested-lists": "<ul>" * 250 + "<li>x" * 20_000,
    "list-value": '<ol><li value="9' + "9" * 4000 + '">a</li>' + "<li>a</li>" * 2000 + "</ol>",
    "list-value-unclosed": '<ol><li value="' + "9" * 4000 + '">a' + "<li>a" * 2000,
    "padding": '<div style="padding-left:9999em">' + "x<br>" * 2000 + "</div>",
    "margins": '<p style="margin-top:9999em;margin-bottom:9999em">x</p>' * 200,
}


def test_a_list_items_value_numbers_it_up_to_six_digits() -> None:
    """A short value numbers its item and those after it; a longer one, or one that isn't in
    ASCII digits, is left out, and the item takes the next number."""
    html = (
        '<ol><li value="7">a</li><li>b</li><li value="1234567">c</li>'
        f'<li value="{chr(0x663)}">d</li></ol>'
    )
    assert mime.html_text(html).splitlines() == ["7. a", "8. b", "9. c", "10. d"]


@pytest.mark.parametrize("html", CRAFTED_HTML.values(), ids=CRAFTED_HTML.keys())
def test_html_never_grows_far_past_its_own_size_as_text(html: str) -> None:
    """As text, for the reader or the index, a part is at most twice its size: no layout can
    multiply it (a 145 KB part once became 250 million characters)."""
    assert len(mime.html_text(html)) <= 2 * len(html)
    shown = render(message("text/html; charset=utf-8", html))
    assert sum(len(line) + 1 for block in shown.blocks for line in block.lines) <= 2 * len(html)


# --- Plain text ---------------------------------------------------------------------------------


def test_plain_text_addresses_are_numbered_without_their_punctuation() -> None:
    """A web address gets its marker; the punctuation after it and an unbalanced bracket around
    it aren't part of it."""
    raw = message(
        "text/plain; charset=utf-8",
        "See https://example.com/a. And (https://example.com/b) or "
        "https://example.com/wiki/Thing_(x), again https://example.com/a!\n"
        "Not a link: ftp://example.com/c or mailto:me@example.com",
    )
    shown = render(raw)
    assert body_text(raw).splitlines() == [
        "See https://example.com/a [1]. And (https://example.com/b [2]) or "
        "https://example.com/wiki/Thing_(x) [3], again https://example.com/a [1]!",
        "Not a link: ftp://example.com/c or mailto:me@example.com",
    ]
    assert [link.url for link in shown.links] == [
        "https://example.com/a",
        "https://example.com/b",
        "https://example.com/wiki/Thing_(x)",
    ]


def test_a_body_numbers_at_most_max_links_links() -> None:
    """Past MAX_LINKS targets, an address or a link gets no marker and isn't listed."""
    count = MAX_LINKS + 50
    plain = message("text/plain", "\n".join(f"https://example.com/{n}" for n in range(count)))
    lines = body_text(plain).splitlines()
    assert lines[MAX_LINKS - 1] == f"https://example.com/{MAX_LINKS - 1} [{MAX_LINKS}]"
    assert lines[MAX_LINKS] == f"https://example.com/{MAX_LINKS}"
    html = message(
        "text/html", "".join(f'<a href="https://x.example/{n}">{n}</a>' for n in range(count))
    )
    for raw in (plain, html):
        assert len(render(raw).links) == MAX_LINKS


def test_a_body_cut_short_lists_only_the_links_it_shows() -> None:
    """A link past where a long body is cut isn't listed, plain text or HTML."""
    lines = MAX_SHOWN // 100 + 10
    plain = "https://example.com/shown\n" + ("x" * 99 + "\n") * lines + "https://example.com/past\n"
    html = (
        '<p><a href="https://example.com/shown">shown</a></p>'
        + ("<p>" + "x" * 99 + "</p>") * lines
        + '<p><a href="https://example.com/past">past</a></p>'
    )
    for raw in (message("text/plain", plain), message("text/html", html)):
        shown = render(raw)
        assert shown.truncated
        assert [link.url for link in shown.links] == ["https://example.com/shown"]


#: Bodies that took time growing with the square of their size: an address followed by 300,000
#: closing brackets, 32,000 blockquotes, and one target linked 50,000 times with a text each.
SLOW_BODIES = {
    "brackets": message("text/plain", "http://a" + ")" * 300_000),
    "quotes": message("text/html", "<blockquote>q</blockquote>\n" * 32_000),
    "texts": message("text/html", "".join(f"<a href=x>{n}</a>" for n in range(50_000))),
}


@pytest.mark.parametrize("raw", SLOW_BODIES.values(), ids=SLOW_BODIES.keys())
def test_crafted_bodies_render_in_moments(raw: bytes) -> None:
    """Each once took seven seconds or more; now each step takes time in proportion to its
    size."""
    start = time.perf_counter()
    render(raw)
    assert time.perf_counter() - start < 3


# --- Folds --------------------------------------------------------------------------------------


def test_quotes_and_the_signature_fold() -> None:
    """Quoted lines fold with the blank lines between them and the attribution before them; the
    signature folds from "-- " to the next quote."""
    lines = [
        "Thanks, that works.",
        "",
        "-- ",
        "Robin",
        "Fennick Instruments",
        "",
        "On Mon, Sep 21, 2026 at 3:49 PM, Teodor Rasmussen",
        "<teodor@example.com> wrote:",
        "> Can we move the review to 9:00?",
        "",
        "> -- ",
        "> Teodor",
    ]
    assert fold(lines) == (
        Block(("Thanks, that works.",)),
        Block(("-- ", "Robin", "Fennick Instruments"), Fold.SIGNATURE),
        Block(
            (
                "On Mon, Sep 21, 2026 at 3:49 PM, Teodor Rasmussen",
                "<teodor@example.com> wrote:",
                "> Can we move the review to 9:00?",
                "",
                "> -- ",
                "> Teodor",
            ),
            Fold.QUOTE,
        ),
    )


def test_text_between_quotes_stays_shown() -> None:
    """A bottom-posted reply: each quote folds, and each answer shows."""
    lines = ["> First question?", "First answer.", "", "> Second question?", "", "Second answer."]
    assert fold(lines) == (
        Block(("> First question?",), Fold.QUOTE),
        Block(("First answer.",)),
        Block(("> Second question?",), Fold.QUOTE),
        Block(("Second answer.",)),
    )


def test_blank_lines_collapse_and_a_wrote_line_without_a_quote_stays() -> None:
    """Runs of blank lines become one; "wrote:" alone, with nothing quoted after it, is text."""
    assert fold(["", "One", "", "", "", "Two", "He wrote: hi", ""]) == (
        Block(("One", "", "Two", "He wrote: hi")),
    )


def test_marked_lines_fold_as_quotes() -> None:
    """Lines an HTML part's blockquote marks fold like ``>`` lines."""
    assert fold(["Reply", "Quoted", "Also quoted"], [False, True, True]) == (
        Block(("Reply",)),
        Block(("Quoted", "Also quoted"), Fold.QUOTE),
    )


# --- Links --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "target"),
    [
        ("https://example.com/a?b=c#d", "https://example.com/a?b=c#d"),
        ("  https://example.com/\t\n", "https://example.com/"),
        ("HTTPS://Example.com/x y", "https://Example.com/x%20y"),
        ('https://example.com/"><script>', "https://example.com/%22%3E%3Cscript%3E"),
        ("https://example.com/café", "https://example.com/caf%C3%A9"),
        (f"https://example.com/{chr(0x202E)}fdp.exe", "https://example.com/%E2%80%AEfdp.exe"),
        (f"https://example.com/{chr(0x1B)}[2J", "https://example.com/%1B[2J"),
        ("https://brаmblewick.test/a", "https://xn--brmblewick-0qi.test/a"),
        ("https://user:pass@example.com:8443/", "https://user:pass@example.com:8443/"),
        ("http://[2001:db8::1]:8080/x", "http://[2001:db8::1]:8080/x"),
        ("http://192.0.2.7/", "http://192.0.2.7/"),
        ("javascript:alert(1)", None),
        ("data:text/html;base64,PGgxPg==", None),
        ("file:///etc/passwd", None),
        ("mailto:me@example.com", None),
        ("ftp://example.com/x", None),
        ("/relative/path", None),
        ("https://example.com:http/", None),
        ("https:///no-host", None),
        ("https://exa mple.com/", None),
        ("https://[::1/", None),
        ("https://ex%61mple.com/a", "https://example.com/a"),  # The host a browser goes to.
        ("https://ex%2561mple.com/", None),  # Decoded twice, it would name another host.
        ("https://exa%2Fmple.com/", None),
        ("https://%ff.example.com/", None),
        ("https://example.com%2F@evil.example/", "https://example.com%2F@evil.example/"),
    ],
)
def test_a_link_opens_its_real_target_in_ascii(url: str, target: str | None) -> None:
    """Only web links open, and the URL shown is the one that opens: printable ASCII, its host
    in punycode, everything else percent-encoded."""
    assert link_target(url) == target
    if target is not None:
        assert target.isascii() and target.isprintable()


# --- Attachments --------------------------------------------------------------------------------


def test_attachments_are_every_other_part() -> None:
    """The PDF, the attached message and the inline image; never the HTML version of the text
    shown, nor the plain text when the HTML is shown."""
    for prefer_html in (False, True):
        shown = render(ALTERNATIVE, prefer_html=prefer_html)
        listed = [
            (a.number, a.name, a.file_name, a.content_type, a.size, a.inline, a.content_id)
            for a in shown.attachments
        ]
        assert listed == [
            (1, "logo.png", "logo.png", "image/png", 8, True, "logo@example.com"),
            (2, "floor plan.pdf", "floor plan.pdf", "application/pdf", 15, False, None),
            (3, None, "attachment-3.eml", "message/rfc822", None, False, None),
        ]


def test_an_attachments_bytes_are_decoded() -> None:
    """A base64 part's bytes, and an attached message written out again."""
    pdf, message_part = render(ALTERNATIVE).attachments[1:]
    assert attachment_data(ALTERNATIVE, pdf) == b"%PDF-1.4\n%\xc7\xec\x8f\xa2\n"
    attached = attachment_data(ALTERNATIVE, message_part)
    assert b"Subject: The earlier offer" in attached
    assert b"The earlier offer, attached." in attached


@pytest.mark.parametrize(
    ("name", "why"),
    [
        ("../../x", "it names a path, not a file"),
        ("..", "it names a path, not a file"),
        (".", "it names a path, not a file"),
        ("a/b.pdf", "it names a path, not a file"),
        ("..\\..\\x", "it names a path, not a file"),
        ("", "it's empty"),
        ("   ", "it's empty"),
        ("bad\x00name", "it holds characters that can't be shown"),
        ("evil\x1b[2J.pdf", "it holds characters that can't be shown"),
        (f"invoice{chr(0x202E)}fdp.exe", "it holds characters that can't be shown"),
        ("two\nlines", "it holds characters that can't be shown"),
        ("x" * 256, "it's longer than 255 bytes"),
        ("report.pdf", None),
        (".hidden", None),
        ("Grüße 2026 (final).pdf", None),
    ],
)
def test_only_plain_file_names_are_saved_under(name: str, why: str | None) -> None:
    """A name that reaches another directory, or prints otherwise than it is, is refused."""
    assert unsafe_name(name) == why


def test_an_unsafe_name_is_never_suggested_even_in_part() -> None:
    """The name to save under is the attachment's own made safe to print, unless it names a
    path: then it is made up."""
    assert mime._file_name("../../.zshrc", 4, "text/plain") == "attachment-4.txt"
    assert mime._file_name("a\\b.exe", 2, "application/x-msdownload") == "attachment-2"
    assert mime._file_name("..", 1, "image/png") == "attachment-1.png"
    assert mime._file_name(f"invoice{chr(0x202E)}fdp.exe", 1, "") == "invoicefdp.exe"
    assert mime._file_name("report.pdf", 1, "application/pdf") == "report.pdf"


def test_saving_writes_a_new_file_for_the_user_alone(tmp_path: Path) -> None:
    """The bytes land in a new file, mode 0600."""
    path = save_attachment(b"PDF bytes", tmp_path, "plan.pdf")
    assert path == tmp_path / "plan.pdf"
    assert path.read_bytes() == b"PDF bytes"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_saving_never_overwrites_a_file(tmp_path: Path) -> None:
    """A file already there is left as it is, and so is a symbolic link's target."""
    existing = tmp_path / "plan.pdf"
    existing.write_bytes(b"mine")
    with pytest.raises(AttachmentError, match="is there already, and was left as it is"):
        save_attachment(b"theirs", tmp_path, "plan.pdf")
    assert existing.read_bytes() == b"mine"
    target = tmp_path / "target"
    target.write_bytes(b"precious")
    (tmp_path / "link.pdf").symlink_to(target)
    with pytest.raises(AttachmentError):
        save_attachment(b"theirs", tmp_path, "link.pdf")
    assert target.read_bytes() == b"precious"
    (tmp_path / "dangling.pdf").symlink_to(tmp_path / "nowhere")
    with pytest.raises(AttachmentError):
        save_attachment(b"theirs", tmp_path, "dangling.pdf")
    assert not (tmp_path / "nowhere").exists()


@pytest.mark.parametrize("name", ["../../x", "..", "../x", "a/b", "..\\..\\x", "/etc/x"])
def test_saving_refuses_names_like_dot_dot_slash(tmp_path: Path, name: str) -> None:
    """A name that reaches another directory is refused, and nothing is written anywhere."""
    inner = tmp_path / "work" / "a" / "b"
    inner.mkdir(parents=True)
    with pytest.raises(AttachmentError, match="it names a path, not a file"):
        save_attachment(b"x", inner, name)
    written = [path for path in (tmp_path / "work").rglob("*") if path.is_file()]
    assert written == []


def test_saving_into_a_directory_that_isnt_there_fails(tmp_path: Path) -> None:
    """The directory isn't made: the user chose it, and it isn't there."""
    with pytest.raises(AttachmentError, match="No such file or directory"):
        save_attachment(b"x", tmp_path / "missing", "plan.pdf")
    assert not (tmp_path / "missing").exists()


def test_a_free_path_is_suggested(tmp_path: Path) -> None:
    """A name taken suggests ``name (2).ext``, then ``(3)``."""
    assert free_path(tmp_path, "plan.pdf") == tmp_path / "plan.pdf"
    (tmp_path / "plan.pdf").write_bytes(b"")
    assert free_path(tmp_path, "plan.pdf") == tmp_path / "plan (2).pdf"
    (tmp_path / "plan (2).pdf").write_bytes(b"")
    assert free_path(tmp_path, "plan.pdf") == tmp_path / "plan (3).pdf"
    (tmp_path / "README").write_bytes(b"")
    assert free_path(tmp_path, "README") == tmp_path / "README (2)"


# --- The generator's whole corpus ---------------------------------------------------------------


@cache
def corpus() -> list[GeneratedMessage]:
    """Both account shapes' mail, at two seeds: every edge case, twice over."""
    return [
        message
        for shape in AccountShape
        for seed in (2, 11)
        for message in generate(shape, seed=seed, size=MIN_SIZE + 40)
    ]


MARKER = re.compile(r" \[(\d+)\]")

#: What the sanitizer must leave none of (D20): C0 controls but tab and newline, DEL, C1, and the
#: bidirectional controls, written as code points, never literally.
_RANGES = ((0x00, 0x08), (0x0B, 0x1F), (0x7F, 0x9F), (0x202A, 0x202E), (0x2066, 0x2069))
CONTROLS = "[" + "".join(f"{re.escape(chr(a))}-{re.escape(chr(b))}" for a, b in _RANGES) + "]"


@pytest.mark.parametrize("prefer_html", [False, True], ids=["plain", "html"])
def test_the_generators_whole_corpus_renders(prefer_html: bool) -> None:
    """Every message, edge cases and broken ones included, renders, and what it renders holds:
    links numbered from 1, each marker naming a listed link; attachments numbered from 1, each
    with a plain file name; folds that hide something; a body within its limit; and text that
    the sanitizer leaves without a control character to draw."""
    controls = re.compile(CONTROLS)
    cases: set[str] = set()
    for generated in corpus():
        shown = render(generated.raw, prefer_html=prefer_html)
        cases.add(generated.case or "")
        numbers = [link.number for link in shown.links]
        assert numbers == list(range(1, len(numbers) + 1)), generated.case
        text = "\n".join(block.text for block in shown.blocks)
        assert {int(n) for n in MARKER.findall(text)} <= set(numbers), generated.case
        assert [a.number for a in shown.attachments] == list(range(1, len(shown.attachments) + 1))
        for attachment in shown.attachments:
            assert unsafe_name(attachment.file_name) is None, attachment
        assert all(any(line.strip() for line in block.lines) for block in shown.blocks)
        assert len(text) <= MAX_SHOWN + len(shown.blocks)
        assert not controls.search(safe_text(text))
        for link in shown.links:
            target = link_target(link.url)
            assert target is None or (target.isascii() and target.isprintable())
    assert len(cases) >= 22  # Every edge case, and ordinary mail.


def by_case(name: str) -> GeneratedMessage:
    """The corpus's first message of an edge case."""
    return next(generated for generated in corpus() if generated.case == name)


def test_the_edge_cases_render_as_they_should() -> None:
    """Edge case by edge case: what the reader must make of each."""
    large = render(by_case("large-attachment").raw)
    (big,) = [a for a in large.attachments if a.size and a.size >= LARGE_ATTACHMENT_SIZE]
    assert big.size == LARGE_ATTACHMENT_SIZE
    assert len(attachment_data(by_case("large-attachment").raw, big)) == LARGE_ATTACHMENT_SIZE
    encoded = render(by_case("encoded-headers").raw)
    assert any(a.name and not a.name.isascii() for a in encoded.attachments)  # RFC 2231.
    mislabeled = "\n".join(b.text for b in render(by_case("mislabeled-charset").raw).blocks)
    assert "�" not in mislabeled  # Read as the Windows-1252 it is.
    unknown = render(by_case("unknown-charset").raw)
    assert unknown.blocks
    pixel = render(by_case("tracking-pixel").raw, prefer_html=True)
    assert any(a.inline and a.content_id for a in pixel.attachments)
    links = render(by_case("non-web-link").raw, prefer_html=True).links
    assert {link_target(link.url) for link in links if not link.url.startswith("http")} == {None}
    punycode = render(by_case("punycode-link").raw, prefer_html=True).links
    assert all(
        link_target(link.url) is None or link_target(link.url).isascii() for link in punycode
    )
    deep = by_case("deep-nesting")
    attached = render(deep.raw).attachments
    assert any(a.content_type == "message/rfc822" for a in attached)
    for attachment in attached:
        try:
            attachment_data(deep.raw, attachment)
        except AttachmentError:
            pass  # Too deep to write out again: said so, never a crash.


def test_parts_nested_past_the_limit_are_left_out_but_the_message_renders() -> None:
    """A multipart nested deeper than MAX_PART_DEPTH renders what lies above the limit."""
    depth = MAX_PART_DEPTH + 20
    head = "".join(
        f'Content-Type: multipart/mixed; boundary="b{n}"\n\n--b{n}\n' for n in range(depth)
    )
    tail = "".join(f"\n--b{n}--\n" for n in reversed(range(depth)))
    raw = crlf(HEAD + head + "Content-Type: text/plain\n\nDeep text." + tail)
    shown = render(raw)
    assert shown.headers.subject == "Venue confirmed for Friday"


# --- Search -------------------------------------------------------------------------------------


HTML_ONLY = message("text/html; charset=utf-8", "<p>Our <b>quokka</b> budget for the offsite.</p>")


def test_the_index_reads_html_parts_too() -> None:
    """mime.read_document adds the HTML parts' text to the plain parts'."""
    document = mime.read_document(ALTERNATIVE)
    assert "booked" in document.body and "gazebo" in document.body
    assert "alert" not in document.body
    assert "quokka" in mime.read_document(HTML_ONLY).body


def test_a_search_finds_words_only_in_html_once_archived(tmp_path: Path) -> None:
    """Archived mail indexed with the HTML reader is found by its HTML part's words, and a body
    indexed before from its plain text alone is indexed again."""
    box = Mailbox(tmp_path)
    try:
        box.add("INBOX", HTML_ONLY)
        box.add("INBOX", ALTERNATIVE)
        box.sync()
        box.archive(folder="INBOX")
        with attach_vault(box.cache, box.vault):
            index_vault(box.cache, box.vault)  # As before #8: text/plain parts alone.
            assert search(box.cache, "gazebo").hits == []
            assert len(stale_bodies(box.cache, BodyText.HTML)) == 2
            index_vault(box.cache, box.vault, source=BodyText.HTML, reader=mime.read_document)
            assert stale_bodies(box.cache, BodyText.HTML) == []
            assert [hit.subject for hit in search(box.cache, "gazebo").hits] == [
                "Venue confirmed for Friday"
            ]
            assert len(search(box.cache, "quokka").hits) == 1
    finally:
        box.close()


def test_importing_inscriptis_loads_no_http_client() -> None:
    """inscriptis needs requests, for a command of its own that fetches pages; importing it, as
    mime does, loads no HTTP client (D16). In a fresh interpreter, since tests import more."""
    found = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import sys, mail_archive.core.mime\n"
            "print(sorted(m for m in sys.modules if m.split('.')[0] in "
            "{'requests', 'urllib3', 'certifi', 'charset_normalizer'} "
            "or m in {'http.client', 'urllib.request'}))",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert found.stdout.strip() == "[]"
