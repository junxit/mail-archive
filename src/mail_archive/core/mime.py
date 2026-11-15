"""Reading a message for the reader: its text, links, folds and attachments (docs/PLAN.md §6.1).

:func:`render` turns a message's bytes, as the server sent them, into what the reader shows. It
never fails on a malformed message, and it never fetches anything: no remote image, stylesheet
or font is loaded, scripts and styles are dropped, and nothing here imports a network module.

**Parsing.** The stdlib ``email`` package, with ``policy.default``. A message nested too deeply
for its parser gives its headers alone, as the search index reads it.

**The text** is the best text part: plain text, unless the config prefers HTML
(``prefer_html``), as the stdlib's ``get_body()`` picks it; a message with one kind shows that
one. HTML becomes text through inscriptis, with its profile of Firefox's defaults, but for what
would let a crafted part grow far past its own size: tables are laid out a row a line, not as a
padded grid, lists aren't indented, a list item's value past six digits is ignored, and styles'
margins and padding are left out. When inscriptis can't make the HTML out, as for elements
nested past libxml2's limit, a simpler reader of our own does. Charsets are decoded with
fallbacks (:func:`decode`). A body longer than :data:`MAX_SHOWN` characters is cut there.

**Links.** inscriptis drops each link's target, so the links are found first, with the stdlib's
``html.parser``: each ``<a href>`` gets a numbered marker, `` [1]``, after its text, and the
footnote list (:attr:`Rendered.links`) holds its target. A plain-text body's web addresses are
numbered the same way, and the same target keeps its number. At most :data:`MAX_LINKS` are
numbered, and a body cut short lists only the links up to the last marker it shows; however a
body is crafted, each step takes time in proportion to its size. :func:`link_target` gives the
URL that a link opens: http and https only, in ASCII, with its host in punycode, so what the
confirmation shows is the real target.

**Folds** (:func:`fold`): quoted lines (``>``, or inside ``<blockquote>``), with the "On …
wrote:" line before them, and a signature, from a ``-- `` line. The thread view (#10) and the
chat view (#22) fold the same way.

**Attachments**: every part but the text shown and the other versions of it, with its name,
type and size, inline or attached, and an inline image's ``cid:``. :func:`attachment_data`
reads one's bytes, and :func:`save_attachment` writes them only to a new file, refusing a name
that isn't a plain file name, such as ``../../x``.

**Search** indexes the text of HTML parts too: :func:`read_document` is the reader that
:func:`~mail_archive.core.search.index_vault` takes, with
:attr:`~mail_archive.core.search.BodyText.HTML`.

Every string here is untrusted text (D20): the TUI draws it through ``safe_text()``, as Rich
``Text``.

Typical usage example:

    shown = render(raw)
    for block in shown.blocks:
        print(safe_text(block.text) if block.fold is None else f"({len(block.lines)} folded)")
    for link in shown.links:
        print(f"[{link.number}] {link_target(link.url) or safe_line(link.url)}")
"""

import codecs
import email
import email.parser
import logging
import os
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC
from email import policy
from email.message import EmailMessage, Message
from enum import StrEnum
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from inscriptis import get_annotated_text, get_text
from inscriptis.css_profiles import STRICT_CSS_PROFILE
from inscriptis.html_properties import Display
from inscriptis.model.config import ParserConfig
from inscriptis.model.css import CssParse
from inscriptis.model.html_document_state import HtmlDocumentState
from inscriptis.model.html_element import HtmlElement
from inscriptis.model.tag import CustomHtmlTagHandlerMapping
from inscriptis.model.tag.list_tag import li_start_handler

from mail_archive.core import search
from mail_archive.core.search import MAX_BODY_TEXT, MAX_PART_DEPTH, Document
from mail_archive.core.text import replace_surrogates, safe_line, safe_text

logger = logging.getLogger(__name__)

#: The most characters of a body the reader shows, as many as the search index keeps: no
#: message written by a person runs this long.
MAX_SHOWN = MAX_BODY_TEXT

#: The most characters of an HTML part converted to text.
MAX_HTML = 2 * 1024 * 1024

#: The most links a body numbers: far more than mail written for people has. Those past it get
#: no marker and aren't listed, so a crafted message can't make the reader list 50,000.
MAX_LINKS = 500

#: The schemes a link may open with: the web's (docs/PLAN.md §6.1).
WEB_SCHEMES = ("http", "https")

#: The longest file name most file systems take, in bytes of UTF-8.
MAX_NAME_BYTES = 255

# How inscriptis lays HTML out: as Firefox does by default, but for whatever would let a part
# grow as text far past its own size, as a crafted one did from 145 KB to 250 million
# characters. A table is laid out a row a line, its cells apart by a space, rather than as a
# grid whose cells are padded to their column's width and their row's height; lists aren't
# indented, since each of 255 levels would indent every line in it by four more spaces; a list
# item's value, which numbers it and every item after it, is taken only up to six digits, as one
# of 4,000 digits made every later item's number that long; and a style's margins and padding,
# up to 100,000 lines or spaces each, are left out, while its display and white-space are kept.
# Images show by their alt text, and blockquotes are marked so that their lines fold.
_TABLE_TAGS = ("table", "tr", "td", "th")
_MAX_VALUE_DIGITS = 6
_CSS = {
    **STRICT_CSS_PROFILE,
    "ul": HtmlElement(display=Display.block),
    "ol": HtmlElement(display=Display.block),
    "table": HtmlElement(display=Display.block),
    "caption": HtmlElement(display=Display.block),
    "tr": HtmlElement(display=Display.block),
    "td": HtmlElement(suffix=" ", limit_whitespace_affixes=True),
    "th": HtmlElement(suffix=" ", limit_whitespace_affixes=True),
}


def _no_grid_start(state: object, attributes: object) -> None:
    """Leave a table's start tag to the CSS above, rather than to inscriptis' grid."""


def _no_grid_end(state: object) -> None:
    """Leave a table's end tag to the CSS above, rather than to inscriptis' grid."""


def _list_item(state: HtmlDocumentState, attributes: Mapping[str, str]) -> None:
    """Number a list item as inscriptis does, but for a value of more than a few digits, or not
    in ASCII digits, which is left out: the item takes the number after the one before."""
    value = attributes.get("value")
    if value is not None and not (
        value.isascii() and value.isdigit() and len(value) <= _MAX_VALUE_DIGITS
    ):
        attributes = {name: text for name, text in attributes.items() if name != "value"}
    li_start_handler(state, attributes)


def _style(value: str, element: HtmlElement) -> None:
    """Apply an element's style attribute as inscriptis does, but for its margins and padding."""
    kept = (element.margin_before, element.margin_after, element.padding_inline)
    CssParse.attr_style(value, element)
    element.margin_before, element.margin_after, element.padding_inline = kept


def _config(**options: Any) -> ParserConfig:
    """Make inscriptis' config, laid out as above."""
    handlers = CustomHtmlTagHandlerMapping(
        start_tag_mapping={**dict.fromkeys(_TABLE_TAGS, _no_grid_start), "li": _list_item},
        end_tag_mapping=dict.fromkeys(_TABLE_TAGS, _no_grid_end),
    )
    config = ParserConfig(css=_CSS, custom_html_tag_handler_mapping=handlers, **options)
    attributes = config.attribute_handler
    attributes.attribute_mapping = {**attributes.attribute_mapping, "style": _style}
    return config


_QUOTE = "quote"
_LAYOUT = _config(display_images=True, annotation_rules={"blockquote": [_QUOTE]})
_INDEXED = _config()

# Python codecs that a charset mustn't name: two turn escape sequences, such as one for U+202E,
# into the characters they stand for, and two raise however errors are handled (as in imap.py).
_UNSAFE_CODECS = frozenset({"raw-unicode-escape", "unicode-escape", "idna", "undefined"})

# What a plain-text body's web address looks like, and what may end one but isn't part of it.
_URL = re.compile(r"\bhttps?://[^\s<>\"'`]+", re.IGNORECASE)
_TRAILING = ".,;:!?*"
_CLOSERS = {")": "(", "]": "[", "}": "{"}

# A link's marker in a body's text, as the cut there finds the last one shown.
_MARKER = re.compile(r"\[([0-9]{1,6})\]")

# The lines a fold starts or ends at: "On Tue, Sep 1, 2026 at 9:00 AM Dana <d@x> wrote:", which a
# client may wrap after the date; and a signature's separator, "-- ".
_ATTRIBUTION_START = re.compile(r"\s*On\s", re.IGNORECASE)
_ATTRIBUTION_END = re.compile(r"\bwrote:\s*\Z", re.IGNORECASE)

# What WHATWG's URL parser takes out of a URL before reading it: C0 controls and spaces at either
# end, and every tab and line break.
_URL_EDGES = "".join(chr(code) for code in range(0x21))
_URL_BREAKS = re.compile(r"[\t\n\r]")
# What a URL's host may hold once decoded and in ASCII: RFC 3986's reg-name without escapes, or
# an IP literal in brackets.
_HOST = re.compile(r"[A-Za-z0-9._~!$&'()*+,;=-]+|\[[0-9A-Fa-f:.]+(?:%25[A-Za-z0-9._~-]+)?\]")
# What stays as it is in a URL's path, query and fragment: RFC 3986's reserved and unreserved
# characters, but "#", and the % of an escape. Anything else is percent-encoded, so the URL that
# opens is printable ASCII.
_URL_SAFE = "!$&'()*+,/:;=?@[]~%"


class Fold(StrEnum):
    """What a fold hides."""

    QUOTE = "quote"  # quoted lines, with the "On … wrote:" line before them
    SIGNATURE = "signature"  # the lines from a "-- " separator on


class Part(StrEnum):
    """Which part a body comes from."""

    PLAIN = "plain"
    HTML = "html"
    NONE = "none"  # the message has no text to show


@dataclass(frozen=True, slots=True)
class Block:
    """A run of a body's lines: shown as they are, or folded.

    Attributes:
        lines: The lines. Untrusted text (D20).
        fold: What a folded block hides; None for text shown as it is.
    """

    lines: tuple[str, ...]
    fold: Fold | None = None

    @property
    def text(self) -> str:
        """The lines, joined."""
        return "\n".join(self.lines)


@dataclass(frozen=True, slots=True)
class Link:
    """A link in a body: its number, which its marker and the keys use, and its target.

    Attributes:
        number: From 1, in the order the body first names each target.
        url: The target, as the mail gives it. Untrusted text: :func:`link_target` gives the
            URL it opens.
        texts: The text of each link to it, from HTML, each once; none for an address in plain
            text. Link safety (#21) compares them with the target. Untrusted text.
    """

    number: int
    url: str
    texts: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Attachment:
    """A part of a message besides its text: a file, an inline image, or an attached message.

    Attributes:
        number: From 1, in the message's order.
        name: Its file name as the mail gives it, decoded, or None. Untrusted text.
        file_name: The name to save it under: its own, when that is a plain file name once
            made safe to print, else one made up from its number and type.
        content_type: Its MIME type, such as ``application/pdf``.
        size: Its size in bytes once decoded; None for an attached message.
        inline: Whether it is shown in the message's place (``inline``), rather than attached.
        content_id: Its Content-ID, without the angle brackets, which an HTML body's
            ``cid:`` images name; or None. Untrusted text.
        path: Where the part is: each level's index, from the message down.
    """

    number: int
    name: str | None
    file_name: str
    content_type: str
    size: int | None
    inline: bool
    content_id: str | None
    path: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class Headers:
    """The headers the reader shows: From, To, Cc, Date and Subject.

    Every text field is untrusted (D20). Each mailbox is a display name (or None) and an
    address (or None).

    Attributes:
        sender: The From mailboxes.
        to: The To mailboxes.
        cc: The Cc mailboxes.
        date: The Date header, the sender's own claim (D18), in Unix seconds, or None.
        subject: The subject, or None.
    """

    sender: tuple[tuple[str | None, str | None], ...] = ()
    to: tuple[tuple[str | None, str | None], ...] = ()
    cc: tuple[tuple[str | None, str | None], ...] = ()
    date: int | None = None
    subject: str | None = None


@dataclass(frozen=True, slots=True)
class Rendered:
    """What the reader shows of a message.

    Attributes:
        headers: Its headers.
        blocks: Its body, folds and all; none when it has no text.
        links: Its links, by number.
        attachments: Its other parts.
        shown: Which part the body comes from.
        truncated: Whether the body was cut at :data:`MAX_SHOWN` characters, or its HTML at
            :data:`MAX_HTML`.
    """

    headers: Headers
    blocks: tuple[Block, ...] = ()
    links: tuple[Link, ...] = ()
    attachments: tuple[Attachment, ...] = ()
    shown: Part = Part.NONE
    truncated: bool = False


class AttachmentError(Exception):
    """An attachment can't be saved where asked: the message says why, for the user."""


# --- Parsing ------------------------------------------------------------------------------------


def parse(raw: bytes) -> EmailMessage:
    """Parse a message's bytes, never failing.

    Args:
        raw: The bytes, as the server sent them.

    Returns:
        The message; its headers alone when it nests its parts too deeply for the parser.
    """
    try:
        message = email.message_from_bytes(raw, policy=policy.default)
    except RecursionError:
        # The parser recurses once a level, and a crafted message can nest a thousand.
        logger.debug("a message nests its parts too deeply to read; reading its headers alone")
        message = email.parser.BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    return cast(EmailMessage, message)  # policy.default always makes one.


def _walk(message: Message) -> Iterator[tuple[Message, tuple[int, ...]]]:
    """Walk a message's parts in order, without recursion: not into an attached message, which
    is one part, and down to :data:`MAX_PART_DEPTH` levels.

    Yields:
        Each part, the message itself first, with its path.
    """
    stack: list[tuple[Message, tuple[int, ...]]] = [(message, ())]
    while stack:
        part, path = stack.pop()
        yield part, path
        if len(path) >= MAX_PART_DEPTH or part.get_content_maintype() != "multipart":
            continue
        children = part.get_payload()
        if isinstance(children, list):
            stack.extend(
                (child, (*path, index))
                for index, child in reversed(list(enumerate(children)))
                if isinstance(child, Message)
            )


def _part_at(message: Message, path: Sequence[int]) -> Message | None:
    """Find a part by its path, or None if the message has no such part."""
    part = message
    for index in path:
        children = part.get_payload()
        if not isinstance(children, list) or not 0 <= index < len(children):
            return None
        part = children[index]
        if not isinstance(part, Message):
            return None
    return part


def _codec(charset: str | None) -> str | None:
    """Name the codec for a charset that mail names, or None when it's missing, unknown, or one
    that mustn't be used: one that decodes escape sequences, or raises however errors are
    handled."""
    if not charset:
        return None
    name = charset.partition("*")[0].strip()  # RFC 2231 may name a language: utf-8*en.
    if not name or not name.isascii():
        return None
    try:
        codec = codecs.lookup(name).name
    except LookupError, ValueError:
        return None
    return None if codec in _UNSAFE_CODECS else codec


def decode(data: bytes, charset: str | None) -> str:
    """Decode a text part's bytes, with fallbacks, never failing.

    The charset the part names is tried first, then UTF-8. Text said to be ISO-8859-1 is read
    as Windows-1252, as browsers read it; and Windows-1252 is the fallback for text said to be
    UTF-8 or ASCII, or not said to be anything, which is how mislabeled mail usually is. What
    none of those decode is read in the charset named, or UTF-8, with U+FFFD for each byte
    that can't be read. An unpaired surrogate, which UTF-7 can decode to, becomes U+FFFD too.

    Args:
        data: The bytes, transfer encoding removed.
        charset: The charset the part names, or None.

    Returns:
        The text. Untrusted (D20).
    """
    codec = _codec(charset)
    if codec == "iso8859-1":
        candidates = ["cp1252", "iso8859-1"]
    elif codec in (None, "ascii", "utf-8"):
        candidates = ["utf-8", "cp1252"]
    else:
        candidates = [codec, "utf-8"]
    for candidate in candidates:
        try:
            return replace_surrogates(data.decode(candidate))
        except UnicodeError, LookupError:
            continue
    try:
        return replace_surrogates(data.decode(codec or "utf-8", "replace"))
    except UnicodeError, LookupError:  # Not a text encoding after all.
        return data.decode("utf-8", "replace")


def _text_of(part: Message) -> str:
    """Decode a text part's payload by its charset (:func:`decode`)."""
    try:
        payload = part.get_payload(decode=True)
    except Exception:  # A malformed part: the stdlib can raise almost anything.
        logger.debug("a text part's payload couldn't be read")
        return ""
    if not isinstance(payload, bytes):
        return ""
    try:
        charset = part.get_content_charset()
    except Exception:  # A malformed Content-Type.
        charset = None
    return decode(payload, charset)


# --- Headers ------------------------------------------------------------------------------------


def _mailboxes(message: Message, name: str) -> tuple[tuple[str | None, str | None], ...]:
    """Read an address header's mailboxes, as their names and addresses; none if it's missing
    or can't be read."""
    try:
        header = message.get(name)
        addresses = () if header is None else header.addresses
        return tuple(
            (
                replace_surrogates(address.display_name) or None,
                replace_surrogates(address.addr_spec) or None,
            )
            for address in addresses
        )
    except Exception:  # A malformed header: the stdlib can raise almost anything.
        logger.debug("a %s header couldn't be read", name)
        return ()


def _headers(message: Message) -> Headers:
    """Read the headers the reader shows."""
    try:
        value = message.get("subject")
        subject = None if value is None else replace_surrogates(" ".join(str(value).split()))
    except Exception:  # A malformed header.
        subject = None
    date = None
    try:
        header = message.get("date")
        moment = None if header is None else header.datetime
        if moment is not None:
            if moment.utcoffset() is None:  # No zone: taken as UTC, as the search index does.
                moment = moment.replace(tzinfo=UTC)
            date = int(moment.timestamp())
    except Exception:  # A malformed date.
        date = None
    return Headers(
        sender=_mailboxes(message, "from"),
        to=_mailboxes(message, "to"),
        cc=_mailboxes(message, "cc"),
        date=date,
        subject=subject,
    )


# --- Links --------------------------------------------------------------------------------------


class _Links:
    """A body's links, numbered by target as they are found, up to :data:`MAX_LINKS`."""

    def __init__(self) -> None:
        self._numbers: dict[str, int] = {}
        self._urls: list[str] = []
        self._texts: list[dict[str, None]] = []  # A dict, for its order and its quick lookup.

    def add(self, url: str, text: str = "") -> int | None:
        """Number a link's target, the same as before for a target seen already.

        Args:
            url: The target, as the mail gives it.
            text: The link's text, if any.

        Returns:
            Its number; None for a new target once :data:`MAX_LINKS` are numbered.
        """
        key = _URL_BREAKS.sub("", url.strip(_URL_EDGES))
        number = self._numbers.get(key)
        if number is None:
            if len(self._urls) >= MAX_LINKS:
                return None
            number = self._numbers[key] = len(self._urls) + 1
            self._urls.append(url)
            self._texts.append({})
        if text:
            self._texts[number - 1].setdefault(text)
        return number

    def links(self) -> tuple[Link, ...]:
        """Every link, by number."""
        return tuple(
            Link(number, url, tuple(texts))
            for number, (url, texts) in enumerate(zip(self._urls, self._texts, strict=True), 1)
        )


#: The HTML elements that break a line: a link left open ends at the end of one.
_BLOCK_TAGS = frozenset(
    "address article aside blockquote body br dd div dl dt fieldset figcaption figure footer "
    "form h1 h2 h3 h4 h5 h6 header hr html li main nav ol p pre section table td th tr ul".split()
)


class _Anchors(HTMLParser):
    """Finds where each ``<a href>`` of an HTML part ends, its target and its text.

    A link ends at its ``</a>``; one left open ends where the next starts, at the end of a block
    that holds it, or at the end of the part.
    """

    def __init__(self, html: str) -> None:
        super().__init__(convert_charrefs=True)
        self.found: list[tuple[int, str, str]] = []  # Where its marker goes, target, text.
        self._starts = [0, *(match.end() for match in re.finditer("\n", html))]
        self._open: tuple[str, list[str]] | None = None
        self.feed(html)
        self.close()
        self._end(len(html))

    def _offset(self) -> int:
        """Where the construct being handled starts, as an index into the part's text."""
        line, column = self.getpos()
        return self._starts[line - 1] + column

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        self._end(self._offset())
        href = next((value for name, value in attrs if name == "href" and value), None)
        if href is not None and href.strip(_URL_EDGES) and not href.strip().startswith("#"):
            self._open = (href, [])

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" or tag in _BLOCK_TAGS:
            self._end(self._offset())

    def handle_data(self, data: str) -> None:
        if self._open is not None:
            self._open[1].append(data)

    def _end(self, offset: int) -> None:
        """End the open link, if any, with its marker at an offset."""
        if self._open is not None:
            href, parts = self._open
            self._open = None
            self.found.append((offset, href, " ".join("".join(parts).split())))


def _mark_links(html: str, links: _Links) -> str:
    """Number an HTML part's links, putting each one's marker after its text.

    Returns:
        The HTML with the markers in it.
    """
    try:
        found = _Anchors(html).found
    except Exception:  # html.parser shouldn't raise, but a body must render all the same.
        logger.debug("an HTML part's links couldn't be read")
        return html
    pieces = []
    last = 0
    for offset, href, text in found:
        number = links.add(href, text)
        if number is not None:
            pieces += [html[last:offset], f" [{number}]"]
            last = offset
    pieces.append(html[last:])
    return "".join(pieces)


def _mark_plain_links(text: str, links: _Links) -> str:
    """Number a plain-text body's web addresses, each marker after its address."""

    def marked(match: re.Match[str]) -> str:
        url = match.group()
        # Strip what ends the address but isn't part of it, counting brackets once, not again
        # for each character stripped: an address can be followed by 200,000 of them.
        opened = {closer: url.count(opener) for closer, opener in _CLOSERS.items()}
        closed = {closer: url.count(closer) for closer in _CLOSERS}
        end = len(url)
        while end:
            last = url[end - 1]
            if last in _CLOSERS and opened[last] < closed[last]:
                closed[last] -= 1
            elif last not in _TRAILING:
                break
            end -= 1
        url, rest = url[:end], url[end:]
        if "://" not in url or url.endswith("://"):
            return match.group()
        number = links.add(url)
        return match.group() if number is None else f"{url} [{number}]{rest}"

    return _URL.sub(marked, text)


def link_target(url: str) -> str | None:
    """Give the URL a link opens: the one to show for confirmation, and to open.

    Only http and https links open (docs/PLAN.md §6.1). Like a browser, it takes out the spaces
    and control characters at either end of the URL, and every tab and line break in it. Its
    host is put in ASCII, punycode for a name in another script, and every character of its
    path, query and fragment that isn't printable ASCII, or can't stand in a URL, is
    percent-encoded. So the result is printable ASCII, and what it shows is where it goes.

    Args:
        url: A link's target, as the mail gives it.

    Returns:
        The URL to open, or None when the link isn't a web link, or its host can't be read.
    """
    text = _URL_BREAKS.sub("", url.strip(_URL_EDGES))
    try:
        parts = urlsplit(text)
    except ValueError:  # Such as an unclosed bracket in the host.
        return None
    scheme = parts.scheme.lower()
    if scheme not in WEB_SCHEMES:
        return None
    userinfo, at, host_port = parts.netloc.rpartition("@")
    host, port = host_port, ""
    if not host_port.startswith("["):
        host, colon, port = host_port.rpartition(":")
        if not colon:
            host, port = host_port, ""
    elif "]:" in host_port:
        host, _, port = host_port.rpartition(":")
    if port and not port.isdigit():
        return None
    try:
        if not host.startswith("[") and "%" in host:
            # A browser reads %65 in a host as "e", so the host shown is the decoded one.
            host = unquote(host, errors="strict")
        host = ".".join(
            label if label.isascii() else label.encode("idna").decode("ascii")
            for label in host.split(".")
        )
    except UnicodeError:  # A label IDNA can't encode, or an escape that isn't UTF-8.
        return None
    if not _HOST.fullmatch(host):
        return None
    netloc = (quote(userinfo, safe=_URL_SAFE.replace("@", "")) + at if at else "") + host
    netloc += f":{port}" if port else ""
    path, query, fragment = (
        quote(component, safe=_URL_SAFE) for component in (parts.path, parts.query, parts.fragment)
    )
    return urlunsplit((scheme, netloc, path, query, fragment))


# --- HTML to text -------------------------------------------------------------------------------


class _PlainHtml(HTMLParser):
    """The fallback reader of HTML, for what inscriptis can't make out: its text, a line break
    for each block, without scripts, styles or the head, and which lines are quoted."""

    _HIDDEN = frozenset({"head", "script", "style", "template", "title"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lines: list[tuple[str, bool]] = []
        self._line: list[str] = []
        self._hidden = 0
        self._quoted = 0
        self._line_quoted = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._HIDDEN:
            self._hidden += 1
        elif tag in _BLOCK_TAGS:
            self._break()
            if tag == "blockquote":
                self._quoted += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in self._HIDDEN:
            self._hidden = max(0, self._hidden - 1)
        elif tag in _BLOCK_TAGS:
            self._break()
            if tag == "blockquote":
                self._quoted = max(0, self._quoted - 1)

    def handle_data(self, data: str) -> None:
        if self._hidden:
            return
        if not self._line:
            self._line_quoted = self._quoted > 0
        self._line.append(data)

    def _break(self) -> None:
        text = " ".join("".join(self._line).split())
        if text:
            self.lines.append((text, self._line_quoted))
        self._line = []

    def close(self) -> None:
        super().close()
        self._break()


@dataclass(frozen=True, slots=True)
class _Converted:
    """An HTML part as text: its lines, whether each is quoted, and whether text was cut off
    after them, as past :data:`MAX_SHOWN` characters."""

    lines: list[str]
    quoted: list[bool]
    cut: bool = False


def _convert(html: str) -> _Converted:
    """Turn an HTML part into lines of text, marking those inside a ``<blockquote>``.

    inscriptis does it; when it fails, or makes nothing of HTML that has text, as for elements
    nested past libxml2's limit, :class:`_PlainHtml` does.
    """
    # lxml can't take control characters or lone surrogates, and none is drawn anyway (D20).
    cleaned = safe_text(html)
    text, spans = "", []
    try:
        converted = get_annotated_text(cleaned, _LAYOUT) or {}
        text = converted.get("text", "")
        spans = sorted(
            (begin, end) for begin, end, label in converted.get("label", ()) if label == _QUOTE
        )
    except Exception as error:  # A bug a message could trigger: the fallback reads it.
        logger.debug("inscriptis couldn't read an HTML part (%s)", type(error).__name__)
    if not text.strip():
        fallback = _PlainHtml()
        try:
            fallback.feed(cleaned)
            fallback.close()
        except Exception:  # html.parser shouldn't raise.
            logger.debug("an HTML part couldn't be read")
        if fallback.lines:
            return _Converted([line for line, _ in fallback.lines], [q for _, q in fallback.lines])
        return _Converted([], [])
    # A line is quoted when a blockquote's span holds its start. The lines and the spans, by
    # where they begin, are swept once together: the furthest any span begun so far reaches.
    lines, quoted = [], []
    start = reach = index = 0
    for line in text[: MAX_SHOWN + 1].split("\n"):  # No more is shown.
        while index < len(spans) and spans[index][0] <= start:
            reach = max(reach, spans[index][1])
            index += 1
        lines.append(line.rstrip())
        quoted.append(start < reach and bool(line.strip()))
        start += len(line) + 1
    # Said here, as the lines are measured without their trailing spaces, which every table
    # row ends in: they could fit once stripped though the text went on.
    return _Converted(lines, quoted, cut=bool(text[MAX_SHOWN + 1 :].strip()))


def html_text(html: str) -> str:
    """Turn an HTML part into plain text, for the search index: no markers, nothing folded.

    Args:
        html: The part's text.

    Returns:
        Its text, or what the fallback reader makes of it, at most as much as the index keeps.
    """
    cleaned = safe_text(html[:MAX_HTML])
    try:
        text = get_text(cleaned, _INDEXED)
    except Exception as error:  # A bug a message could trigger: the fallback reads it.
        logger.debug("inscriptis couldn't read an HTML part (%s)", type(error).__name__)
        text = ""
    if text.strip():
        return text[:MAX_BODY_TEXT]
    fallback = _PlainHtml()
    try:
        fallback.feed(cleaned)
        fallback.close()
    except Exception:  # html.parser shouldn't raise.
        return ""
    return "\n".join(line for line, _ in fallback.lines)[:MAX_BODY_TEXT]


def read_document(raw: bytes) -> Document:
    """Read what a message's bytes say for the search index, its HTML parts' text included.

    The reader that :func:`~mail_archive.core.search.index_vault` takes with
    :attr:`~mail_archive.core.search.BodyText.HTML`.

    Args:
        raw: The message's bytes.

    Returns:
        What it says.
    """
    return search.read_document(raw, html=html_text)


# --- Folds --------------------------------------------------------------------------------------


def fold(lines: Sequence[str], quoted: Sequence[bool] | None = None) -> tuple[Block, ...]:
    """Fold a body's quotes and signature, as the reader, the thread view and the chat view do.

    A quote is a run of quoted lines, with the blank lines between them: lines that start with
    ``>``, or that ``quoted`` marks, as an HTML part's ``<blockquote>`` does. The "On … wrote:"
    line just before a quote joins it, and so does the line before that one when the client
    wrapped the attribution after its first words. A signature runs from a ``-- `` line, not in
    a quote, to the next quote or the end. Blank lines at either end of a block are dropped, and
    a run of them becomes one.

    Args:
        lines: The body's lines. Untrusted text.
        quoted: Which lines are quoted, besides those that start with ``>``; one per line.

    Returns:
        The body's blocks, in order: text, and the folds between.
    """
    kept: list[str] = []
    marks: list[bool] = []
    for index, line in enumerate(lines):
        if not line.strip() and (not kept or not kept[-1].strip()):
            continue
        kept.append(line)
        marks.append(bool(quoted[index]) if quoted is not None and index < len(quoted) else False)
    while kept and not kept[-1].strip():
        kept.pop()
        marks.pop()
    count = len(kept)
    is_quote = [marks[i] or kept[i].lstrip().startswith(">") for i in range(count)]
    kinds: list[Fold | None] = [None] * count
    index = 0
    while index < count:
        if not is_quote[index]:
            index += 1
            continue
        end = index
        while end < count:
            if is_quote[end]:
                end += 1
                continue
            following = next((i for i in range(end, count) if kept[i].strip()), None)
            if kept[end].strip() or following is None or not is_quote[following]:
                break
            end += 1
        start = index
        before = start - 1
        while before >= 0 and not kept[before].strip():
            before -= 1
        if before >= 0 and kinds[before] is None and _ATTRIBUTION_END.search(kept[before]):
            start = before
            if (
                not _ATTRIBUTION_START.match(kept[before])
                and before > 0
                and kinds[before - 1] is None
                and _ATTRIBUTION_START.match(kept[before - 1])
            ):
                start = before - 1
        kinds[start:end] = [Fold.QUOTE] * (end - start)
        index = end
    separator = next(
        (i for i in range(count) if kinds[i] is None and kept[i].strip() == "--"), None
    )
    if separator is not None:
        end = separator
        while end < count and kinds[end] is None:
            end += 1
        kinds[separator:end] = [Fold.SIGNATURE] * (end - separator)
    blocks: list[Block] = []
    start = 0
    for index in range(1, count + 1):
        if index == count or kinds[index] != kinds[start]:
            run = kept[start:index]
            while run and not run[-1].strip():
                run.pop()
            while run and not run[0].strip():
                run.pop(0)
            if run:
                blocks.append(Block(tuple(run), kinds[start]))
            start = index
    return tuple(blocks)


# --- Rendering ----------------------------------------------------------------------------------


def _body(message: EmailMessage, prefer_html: bool) -> tuple[Message, tuple[int, ...]] | None:
    """Pick the part to show: the best plain or HTML part, as ``get_body()`` picks it, else the
    first inline text part.

    Returns:
        The part and its path, or None when the message has no text.
    """
    preference = ("html", "plain") if prefer_html else ("plain", "html")
    try:
        chosen = message.get_body(preferencelist=preference)
    except Exception:  # Too deep to search, or malformed: the first text part will do.
        chosen = None
    first = None
    for part, path in _walk(message):
        if chosen is not None and part is chosen:
            return part, path
        if first is None and part.get_content_maintype() == "text":
            try:
                disposition = part.get_content_disposition()
            except Exception:  # A malformed header.
                disposition = None
            if disposition != "attachment":
                first = (part, path)
    return first


def _alternatives(message: Message, path: tuple[int, ...]) -> tuple[int, ...] | None:
    """Find the path of the ``multipart/alternative`` closest above a part, or None."""
    for depth in range(len(path) - 1, -1, -1):
        above = _part_at(message, path[:depth])
        if above is not None and above.get_content_type() == "multipart/alternative":
            return path[:depth]
    return None


_EXTENSIONS = {
    "application/pdf": ".pdf",
    "application/zip": ".zip",
    "image/gif": ".gif",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "message/rfc822": ".eml",
    "text/calendar": ".ics",
    "text/html": ".html",
    "text/plain": ".txt",
}


def unsafe_name(name: str) -> str | None:
    """Say why a file name can't be saved under as it is, if it can't.

    A name must be a plain file name: not empty, not ``.`` or ``..``, without ``/`` or ``\\``,
    which could reach another directory, such as ``../../x``, and nothing that prints otherwise
    than it is, such as a control character or a bidirectional control (D20); and at most
    :data:`MAX_NAME_BYTES` bytes.

    Args:
        name: The name.

    Returns:
        Why not, in a few words; None when it can be used.
    """
    if not name.strip():
        return "it's empty"
    if name in (".", "..") or "/" in name or "\\" in name:
        return "it names a path, not a file"
    if "\0" in name or safe_line(name) != name:
        return "it holds characters that can't be shown"
    if len(name.encode("utf-8", "surrogatepass")) > MAX_NAME_BYTES:
        return f"it's longer than {MAX_NAME_BYTES} bytes"
    return None


def _file_name(name: str | None, number: int, content_type: str) -> str:
    """The name to save an attachment under: its own, made safe to print, if that is a plain
    file name; else ``attachment-<number>`` with its type's extension. A name that names a path,
    such as ``../../x``, is never used, even in part."""
    if name is not None and "/" not in name and "\\" not in name:
        shown = " ".join(safe_line(name).split())
        if unsafe_name(shown) is None:
            return shown
    return f"attachment-{number}{_EXTENSIONS.get(content_type, '')}"


def _size(part: Message) -> int | None:
    """A leaf part's size once decoded, or None for an attached message."""
    if part.get_content_maintype() == "message":
        return None
    payload = part.get_payload()
    if not isinstance(payload, str):
        return None
    try:
        encoding = str(part.get("content-transfer-encoding", "")).strip().lower()
    except Exception:  # A malformed header.
        encoding = ""
    if encoding == "base64":
        # Counted without decoding: each four characters of the alphabet hold three bytes.
        characters = len(payload) - sum(payload.count(c) for c in "\r\n =\t")
        return characters * 3 // 4
    try:
        data = part.get_payload(decode=True)
    except Exception:  # A malformed part.
        return None
    return len(data) if isinstance(data, bytes) else None


def _attachments(message: Message, body: tuple[int, ...] | None) -> tuple[Attachment, ...]:
    """List every part but the body and the other text versions of it."""
    versions = None if body is None else _alternatives(message, body)
    found: list[Attachment] = []
    for part, path in _walk(message):
        if part.get_content_maintype() == "multipart" or (body is not None and path == body):
            continue
        try:
            disposition = part.get_content_disposition()
        except Exception:  # A malformed header.
            disposition = None
        content_type = part.get_content_type()
        if (
            versions is not None
            and path[: len(versions)] == versions
            and part.get_content_maintype() == "text"
            and disposition != "attachment"
        ):
            continue  # Another version of the text shown, such as its HTML.
        try:
            name = part.get_filename()
        except Exception:  # A malformed parameter.
            name = None
        name = replace_surrogates(name) if name else None
        try:
            content_id = part.get("content-id")
            content_id = str(content_id).strip().strip("<>").strip() if content_id else None
        except Exception:  # A malformed header.
            content_id = None
        number = len(found) + 1
        found.append(
            Attachment(
                number=number,
                name=name,
                file_name=_file_name(name, number, content_type),
                content_type=content_type,
                size=_size(part),
                inline=disposition == "inline" or (disposition is None and content_id is not None),
                content_id=replace_surrogates(content_id) if content_id else None,
                path=path,
            )
        )
    return tuple(found)


def render(raw: bytes, *, prefer_html: bool = False) -> Rendered:
    """Read a message for the reader: its headers, its body with links numbered and quotes and
    signature folded, and its attachments.

    Args:
        raw: The message's bytes, as the server sent them.
        prefer_html: Show the HTML part, when there is one, rather than the plain text.

    Returns:
        What the reader shows. Untrusted text throughout (D20).
    """
    message = parse(raw)
    headers = _headers(message)
    chosen = _body(message, prefer_html)
    links = _Links()
    blocks: tuple[Block, ...] = ()
    kept: list[str] = []
    shown = Part.NONE
    truncated = False
    if chosen is not None:
        part, _ = chosen
        text = _text_of(part)
        if part.get_content_subtype() == "html":
            shown = Part.HTML
            converted = _convert(_mark_links(text[:MAX_HTML], links))
            truncated = len(text) > MAX_HTML or converted.cut
            lines, quoted = converted.lines, converted.quoted
        else:
            shown = Part.PLAIN
            plain = text.replace("\r\n", "\n")
            truncated = len(plain) > MAX_SHOWN
            # Cut first: no more is shown, so no more is searched for addresses.
            lines = _mark_plain_links(plain[:MAX_SHOWN], links).split("\n")
            quoted = None
        length = 0
        for line in lines:
            if length + len(line) > MAX_SHOWN:
                truncated = True
                break
            kept.append(line)
            length += len(line) + 1
        blocks = fold(kept, None if quoted is None else quoted[: len(kept)])
    listed = links.links()
    if truncated:  # Links are numbered in order: past the last marker shown, none shows.
        shown_numbers = (int(n) for line in kept for n in _MARKER.findall(line))
        listed = listed[: max((n for n in shown_numbers if n <= len(listed)), default=0)]
    return Rendered(
        headers=headers,
        blocks=blocks,
        links=listed,
        attachments=_attachments(message, None if chosen is None else chosen[1]),
        shown=shown,
        truncated=truncated,
    )


# --- Saving attachments -------------------------------------------------------------------------


def attachment_data(raw: bytes, attachment: Attachment) -> bytes:
    """Read an attachment's bytes, transfer encoding removed.

    An attached message is written out again from what was parsed, as close to its bytes as
    the stdlib's generator gets.

    Args:
        raw: The message's bytes.
        attachment: One of its attachments, from :func:`render`.

    Returns:
        The bytes.

    Raises:
        AttachmentError: If the message has no such part, or an attached message nests too
            deeply to write out.
    """
    part = _part_at(parse(raw), attachment.path)
    if part is None:
        raise AttachmentError("the message has no such attachment")
    if part.get_content_maintype() == "message":
        inner = part.get_payload()
        messages = inner if isinstance(inner, list) else []
        exact = policy.default.clone(refold_source="none", linesep="\r\n")
        try:
            return b"".join(
                each.as_bytes(policy=exact) for each in messages if isinstance(each, Message)
            )
        except RecursionError:
            raise AttachmentError("the attached message nests too deeply to save") from None
        except Exception as error:  # A malformed message the generator can't write.
            raise AttachmentError(f"the attached message can't be written ({error})") from None
    try:
        data = part.get_payload(decode=True)
    except Exception as error:  # A malformed part.
        raise AttachmentError(f"the attachment can't be decoded ({error})") from None
    return data if isinstance(data, bytes) else b""


def save_attachment(data: bytes, directory: Path, name: str) -> Path:
    """Save an attachment's bytes to a new file, and never over one.

    The name must be a plain file name (:func:`unsafe_name`), which refuses ``../../x``: the
    directory is the user's choice, and the name can't take the file anywhere else. The file
    is made with ``O_CREAT | O_EXCL | O_NOFOLLOW``, so a file already there, or a symbolic link,
    is never written through or replaced; it is readable by the user alone. A file that can't
    be written in full is removed, as it was made here.

    Args:
        data: The bytes.
        directory: Where to save them: a directory that exists. It isn't made.
        name: The file's name.

    Returns:
        The file's path.

    Raises:
        AttachmentError: If the name isn't a plain file name, the directory isn't there, a
            file has the name already, or the file can't be written. The message names the
            file safely (D20).
    """
    why = unsafe_name(name)
    if why is not None:
        raise AttachmentError(f"can't save under {safe_line(name)!r}: {why}")
    path = directory / name
    shown = safe_line(str(path))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
    except FileExistsError:
        raise AttachmentError(f"{shown} is there already, and was left as it is") from None
    except OSError as error:
        raise AttachmentError(f"can't save {shown}: {error.strerror or error}") from None
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(data)
    except BaseException as error:
        path.unlink(missing_ok=True)
        if isinstance(error, OSError):
            raise AttachmentError(f"can't save {shown}: {error.strerror or error}") from None
        raise
    return path


def free_path(directory: Path, file_name: str) -> Path:
    """Suggest where to save a file in a directory: its name, or the first of ``name (2).ext``,
    ``name (3).ext`` and so on that no file has.

    Args:
        directory: The directory.
        file_name: The name wanted, a plain file name.

    Returns:
        The path; saving there still never replaces a file that appears meanwhile.
    """
    path = directory / file_name
    stem, dot, extension = file_name.rpartition(".")
    if not stem:
        stem, dot, extension = file_name, "", ""
    number = 2
    while path.exists() or path.is_symlink():
        path = directory / f"{stem} ({number}){dot}{extension}"
        number += 1
    return path
