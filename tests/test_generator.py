"""Tests for the synthetic mail generator."""

import email
import hashlib
import html
import ipaddress
import os
import re
import struct
import subprocess
import sys
import unicodedata
import zlib
from collections import Counter
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, timedelta
from email import policy
from email.message import EmailMessage
from functools import cache
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from mail_archive.core.text import safe_line, safe_text
from mail_archive.demo import generator
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.generator import (
    BROKEN_CASES,
    DEEP_NESTING,
    DEFAULT_END,
    EDGE_CASES,
    LARGE_ATTACHMENT_SIZE,
    MIN_SIZE,
    AccountShape,
    GeneratedMessage,
    account_spec,
    generate,
)

SEED = 2026
SIZE = 1_000
SYSTEM_FLAGS = {"\\Answered", "\\Draft", "\\Flagged", "\\Seen"}
DOCUMENTATION_NETWORKS = [
    ipaddress.ip_network(network)
    for network in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")
]
ROOT = Path(__file__).resolve().parents[1]
# The bidirectional controls: LRE, RLE, PDF, LRO and RLO, then LRI, RLI, FSI and PDI. Made from
# their code points, so none sits in this file.
BIDI = [chr(code) for code in (*range(0x202A, 0x202F), *range(0x2066, 0x206A))]

type Parsed = tuple[tuple[GeneratedMessage, EmailMessage], ...]


def parse(raw: bytes) -> EmailMessage:
    """Parse raw bytes the way the app will, with ``policy.default``."""
    message = email.message_from_bytes(raw, policy=policy.default)
    assert isinstance(message, EmailMessage)
    return message


@cache
def corpus_of(shape: AccountShape) -> tuple[GeneratedMessage, ...]:
    return tuple(generate(shape, seed=SEED, size=SIZE))


@cache
def parsed_of(shape: AccountShape) -> Parsed:
    return tuple((message, parse(message.raw)) for message in corpus_of(shape))


@pytest.fixture(params=list(AccountShape), ids=str)
def shape(request: pytest.FixtureRequest) -> AccountShape:
    return request.param


@pytest.fixture
def corpus(shape: AccountShape) -> tuple[GeneratedMessage, ...]:
    return corpus_of(shape)


@pytest.fixture
def parsed(shape: AccountShape) -> Parsed:
    return parsed_of(shape)


#: Deeper than this, a message's parts nest further than a reader should follow, as deep as
#: Dovecot parses one (search.MAX_PART_DEPTH).
MAX_DEPTH = 100


def depth(message: EmailMessage) -> int:
    """Count how many levels a message's parts nest below it, without recursion."""
    deepest, stack = 0, [(message, 0)]
    while stack:
        part, level = stack.pop()
        deepest = max(deepest, level)
        if part.is_multipart():
            stack += [(child, level + 1) for child in part.get_payload()]
    return deepest


def problems(raw: bytes) -> list[str]:
    """List every way a message fails to parse or decode cleanly under ``policy.default``, or
    nests its parts deeper than a reader should follow."""
    message = parse(raw)
    found = [f"nests {depth(message)} levels deep"] if depth(message) > MAX_DEPTH else []
    for part in message.walk():
        found += [f"defect {type(defect).__name__}" for defect in part.defects]
        for name, value in part.items():
            found += [f"{name}: {type(defect).__name__}" for defect in value.defects]
            if "\N{REPLACEMENT CHARACTER}" in str(value):
                found.append(f"{name}: undecodable")
        if part.is_multipart():
            continue
        try:
            part.get_content()
        except LookupError as error:
            found.append(f"LookupError: {error}")
            continue
        found += [f"defect {type(defect).__name__}" for defect in part.defects]
        if part.get_content_maintype() == "text":
            try:
                part.get_payload(decode=True).decode(part.get_content_charset("us-ascii"))
            except UnicodeDecodeError:
                found.append("strict decode fails")
    return found


def edge(parsed: Parsed, case: str) -> list[tuple[GeneratedMessage, EmailMessage]]:
    found = [pair for pair in parsed if pair[0].case == case]
    assert found, f"no {case} message"
    return found


def body(message: EmailMessage, kind: str = "plain") -> str:
    part = message.get_body(preferencelist=(kind,))
    assert part is not None, f"no text/{kind} part"
    return part.get_content()


def readable(message: EmailMessage) -> str:
    """Return a message's text, from its plain part, else its HTML with the tags removed."""
    part = message.get_body(preferencelist=("plain", "html"))
    assert part is not None
    text = part.get_content()
    if part.get_content_subtype() == "html":
        text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return " ".join(text.split())


def sender(message: EmailMessage) -> str:
    return message["From"].addresses[0].addr_spec


def registrable(host: str) -> str:
    """Approximate the registrable domain of an example.com or example.org host."""
    return ".".join(host.split(".")[-2:])


class Page(HTMLParser):
    """The links and images of an HTML part."""

    def __init__(self, markup: str) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self.images: list[dict[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []
        self.feed(markup)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name: value or "" for name, value in attrs}
        if tag == "a":
            self._href, self._text = values.get("href", ""), []
        elif tag == "img":
            self.images.append(values)

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._href is not None:
            self.links.append((self._href, "".join(self._text)))
            self._href = None


def links(message: EmailMessage) -> list[tuple[str, str]]:
    return Page(body(message, "html")).links


def digest(messages: Iterable[GeneratedMessage]) -> str:
    """Hash every field of every message, in order."""
    total = hashlib.sha256()
    for m in messages:
        fields = (m.folder, m.flags, m.internal_date.isoformat(), m.gm_msgid, m.gm_thrid)
        total.update(repr((*fields, m.gm_labels, m.case)).encode())
        total.update(hashlib.sha256(m.raw).digest())
    return total.hexdigest()


# Determinism.


def test_same_seed_gives_the_same_messages(shape: AccountShape) -> None:
    """Two runs with one seed agree on every field of every message."""
    first = list(generate(shape, seed=7, size=MIN_SIZE + 40))
    assert first == list(generate(shape, seed=7, size=MIN_SIZE + 40))


@pytest.mark.parametrize("hash_seed", ["0", "4242"])
def test_same_seed_gives_the_same_bytes_in_another_process(
    shape: AccountShape, hash_seed: str
) -> None:
    """Output doesn't depend on per-process state such as string hashing."""
    size = MIN_SIZE + 40
    code = (
        "from mail_archive.demo.generator import AccountShape, generate\n"
        "from tests.test_generator import digest\n"
        f"print(digest(generate(AccountShape({str(shape)!r}), seed=7, size={size})))\n"
    )
    environment = {**os.environ, "PYTHONHASHSEED": hash_seed}
    result = subprocess.run(  # noqa: S603 - runs this interpreter on code written above
        [sys.executable, "-c", code],
        capture_output=True,
        check=True,
        cwd=ROOT,
        env=environment,
        text=True,
    )
    assert result.stdout.strip() == digest(generate(shape, seed=7, size=size))


def test_different_seeds_give_different_messages(shape: AccountShape) -> None:
    """No message is shared between seeds, including a seed and its negation."""
    size = MIN_SIZE + 40
    one = {m.raw for m in generate(shape, seed=1, size=size)}
    assert one.isdisjoint(m.raw for m in generate(shape, seed=2, size=size))
    assert one.isdisjoint(m.raw for m in generate(shape, seed=-1, size=size))


def test_shapes_give_different_messages() -> None:
    """The two account shapes don't share messages for a seed."""
    gmail = {m.raw for m in generate(AccountShape.GMAIL, seed=1, size=MIN_SIZE)}
    assert gmail.isdisjoint(m.raw for m in generate(AccountShape.IMAP, seed=1, size=MIN_SIZE))


# Size, order and dates.


@pytest.mark.parametrize("size", [MIN_SIZE, MIN_SIZE + 1, 250])
def test_yields_exactly_size_messages_oldest_first(shape: AccountShape, size: int) -> None:
    """``size`` messages come out, in INTERNALDATE order."""
    dates = [m.internal_date for m in generate(shape, seed=3, size=size)]
    assert len(dates) == size
    assert dates == sorted(dates)


def test_size_below_the_minimum_is_rejected() -> None:
    """Every edge case needs its slot, so smaller sizes fail at once."""
    with pytest.raises(ValueError, match=str(MIN_SIZE)):
        generate(AccountShape.IMAP, seed=1, size=MIN_SIZE - 1)


def test_naive_end_is_rejected() -> None:
    """The end of the timeline needs a time zone."""
    with pytest.raises(ValueError, match="timezone-aware"):
        generate(AccountShape.IMAP, seed=1, size=MIN_SIZE, end=datetime(2026, 1, 1))


def test_dates_span_about_three_years_before_the_end(corpus: tuple[GeneratedMessage, ...]) -> None:
    """INTERNALDATEs are UTC, within the three years before the end, and use most of them."""
    dates = [m.internal_date for m in corpus]
    assert all(date.tzinfo is UTC and date.microsecond == 0 for date in dates)
    assert DEFAULT_END - timedelta(days=1096) <= min(dates)
    assert max(dates) < DEFAULT_END
    assert max(dates) - min(dates) > timedelta(days=2.5 * 365)


def test_end_moves_the_timeline() -> None:
    """Another end date moves every message to the three years before it."""
    end = datetime(2031, 6, 1, 12, 30, tzinfo=UTC)
    dates = [m.internal_date for m in generate(AccountShape.GMAIL, seed=1, size=100, end=end)]
    assert end - timedelta(days=1096) <= min(dates)
    assert max(dates) < end


def test_date_header_is_shortly_before_internaldate(parsed: Parsed) -> None:
    """The sender's Date comes before the server's INTERNALDATE, by under an hour."""
    for message, parsed_message in parsed:
        if message.case in BROKEN_CASES:
            continue
        sent = parsed_message["Date"].datetime
        assert message.internal_date - timedelta(hours=1) <= sent <= message.internal_date


# Parsing.


def test_every_message_parses_cleanly_except_the_broken_ones(
    corpus: tuple[GeneratedMessage, ...],
) -> None:
    """Only the listed broken cases register defects or fail to decode."""
    for message in corpus:
        found = problems(message.raw)
        if message.case in BROKEN_CASES:
            assert found, message.case
        else:
            assert not found, (message.case, found)


@pytest.mark.parametrize(
    ("case", "symptom"),
    [
        ("raw-8bit-headers", "UndecodableBytesDefect"),
        ("unknown-charset", "LookupError"),
        ("mislabeled-charset", "strict decode fails"),
        ("control-characters", "NonPrintableDefect"),
    ],
)
def test_broken_cases_break_as_documented(parsed: Parsed, case: str, symptom: str) -> None:
    """Each deliberately broken message fails in the way the module docstring says."""
    ((message, _),) = edge(parsed, case)
    assert any(symptom in problem for problem in problems(message.raw))


def test_wire_format(corpus: tuple[GeneratedMessage, ...]) -> None:
    """CRLF only, no NUL, no line over 998 octets, and 7-bit headers but for one case."""
    for message in corpus:
        raw = message.raw
        assert b"\x00" not in raw
        assert re.search(rb"(?<!\r)\n|\r(?!\n)", raw) is None
        assert max(len(line) for line in raw.split(b"\r\n")) <= 998
        head, separator, _ = raw.partition(b"\r\n\r\n")
        assert separator
        if message.case != "raw-8bit-headers":
            assert head.isascii()


def test_encoded_words_stay_within_76_characters(corpus: tuple[GeneratedMessage, ...]) -> None:
    """RFC 2047 limits a header line holding encoded words to 76 characters."""
    for message in corpus:
        for line in message.raw.partition(b"\r\n\r\n")[0].split(b"\r\n"):
            if b"=?" in line:
                assert len(line) <= 76, line


# Edge cases.


def test_module_docstring_lists_every_edge_case() -> None:
    """The docstring lists every edge case, and every broken one under its own heading."""
    doc = generator.__doc__ or ""
    for name in EDGE_CASES:
        assert f"``{name}``:" in doc
    broken = doc.partition("Deliberately broken")[2]
    for name in BROKEN_CASES:
        assert f"``{name}``:" in broken
    assert BROKEN_CASES <= EDGE_CASES.keys()


def test_every_edge_case_is_present(corpus: tuple[GeneratedMessage, ...]) -> None:
    """Each edge case appears, twice for the two that need a pair."""
    counts = Counter(m.case for m in corpus if m.case)
    pairs = {"duplicate-message-id", "impersonation"}
    assert counts == {name: 2 if name in pairs else 1 for name in EDGE_CASES}
    assert sum(counts.values()) == MIN_SIZE


def test_missing_message_id(parsed: Parsed) -> None:
    """One message has no Message-ID header."""
    ((_, message),) = edge(parsed, "missing-message-id")
    assert "Message-ID" not in message


def test_duplicate_message_id(parsed: Parsed) -> None:
    """Two different messages share a Message-ID, and no others share one."""
    (first, first_parsed), (second, second_parsed) = edge(parsed, "duplicate-message-id")
    assert first_parsed["Message-ID"] == second_parsed["Message-ID"]
    assert first.raw != second.raw
    ids = Counter(str(m["Message-ID"]) for _, m in parsed if "Message-ID" in m)
    assert [value for value, count in ids.items() if count > 1] == [first_parsed["Message-ID"]]


def test_large_attachment(parsed: Parsed) -> None:
    """One message carries a 10 MiB attachment."""
    ((_, message),) = edge(parsed, "large-attachment")
    sizes = [len(part.get_content()) for part in message.iter_attachments()]
    assert sizes == [LARGE_ATTACHMENT_SIZE]


def test_encoded_headers(parsed: Parsed) -> None:
    """B and Q encoded words, two charsets, a folded subject and an RFC 2231 file name."""
    ((raw_message, message),) = edge(parsed, "encoded-headers")
    head = raw_message.raw.partition(b"\r\n\r\n")[0]
    for marker in (b"=?utf-8?b?", b"=?utf-8?q?", b"=?iso-8859-1?q?"):
        assert marker in head
    assert re.search(rb"Subject: =\?utf-8\?b\?\S+\r\n =\?utf-8\?b\?\S+\r\n =\?utf-8\?b\?", head)
    subject = str(message["Subject"])
    assert "Réunion à Zürich 🎉 crème brûlée" in subject
    assert subject.endswith("partie 2 sur 3")
    assert message["From"].addresses[0].display_name == "Zoë Faßbender"
    assert message["Cc"].addresses[0].display_name == "Renée Lefèvre"
    assert "王小明" in [address.display_name for address in message["To"].addresses]
    (attachment,) = message.iter_attachments()
    assert attachment.get_filename() == "Résumé – Zoë Faßbender.pdf"


def test_tracking_pixel(parsed: Parsed) -> None:
    """A remote 1x1 image, a hidden image and an inline 1x1 GIF, beside an ordinary image."""
    ((_, message),) = edge(parsed, "tracking-pixel")
    images = Page(body(message, "html")).images
    tiny = [image for image in images if image.get("width") == image.get("height") == "1"]
    assert any(image["src"].startswith("https://") for image in tiny)
    assert any("display:none" in image.get("style", "") for image in images)
    assert any(image.get("width") == "600" for image in images)
    cid = next(image["src"].removeprefix("cid:") for image in tiny if "cid:" in image["src"])
    gif = next(part for part in message.walk() if part["Content-ID"] == f"<{cid}>")
    data = gif.get_content()
    assert data.startswith(b"GIF89a")
    assert struct.unpack("<HH", data[6:10]) == (1, 1)


def test_link_text_mismatch(parsed: Parsed) -> None:
    """Some links name another registrable domain than their target; some agree."""
    ((_, message),) = edge(parsed, "link-text-mismatch")
    pairs = []
    for href, text in links(message):
        shown = re.search(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", text)
        if shown:
            pairs.append((registrable(urlsplit(href).hostname or ""), registrable(shown.group())))
    assert any(target != claimed for target, claimed in pairs)
    assert any(target == claimed for target, claimed in pairs)


def test_punycode_link(parsed: Parsed) -> None:
    """Punycode and raw Unicode hosts that mix Latin and Cyrillic, and an all-Latin one."""
    ((_, message),) = edge(parsed, "punycode-link")

    def scripts(host: str) -> set[str]:
        return {unicodedata.name(char).split()[0] for char in host if char.isalpha()}

    hosts = [urlsplit(href).hostname or "" for href, _ in links(message)]
    decoded = [host.encode().decode("idna") if host.isascii() else host for host in hosts]
    mixed = [host for host, plain in zip(hosts, decoded, strict=True) if len(scripts(plain)) > 1]
    assert len(mixed) == 2
    assert any(host.startswith("xn--") for host in mixed)
    assert any(not host.isascii() for host in mixed)
    assert "café.test" in decoded


def test_ip_literal_link(parsed: Parsed) -> None:
    """IPv4, IPv6 and decimal IPv4 hosts, all in documentation ranges."""
    ((_, message),) = edge(parsed, "ip-literal-link")
    hosts = [urlsplit(href).hostname or "" for href, _ in links(message)]
    addresses = []
    for host in hosts:
        try:
            addresses.append(ipaddress.ip_address(int(host) if host.isdigit() else host))
        except ValueError:
            continue
    assert {address.version for address in addresses} == {4, 6}
    assert all(any(a in net for net in DOCUMENTATION_NETWORKS) for a in addresses)
    assert ipaddress.ip_address(int("3221226028")) in addresses
    assert len(addresses) < len(hosts)


def test_userinfo_link(parsed: Parsed) -> None:
    """Links with userinfo before the host, beside one without."""
    ((_, message),) = edge(parsed, "userinfo-link")
    users = [urlsplit(href).username for href, _ in links(message)]
    assert "www.example.com" in users
    assert None in users


def test_non_web_link(parsed: Parsed) -> None:
    """Links whose scheme isn't http or https."""
    ((_, message),) = edge(parsed, "non-web-link")
    schemes = {urlsplit(href).scheme for href, _ in links(message)}
    assert schemes == {"javascript", "data", "file", "ftp", "mailto"}


def test_control_characters(parsed: Parsed) -> None:
    """Escape sequences and control characters in the subject, the From name and the body, and
    every bidirectional control in the subject."""
    ((_, message),) = edge(parsed, "control-characters")
    subject = str(message["Subject"])
    assert "\x1b[2J" in subject
    assert "\x07" in subject
    for control in BIDI:
        assert control in subject
    assert "\x1b]8;;" in str(message["From"])
    text = body(message)
    for sequence in ("\x1b[31m", "\x9b", "\x08", "well\rYour", "\x00", "\x7f", "\x0c", "\x07"):
        assert sequence in text


def test_control_characters_print_inert(parsed: Parsed) -> None:
    """The subject, as the fake server decodes it for sync and the demo, holds ESC, BEL and
    every bidirectional control, and safe_text() and safe_line() strip them all (D20)."""
    ((generated, _),) = edge(parsed, "control-characters")
    server = FakeImapServer()
    uid = server.add_message("INBOX", generated.raw, internal_date=generated.internal_date)
    with server.connect() as session:
        session.examine("INBOX")
        (row,) = session.fetch_headers([uid])
    subject = row.envelope.subject
    assert subject is not None
    controls = {"\x1b", "\x07", *BIDI}
    assert controls <= set(subject)
    inert = "".join(char for char in subject if char not in controls)
    assert safe_text(subject) == safe_line(subject) == inert
    assert inert.startswith("Password reset [2J[Hrequired [31mnow[0m for your account: ")


def test_mailing_list(parsed: Parsed) -> None:
    """List headers, ``Precedence: bulk``, and a Reply-To on the list's own domain."""
    ((_, message),) = edge(parsed, "mailing-list")
    for name in ("List-Id", "List-Unsubscribe", "List-Unsubscribe-Post", "List-Archive"):
        assert name in message
    assert message["Precedence"] == "bulk"
    assert message["Reply-To"].addresses[0].domain == message["From"].addresses[0].domain


def test_auto_submitted(parsed: Parsed, shape: AccountShape) -> None:
    """An out-of-office reply to the owner's latest sent message, from its recipient."""
    ((_, message),) = edge(parsed, "auto-submitted")
    assert message["Auto-Submitted"] == "auto-replied"
    by_id = {str(m["Message-ID"]): m for _, m in parsed if "Message-ID" in m}
    original = by_id[str(message["In-Reply-To"])]
    assert sender(original) == account_spec(shape).owner_address
    assert sender(message) == original["To"].addresses[0].addr_spec


def authentication_results(message: EmailMessage) -> list[str]:
    return [str(value) for value in message.get_all("Authentication-Results", [])]


def test_auth_pass(parsed: Parsed, shape: AccountShape) -> None:
    """The provider's own results, at the top, say SPF, DKIM and DMARC pass."""
    ((_, message),) = edge(parsed, "auth-pass")
    top = authentication_results(message)[0]
    assert top.startswith(f"{account_spec(shape).authserv_id};")
    assert all(f"{method}=pass" in top for method in ("spf", "dkim", "dmarc"))


def test_auth_fail(parsed: Parsed, shape: AccountShape) -> None:
    """All three fail, and the message is filed as junk."""
    ((message, parsed_message),) = edge(parsed, "auth-fail")
    top = authentication_results(parsed_message)[0]
    assert all(f"{method}=fail" in top for method in ("spf", "dkim", "dmarc"))
    junk = [folder.name for folder in account_spec(shape).folders if "\\Junk" in folder.flags]
    assert [message.folder] == junk


def test_auth_forged(parsed: Parsed, shape: AccountShape) -> None:
    """A forged pass, with the provider's authserv-id, sits below the provider's own fail."""
    ((_, message),) = edge(parsed, "auth-forged")
    results = authentication_results(message)
    assert len(results) == 2
    assert all(result.startswith(f"{account_spec(shape).authserv_id};") for result in results)
    assert "dmarc=fail" in results[0]
    assert "dmarc=pass" in results[1]
    names = [name.lower() for name in message]
    top, forged = [i for i, name in enumerate(names) if name == "authentication-results"]
    assert "received" in names[top + 1 : forged]


def test_impersonation(parsed: Parsed) -> None:
    """A name that holds another address, and a frequent correspondent's name on a new address."""
    froms = [message["From"].addresses[0] for _, message in edge(parsed, "impersonation")]
    holds_address = [f for f in froms if "@" in f.display_name]
    assert len(holds_address) == 1
    assert holds_address[0].display_name != holds_address[0].addr_spec
    (borrowed,) = [f for f in froms if "@" not in f.display_name]
    real = {
        sender(message)
        for m, message in parsed
        if m.case is None and message["From"].addresses[0].display_name == borrowed.display_name
    }
    assert real
    assert borrowed.addr_spec not in real


def test_reply_to_mismatch(parsed: Parsed) -> None:
    """The Reply-To is on another registrable domain from the From address."""
    ((_, message),) = edge(parsed, "reply-to-mismatch")
    reply_to = message["Reply-To"].addresses[0].domain
    assert registrable(reply_to) != registrable(message["From"].addresses[0].domain)


def test_deep_nesting(parsed: Parsed) -> None:
    """A text part and an attached message, which holds one, and so on, DEEP_NESTING deep: far
    past what Dovecot parses, yet within what Python's parser reads, so the fake server and
    Dovecot describe it alike, as two parts, since an attached message is one part to them."""
    ((_, message),) = edge(parsed, "deep-nesting")
    top = [part.get_content_type() for part in message.iter_parts()]
    assert top == ["text/plain", "message/rfc822"]
    assert depth(message) == DEEP_NESTING + 2  # The multipart, then each attached message.
    assert depth(message) > MAX_DEPTH


# Threads.


def replies(parsed: Parsed) -> Iterator[tuple[GeneratedMessage, EmailMessage, EmailMessage]]:
    """Yield each finished reply whose parent is in the mailbox, with that parent."""
    by_id = {
        str(message["Message-ID"]): message
        for m, message in parsed
        if "Message-ID" in message and m.case != "duplicate-message-id"
    }
    for m, message in parsed:
        parent = by_id.get(str(message.get("In-Reply-To", "")))
        if parent is not None and m.case is None and "\\Draft" not in m.flags:
            yield m, message, parent


def test_threads_span_folders_including_sent(parsed: Parsed, shape: AccountShape) -> None:
    """The owner's replies are in Sent, and answer mail filed in other folders."""
    owner = account_spec(shape).owner_address
    folder_of = {str(message["Message-ID"]): m for m, message in parsed if "Message-ID" in message}
    answered = []
    for m, message, parent in replies(parsed):
        refs = str(message["References"]).split()
        assert refs[-1] == str(message["In-Reply-To"])
        if sender(message) == owner and sender(parent) != owner:
            answered.append((m, folder_of[str(parent["Message-ID"])]))
    assert len(answered) > 20
    for reply, original in answered:
        assert "\\Answered" in original.flags
        if shape is AccountShape.GMAIL:
            assert "\\Sent" in reply.gm_labels
            assert reply.gm_thrid == original.gm_thrid
        else:
            assert reply.folder in {"Sent", "Trash"}
    if shape is AccountShape.IMAP:
        assert len({original.folder for _, original in answered}) >= 4


def test_some_replies_have_no_parent_in_the_mailbox(parsed: Parsed) -> None:
    """A few threads began before the mailbox has any of them."""
    ids = {str(message["Message-ID"]) for _, message in parsed if "Message-ID" in message}
    parents = [str(message["In-Reply-To"]) for _, message in parsed if "In-Reply-To" in message]
    assert any(parent not in ids for parent in parents)


def test_replies_quote_their_parents(parsed: Parsed) -> None:
    """Replies carry an attribution line and their parent's words, quoted."""
    checked = 0
    for _, message, parent in replies(parsed):
        text = body(message, "plain") if message.get_body(("plain",)) else readable(message)
        assert " wrote:" in text
        if message.get_body(("plain",)) is None:
            continue
        quoted = [line.removeprefix("> ") for line in text.splitlines() if line.startswith("> ")]
        original = readable(parent)
        assert quoted
        assert all(" ".join(line.split()) in original for line in quoted)
        checked += 1
    assert checked > 20


# Account shapes.


def test_account_specs(shape: AccountShape) -> None:
    """Folders are unique, their parents are listed, and the special folders exist."""
    spec = account_spec(shape)
    assert spec.shape is shape
    names = [folder.name for folder in spec.folders]
    assert len(names) == len(set(names))
    assert "INBOX" in names
    special = [flag for folder in spec.folders for flag in folder.flags if flag != "\\Noselect"]
    assert len(special) == len(set(special))
    assert {"\\Drafts", "\\Junk", "\\Sent", "\\Trash"} <= set(special)
    for folder in spec.folders:
        parent = folder.name.rpartition(folder.delimiter)[0]
        assert not parent or parent in names


def test_gmail_account_shape() -> None:
    """Gmail has an All Mail folder, labels as folders, and a ``\\Noselect`` [Gmail] parent."""
    spec = account_spec(AccountShape.GMAIL)
    flags = {flag: folder.name for folder in spec.folders for flag in folder.flags}
    assert flags["\\All"] == "[Gmail]/All Mail"
    assert flags["\\Noselect"] == "[Gmail]"
    assert {folder.delimiter for folder in spec.folders} == {"/"}


def test_imap_account_shape() -> None:
    """The plain IMAP account nests folders three deep, with ``.``, and one name is non-ASCII."""
    spec = account_spec(AccountShape.IMAP)
    assert {folder.delimiter for folder in spec.folders} == {"."}
    assert max(folder.name.count(".") for folder in spec.folders) >= 2
    assert any(not folder.name.isascii() for folder in spec.folders)


def test_gmail_mail_lives_in_all_mail_trash_or_spam() -> None:
    """Every Gmail message is in the All, Trash or Junk folder; labels do the rest."""
    spec = account_spec(AccountShape.GMAIL)
    folder = {flag: f.name for f in spec.folders for flag in f.flags}
    used = {m.folder for m in corpus_of(AccountShape.GMAIL)}
    assert used == {folder["\\All"], folder["\\Trash"], folder["\\Junk"]}


def test_gmail_ids() -> None:
    """X-GM-MSGIDs are unique, rise with time and fit SQLite; thread ids are message ids."""
    messages = corpus_of(AccountShape.GMAIL)
    ids = [m.gm_msgid for m in messages]
    assert all(isinstance(value, int) and 0 < value < 2**63 for value in ids)
    assert len(set(ids)) == len(ids)
    assert ids == sorted(ids)
    assert {m.gm_thrid for m in messages} <= set(ids)
    assert len({m.gm_thrid for m in messages}) < len(ids)


def test_gmail_labels() -> None:
    """Labels are Gmail's system labels and the account's own, consistent with the flags."""
    spec = account_spec(AccountShape.GMAIL)
    user = {f.name for f in spec.folders if not f.flags and f.name != "INBOX"}
    system = {"\\Draft", "\\Important", "\\Inbox", "\\Sent", "\\Starred"}
    messages = corpus_of(AccountShape.GMAIL)
    for m in messages:
        assert set(m.gm_labels) <= system | user
        assert list(m.gm_labels) == sorted(m.gm_labels, key=lambda name: (name[0] != "\\", name))
        assert ("\\Flagged" in m.flags) == ("\\Starred" in m.gm_labels)
        assert ("\\Draft" in m.flags) == ("\\Draft" in m.gm_labels)
        if m.folder != "[Gmail]/All Mail":
            assert "\\Inbox" not in m.gm_labels
    used = Counter(label for m in messages for label in m.gm_labels)
    assert set(used) == system | (user - {"Projects"})
    assert any("\\Inbox" in m.gm_labels and set(m.gm_labels) & user for m in messages)


def test_imap_folders() -> None:
    """Plain IMAP mail fills the nested folders, Sent holds the owner's mail, Drafts drafts."""
    spec = account_spec(AccountShape.IMAP)
    selectable = {f.name for f in spec.folders if "\\Noselect" not in f.flags}
    used = Counter()
    for m, message in parsed_of(AccountShape.IMAP):
        assert m.folder in selectable
        assert (m.gm_msgid, m.gm_thrid, m.gm_labels) == (None, None, ())
        used[m.folder] += 1
        if m.folder == "Sent":
            assert sender(message) == spec.owner_address
        if m.folder == "Drafts":
            assert "\\Draft" in m.flags
    assert used["Projects.Lighthouse.Specs"]
    assert used["Clients.Café Rosière"]
    assert set(used) == selectable - {"Clients", "Projects"}


# Content.


def test_flags(corpus: tuple[GeneratedMessage, ...]) -> None:
    """Flags are sorted system flags, and every one of them is in use."""
    for m in corpus:
        assert set(m.flags) <= SYSTEM_FLAGS
        assert list(m.flags) == sorted(m.flags)
    used = Counter(flag for m in corpus for flag in m.flags)
    assert set(used) == SYSTEM_FLAGS
    assert used["\\Seen"] < len(corpus)


def test_content_mix(parsed: Parsed) -> None:
    """Plain, HTML and alternative bodies, attachments, inline images and every encoding."""
    top = Counter(message.get_content_type() for _, message in parsed)
    assert {"text/plain", "text/html", "multipart/alternative", "multipart/mixed"} <= set(top)
    seen = Counter()
    for _, message in parsed:
        for part in message.walk():
            seen[part.get_content_type()] += 1
            seen[str(part.get("Content-Transfer-Encoding", ""))] += 1
            seen[part.get_content_disposition() or ""] += 1
    assert {"multipart/related", "image/png", "application/pdf"} <= set(seen)
    assert {"7bit", "8bit", "quoted-printable", "base64", "attachment", "inline"} <= set(seen)


def test_many_senders_and_domains(parsed: Parsed) -> None:
    """Mail comes from many people and organizations, on many domains."""
    senders = {sender(m).lower() for message, m in parsed if message.case not in BROKEN_CASES}
    assert len(senders) > 80
    assert len({address.rpartition("@")[2] for address in senders}) > 20


def test_newsletter_logos_are_valid_pngs() -> None:
    """Inline logos are real PNGs: valid chunks, CRCs and a zlib stream of the right size."""
    for _, message in parsed_of(AccountShape.GMAIL):
        for part in message.walk():
            if part.get_content_type() != "image/png":
                continue
            data = part.get_content()
            assert data.startswith(b"\x89PNG\r\n\x1a\n")
            chunks, position = {}, 8
            while position < len(data):
                (length,) = struct.unpack(">I", data[position : position + 4])
                tag, content = data[position + 4 : position + 8], data[position + 8 :][:length]
                (crc,) = struct.unpack(">I", data[position + 8 + length :][:4])
                assert zlib.crc32(tag + content) == crc
                chunks[tag] = content
                position += 12 + length
            width, height = struct.unpack(">II", chunks[b"IHDR"][:8])
            assert len(zlib.decompress(chunks[b"IDAT"])) == height * (1 + (width + 7) // 8)
            return
    pytest.fail("no inline PNG")


ADDRESS = re.compile(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)+)")
URL = re.compile(r"\b(?:https?|ftp)://([^/\s\"'<>?#]+)")
NAMED_HOST = re.compile(
    r"\b(?:from|by|header\.d=|smtp\.mailfrom=|header\.from=) ?([\w-]+(?:\.[\w-]+)+)"
)


def reserved(host: str) -> bool:
    """Whether a host is a reserved name (RFC 2606) or a documentation address."""
    host = host.rpartition("@")[2].lower()
    host = host[1:].partition("]")[0] if host.startswith("[") else host.partition(":")[0]
    try:
        address = ipaddress.ip_address(int(host) if host.isdigit() else host)
    except ValueError:
        return host.endswith((".test", ".invalid", ".example.com", ".example.org")) or host in {
            "example.com",
            "example.org",
        }
    return address.is_loopback or any(address in net for net in DOCUMENTATION_NETWORKS)


def test_only_reserved_names(parsed: Parsed) -> None:
    """Every address, host and link uses a reserved name or a documentation address."""
    for message, parsed_message in parsed:
        texts = [message.raw.partition(b"\r\n\r\n")[0].decode("latin-1")]
        for part in parsed_message.walk():
            if part.get_content_maintype() == "text" and message.case not in BROKEN_CASES:
                texts.append(part.get_content())
        for text in texts:
            for pattern in (ADDRESS, URL, NAMED_HOST):
                for host in pattern.findall(text):
                    assert reserved(host), (message.case, host)
