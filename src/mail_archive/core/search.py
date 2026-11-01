"""Search: every message the header cache or the vault knows, offline, with a small query language.

**The index** lives in ``cache.db`` (``migrations/cache/0004_search.sql``), as two contentless
FTS5 tables with the trigram tokenizer and ``remove_diacritics 1``: any run of three or more
characters matches, inside a word too, ignoring case and accents, so "isket" finds "Brisket" and
"cafe" finds "Café".

- ``header_index``: each cached message's subject, sender and recipients. Triggers on
  ``server_messages`` keep it in step, so sync indexes headers as it writes them.
- ``body_index``: what a message's own bytes say, its headers and body text, one row per row of
  ``bodies``. :func:`index_body` is the hook that fills it. :func:`index_vault` reads archived
  mail's files into it; #8 adds the bodies it fetches, and the text of HTML parts, which it
  marks with a later :class:`BodyText` so that bodies indexed earlier are indexed again.

**The query language** (docs/PLAN.md §4), parsed by :func:`parse_query`. Every term must match:

- words and ``"quoted phrases"``, anywhere in the subject, names, addresses or body;
- ``from:``, ``to:`` (To or Cc) and ``subject:``, each with a word or a quoted phrase;
- ``has:attachment``; ``is:unread``, ``is:read``, ``is:starred``;
- ``state:server``, ``state:vault``, ``state:only``, ``state:backup`` (decisions D10);
- ``in:FOLDER``: a folder's name, any case; ``inbox``, ``sent``, ``drafts``, ``trash``,
  ``junk`` or ``spam``, ``archive`` and ``all`` also name the folder of that special use, and on
  Gmail a label;
- ``before:YYYY-MM-DD`` and ``after:YYYY-MM-DD``, by the day the server received the message
  (INTERNALDATE) in the local time zone (D18): ``after:`` includes its day, ``before:`` doesn't;
- ``-`` before any term leaves out what it matches.

A text term shorter than three characters can't use the trigram index, so it falls back to
``LIKE`` over the subject, names and addresses, which leaves out body text. A term that can't be
known for a message, such as the flags of one whose headers sync couldn't read, never matches
it, negated or not. Every value reaches SQLite as a bound parameter; an FTS5 expression is one
too, with each term quoted as an FTS5 string, so nothing typed is ever read as FTS5 or SQL.

**What a search finds.** Each message the server has, once per folder holding it, and each vault
copy the server has none of, such as only-copy mail, from its file's own headers. Each hit
carries its state (:mod:`mail_archive.core.state`), and they come newest first by INTERNALDATE.

Typical usage example:

    with attach_vault(cache, vault):
        index_vault(cache, vault)
        for hit in search(cache, 'from:ines "lunch on friday" -is:read').hits:
            print(hit.state.glyph, safe_line(hit.subject or ""))
"""

import email
import json
import logging
import re
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, tzinfo
from email import policy
from email.message import EmailMessage
from enum import IntEnum, StrEnum
from typing import Literal

from mail_archive.core.db import transaction
from mail_archive.core.identity import normalize_address
from mail_archive.core.state import (
    SERVER_BACKED_UP,
    SERVER_IN_VAULT,
    UNMATCHED,
    VAULT_FOLDER_NAME,
    VAULT_ON_SERVER,
    VAULT_ONLY_COPY,
    VAULT_SCHEMA,
    MessageState,
    server_row_states,
    unmatched_vault_rows,
    vault_row_states,
)
from mail_archive.core.text import replace_surrogates, safe_line
from mail_archive.core.vault import Vault, read_file

logger = logging.getLogger(__name__)

# --- The query language -------------------------------------------------------------------------


class QueryError(ValueError):
    """A query that can't be run. The message says what is wrong and how to write it.

    Attributes:
        position: Where in the query the problem starts, counting from 0.
    """

    def __init__(self, message: str, position: int) -> None:
        """Describe the problem.

        Args:
            message: What is wrong, for the user.
            position: Where it starts, counting from 0.
        """
        super().__init__(message)
        self.position = position


class Field(StrEnum):
    """Where a text term looks."""

    ANY = "any"  # the subject, the names and addresses, and the body
    FROM = "from"  # the sender's name and address
    TO = "to"  # every To and Cc name and address
    SUBJECT = "subject"


@dataclass(frozen=True, slots=True)
class TextTerm:
    """A word or a phrase, anywhere or in one field.

    Attributes:
        field: Where it must appear.
        text: What must appear, as typed.
        negated: Whether it leaves out what it matches.
    """

    field: Field
    text: str
    negated: bool = False


@dataclass(frozen=True, slots=True)
class FlagTerm:
    """``is:``: a message's flags.

    Attributes:
        flag: ``unread``, ``read`` or ``starred``.
        negated: Whether it leaves out what it matches.
    """

    flag: Literal["unread", "read", "starred"]
    negated: bool = False


@dataclass(frozen=True, slots=True)
class StateTerm:
    """``state:``: where a message lives (D10).

    Attributes:
        state: ``server`` (server only), ``vault`` (in your vault), ``only`` (only copy) or
            ``backup`` (on backup drive).
        negated: Whether it leaves out what it matches.
    """

    state: Literal["server", "vault", "only", "backup"]
    negated: bool = False


@dataclass(frozen=True, slots=True)
class AttachmentTerm:
    """``has:attachment``.

    Attributes:
        negated: Whether it leaves out what it matches.
    """

    negated: bool = False


@dataclass(frozen=True, slots=True)
class FolderTerm:
    """``in:``: a folder, a special-use folder, or on Gmail a label.

    Attributes:
        name: The name, as typed.
        negated: Whether it leaves out what it matches.
    """

    name: str
    negated: bool = False


@dataclass(frozen=True, slots=True)
class DateTerm:
    """``before:`` or ``after:``: the day the server received a message (D18).

    Attributes:
        before: True for ``before:``, which leaves out its own day; False for ``after:``, which
            includes it.
        day: The day, in the local time zone.
        negated: Whether it leaves out what it matches.
    """

    before: bool
    day: date
    negated: bool = False


#: One term of a query.
type Term = TextTerm | FlagTerm | StateTerm | AttachmentTerm | FolderTerm | DateTerm


@dataclass(frozen=True, slots=True)
class Query:
    """A parsed query: every term must match.

    Attributes:
        terms: The terms, in the order typed.
    """

    terms: tuple[Term, ...]


#: Reads an operator's value into its term: (value, negated, position) -> term.
type OperatorParser = Callable[[str, bool, int], Term]

_OPERATOR = re.compile(r"([A-Za-z]+):")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

_FLAGS = ("unread", "read", "starred")
_STATES = ("server", "vault", "only", "backup")


def _text(term_field: Field) -> OperatorParser:
    """Make the parser of a text operator.

    Args:
        term_field: Where its term looks.

    Returns:
        The parser.
    """

    def parse(value: str, negated: bool, position: int) -> Term:
        return TextTerm(term_field, value, negated)

    return parse


def _choice(name: str, value: str, choices: Sequence[str], position: int) -> str:
    """Check an operator's value against what it takes, ignoring case.

    Args:
        name: The operator.
        value: Its value, as typed.
        choices: What it takes.
        position: Where the term starts.

    Returns:
        The value, lowercased.

    Raises:
        QueryError: If it takes no such value.
    """
    lowered = value.lower()
    if lowered not in choices:
        listed = ", ".join(f"{name}:{choice}" for choice in choices)
        raise QueryError(f'{name}: can\'t be "{value}"; it takes {listed}', position)
    return lowered


def _is(value: str, negated: bool, position: int) -> Term:
    """Parse ``is:``."""
    return FlagTerm(_choice("is", value, _FLAGS, position), negated)


def _state(value: str, negated: bool, position: int) -> Term:
    """Parse ``state:``."""
    return StateTerm(_choice("state", value, _STATES, position), negated)


def _has(value: str, negated: bool, position: int) -> Term:
    """Parse ``has:``."""
    _choice("has", value, ("attachment",), position)
    return AttachmentTerm(negated)


def _in(value: str, negated: bool, position: int) -> Term:
    """Parse ``in:``."""
    return FolderTerm(value, negated)


def _date(before: bool) -> OperatorParser:
    """Make the parser of ``before:`` or ``after:``.

    Args:
        before: True for ``before:``.

    Returns:
        The parser.
    """
    name = "before" if before else "after"

    def parse(value: str, negated: bool, position: int) -> Term:
        try:
            if not _DAY.fullmatch(value):
                raise ValueError
            day = date.fromisoformat(value)
        except ValueError:
            raise QueryError(
                f'{name}: needs a day written YYYY-MM-DD, such as {name}:2026-01-31, not "{value}"',
                position,
            ) from None
        return DateTerm(before, day, negated)

    return parse


#: Each operator, by name, with the parser of its value. #12 adds to:me, from:me, relative
#: dates and is:needs-reply here.
OPERATORS: dict[str, OperatorParser] = {
    "from": _text(Field.FROM),
    "to": _text(Field.TO),
    "subject": _text(Field.SUBJECT),
    "has": _has,
    "is": _is,
    "state": _state,
    "in": _in,
    "before": _date(before=True),
    "after": _date(before=False),
}


def parse_query(text: str) -> Query:
    """Read a query.

    Terms are separated by white space. A term is a word, a ``"quoted phrase"``, or
    ``operator:value``, where the value is a word or a quoted phrase; ``-`` right before a term
    negates it. Operator names ignore case. A word with a colon after letters, such as
    ``re:lunch``, is an operator, so one that isn't known is an error; to search for such text,
    put it in quotes.

    Args:
        text: The query, as typed.

    Returns:
        The query.

    Raises:
        QueryError: If it can't be read, saying what is wrong and where.
    """
    terms: list[Term] = []
    position = 0
    while True:
        while position < len(text) and text[position].isspace():
            position += 1
        if position == len(text):
            break
        start = position
        negated = text[position] == "-"
        if negated:
            position += 1
            if position == len(text) or text[position].isspace():
                raise QueryError(
                    f"the '-' at character {start + 1} must come right before what it leaves "
                    "out, as in -from:alice",
                    start,
                )
        term, position = _term(text, position, start, negated)
        terms.append(term)
    if not terms:
        raise QueryError("there's nothing to search for", 0)
    return Query(tuple(terms))


def _term(text: str, position: int, start: int, negated: bool) -> tuple[Term, int]:
    """Read one term, after any '-'.

    Args:
        text: The query.
        position: Where the term's own text starts.
        start: Where the term starts, '-' included.
        negated: Whether it is negated.

    Returns:
        The term, and where the text after it starts.

    Raises:
        QueryError: If it can't be read.
    """
    if text[position] == '"':
        value, end = _quoted(text, position)
        return TextTerm(Field.ANY, value, negated), end
    operator = _OPERATOR.match(text, position)
    if operator is None:
        end = _bare_end(text, position)
        return TextTerm(Field.ANY, text[position:end], negated), end
    name = operator.group(1).lower()
    parse = OPERATORS.get(name)
    if parse is None:
        end = _bare_end(text, operator.end())
        known = ", ".join(f"{known}:" for known in OPERATORS)
        raise QueryError(
            f"there's no operator {operator.group(1)}: (at character {start + 1}); the "
            f"operators are {known}. To search for the text itself, put it in quotes: "
            f'"{text[position:end]}"',
            start,
        )
    value_start = operator.end()
    if value_start < len(text) and text[value_start] == '"':
        value, end = _quoted(text, value_start)
    else:
        end = _bare_end(text, value_start)
        value = text[value_start:end]
    if not value:
        raise QueryError(
            f"{name}: at character {start + 1} needs a value right after the colon, as in "
            f"{_EXAMPLES[name]}",
            start,
        )
    return parse(value, negated, start), end


#: An example of each operator, for the error that a missing value gets.
_EXAMPLES = {
    "from": "from:alice",
    "to": "to:alice",
    "subject": 'subject:"lunch on friday"',
    "has": "has:attachment",
    "is": "is:unread",
    "state": "state:only",
    "in": "in:inbox",
    "before": "before:2026-01-31",
    "after": "after:2026-01-31",
}


def _quoted(text: str, position: int) -> tuple[str, int]:
    """Read a quoted phrase.

    Args:
        text: The query.
        position: Where its opening quote is.

    Returns:
        What is between the quotes, and where the text after the closing one starts.

    Raises:
        QueryError: If there's no closing quote, nothing but space between the quotes, or no
            space after the closing quote.
    """
    end = text.find('"', position + 1)
    if end < 0:
        raise QueryError(f"the quote at character {position + 1} has no closing quote", position)
    value = text[position + 1 : end]
    if not value.strip():
        raise QueryError(f"the quotes at character {position + 1} hold nothing", position)
    if end + 1 < len(text) and not text[end + 1].isspace():
        raise QueryError(f"put a space after the closing quote at character {end + 1}", end)
    return value, end + 1


def _bare_end(text: str, position: int) -> int:
    """Find where a word ends: at white space, or the end of the query.

    Args:
        text: The query.
        position: Where the word starts.

    Returns:
        Where it ends.

    Raises:
        QueryError: If a quote comes inside it.
    """
    end = position
    while end < len(text) and not text[end].isspace():
        if text[end] == '"':
            raise QueryError(
                f"the quote at character {end + 1} is inside a word; a quote can only start a "
                'phrase, as in "lunch on friday", or a value, as in subject:"lunch on friday"',
                end,
            )
        end += 1
    return end


# --- What a message's own bytes say -------------------------------------------------------------


class BodyText(IntEnum):
    """What the text indexed from a message's bytes covers, from least to most.

    A body indexed with less is indexed again by whatever covers more. #8 adds ``HTML = 2``:
    its HTML parts converted to text too.
    """

    PLAIN = 1  # its text/plain parts


#: The most characters of body text indexed for one message. A trigram index grows with every
#: character, and no message written by a person runs this long.
MAX_BODY_TEXT = 256 * 1024


@dataclass(frozen=True, slots=True)
class Document:
    """What a message's own bytes say: what :func:`index_body` indexes.

    Every string is untrusted text (D20).

    Attributes:
        subject: The Subject header, decoded, or None.
        from_name: The first From mailbox's display name, or None.
        from_address: Its address, normalized by
            :func:`~mail_archive.core.identity.normalize_address`, or None.
        recipients: Every To and Cc name and address, in order.
        date: The Date header, the sender's claim, in Unix seconds, or None.
        has_attachment: Whether a part is an attachment, by the rule sync applies to
            ``BODYSTRUCTURE``.
        body: The text to search, at most :data:`MAX_BODY_TEXT` characters.
    """

    subject: str | None = None
    from_name: str | None = None
    from_address: str | None = None
    recipients: tuple[str, ...] = ()
    date: int | None = None
    has_attachment: bool = False
    body: str = ""


def read_document(raw: bytes) -> Document:
    """Read what a message's bytes say, for the index: its headers, and its text/plain parts.

    It never fails on a malformed message: a header that can't be read is left out, and a part
    whose charset isn't known is decoded as UTF-8 with replacement characters. Parts of an
    attached message count too.

    Args:
        raw: The message's bytes, as the server sent them.

    Returns:
        What it says.
    """
    message = email.message_from_bytes(raw, policy=policy.default)
    if not isinstance(message, EmailMessage):  # policy.default always makes one.
        return Document()
    sender = next(iter(_addresses(message, "from")), None)
    recipients: list[str] = []
    for name, address in (*_addresses(message, "to"), *_addresses(message, "cc")):
        recipients += [part for part in (name, address) if part]
    parts = list(message.walk())
    texts: list[str] = []
    length = 0
    for part in parts:
        if length >= MAX_BODY_TEXT:
            break
        if part.get_content_type() == "text/plain" and not _is_attachment(part):
            text = _part_text(part)
            texts.append(text)
            length += len(text)
    return Document(
        subject=_header(message, "subject"),
        from_name=None if sender is None else sender[0],
        from_address=None if sender is None else sender[1],
        recipients=tuple(recipients),
        date=_date_header(message),
        has_attachment=any(_is_attachment(part) for part in parts),
        body=replace_surrogates("\n".join(texts)[:MAX_BODY_TEXT]),
    )


def _header(message: EmailMessage, name: str) -> str | None:
    """Read an unstructured header's decoded text.

    Args:
        message: The message.
        name: The header's name.

    Returns:
        Its text with folding taken out, or None if it is missing or can't be read.
    """
    try:
        value = message.get(name)
        return None if value is None else replace_surrogates(" ".join(str(value).split()))
    except Exception:  # A malformed header: the stdlib can raise almost anything.
        logger.debug("a %s header couldn't be read", name)
        return None


def _addresses(message: EmailMessage, name: str) -> list[tuple[str | None, str | None]]:
    """Read an address header's mailboxes.

    Args:
        message: The message.
        name: The header's name.

    Returns:
        Each mailbox's display name and normalized address; none if the header is missing or
        can't be read.
    """
    try:
        header = message.get(name)
        addresses = () if header is None else header.addresses
        return [
            (
                replace_surrogates(address.display_name) or None,
                normalize_address(replace_surrogates(address.addr_spec)),
            )
            for address in addresses
        ]
    except Exception:  # A malformed header: the stdlib can raise almost anything.
        logger.debug("a %s header couldn't be read", name)
        return []


def _date_header(message: EmailMessage) -> int | None:
    """Read the Date header.

    Args:
        message: The message.

    Returns:
        It in Unix seconds, a date without a zone taken as UTC; or None.
    """
    try:
        header = message.get("date")
        moment = None if header is None else header.datetime
        if moment is None:
            return None
        if moment.utcoffset() is None:
            moment = moment.replace(tzinfo=UTC)
        return int(moment.timestamp())
    except Exception:  # A malformed date: the stdlib can raise almost anything.
        logger.debug("a Date header couldn't be read")
        return None


def _is_attachment(part: EmailMessage) -> bool:
    """Say whether a MIME part is an attachment, by the rule of ``BodyPart.is_attachment``.

    Args:
        part: The part.

    Returns:
        True when its disposition is ``attachment``; or when it has none and has a file name,
        or is an attached message. Never for an inline part or a multipart container.
    """
    try:
        disposition = part.get_content_disposition()
        if disposition == "inline":
            return False
        if part.get_content_type() == "message/rfc822":
            return True
        if part.is_multipart():
            return False
        if disposition == "attachment":
            return True
        return part.get_filename() is not None or part.get_param("name") is not None
    except Exception:  # A malformed header: the stdlib can raise almost anything.
        return False


def _part_text(part: EmailMessage) -> str:
    """Decode a text part.

    Args:
        part: The part.

    Returns:
        Its text, with plain newlines; as UTF-8 with replacement characters when its charset
        isn't known.
    """
    text = None
    try:
        content = part.get_content()
        if isinstance(content, str):
            text = content
    except Exception:  # An unknown charset, or a malformed part.
        logger.debug("a text part couldn't be decoded as it says; reading it as UTF-8")
    if text is None:
        payload = part.get_payload(decode=True)
        text = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else ""
    return text.replace("\r\n", "\n")


@dataclass(frozen=True, slots=True)
class BodyKey:
    """What a body is indexed under: exactly one of three keys.

    Every copy of a message has the same bytes, so one body serves them all.

    Attributes:
        identity: The message's identity, when it has one.
        folder: Else the server folder it was fetched from, as sync lists it, with
            ``uidvalidity`` and ``uid``.
        uidvalidity: The folder's UIDVALIDITY then.
        uid: The message's UID then.
        sha256: Else the sha256 of its bytes, for a vault file that has neither.
    """

    identity: str | None = None
    folder: str | None = None
    uidvalidity: int | None = None
    uid: int | None = None
    sha256: str | None = None

    def __post_init__(self) -> None:
        """Check that exactly one key is given.

        Raises:
            ValueError: If none is, or more than one, or a place is given only in part.
        """
        place = (self.folder, self.uidvalidity, self.uid)
        given = (self.identity is not None) + (self.folder is not None) + (self.sha256 is not None)
        if given != 1 or (None in place and place != (None, None, None)):
            raise ValueError(f"a body key is an identity, a place or a sha256: {self!r}")

    @classmethod
    def of(
        cls,
        *,
        identity: str | None,
        folder: str | None,
        uidvalidity: int | None,
        uid: int | None,
        sha256: str | None = None,
    ) -> BodyKey | None:
        """Pick a message's key: its identity, else where it was fetched from, else its bytes'.

        Args:
            identity: Its identity, or None.
            folder: The server folder it was fetched from, or None when not known.
            uidvalidity: That folder's UIDVALIDITY, or None.
            uid: Its UID, or None.
            sha256: The sha256 of its bytes, or None.

        Returns:
            The key, or None when none of them is known.
        """
        if identity is not None:
            return cls(identity=identity)
        if folder is not None and uidvalidity is not None and uid is not None:
            return cls(folder=folder, uidvalidity=uidvalidity, uid=uid)
        if sha256 is not None:
            return cls(sha256=sha256)
        return None

    def condition(self, alias: str) -> tuple[str, tuple[object, ...]]:
        """Write the SQL that finds this key's row of ``bodies``.

        Args:
            alias: The name ``bodies`` goes by in the statement.

        Returns:
            A condition, and its parameters.
        """
        if self.identity is not None:
            return f"{alias}.identity = ?", (self.identity,)
        if self.folder is not None:
            return (
                f"{alias}.folder = ? AND {alias}.uidvalidity = ? AND {alias}.uid = ?",
                (self.folder, self.uidvalidity, self.uid),
            )
        return f"{alias}.sha256 = ?", (self.sha256,)


def _now() -> datetime:
    """Tell the time.

    Returns:
        The current time, in UTC.
    """
    return datetime.now(UTC)


def index_body(
    cache: sqlite3.Connection,
    account: str,
    key: BodyKey,
    document: Document,
    *,
    source: BodyText = BodyText.PLAIN,
    clock: Callable[[], datetime] = _now,
) -> bool:
    """Index what a message's own bytes say: the hook for archived and fetched mail.

    The archive's indexer (:func:`index_vault`) calls it with each vault file's text/plain
    parts. #8 calls it with the text of HTML parts too, under a later ``source``, for mail it
    fetches or archives, and indexes again the bodies that :func:`stale_bodies` lists.

    A body indexed from a later source than ``source`` stands: a plain-text indexer never
    undoes an HTML one. It runs in the caller's transaction when one is open, so that many
    bodies can be indexed in one, and else in one of its own.

    Args:
        cache: The header cache.
        account: The account id.
        key: What the body is indexed under (:meth:`BodyKey.of`).
        document: What the message says, from :func:`read_document`, with ``body`` replaced
            by HTML-derived text where the caller has it.
        source: What that text covers.
        clock: Tells the time, for ``indexed_at``.

    Returns:
        True if it was indexed, False if a body from a later source stands.
    """
    now = int(clock().timestamp())
    if cache.in_transaction:
        return _store_body(cache, account, key, document, source, now)
    with transaction(cache):
        return _store_body(cache, account, key, document, source, now)


def _store_body(
    cache: sqlite3.Connection,
    account: str,
    key: BodyKey,
    document: Document,
    source: BodyText,
    now: int,
) -> bool:
    """Do what :func:`index_body` says, in the caller's transaction.

    Args:
        cache: The header cache, in a transaction.
        account: The account id.
        key: The body's key.
        document: What to index.
        source: What its text covers.
        now: The time, in Unix seconds.

    Returns:
        True if it was indexed.
    """
    condition, params = key.condition("b")
    row = cache.execute(
        f"SELECT id, source FROM bodies b WHERE b.account = ? AND {condition}",  # noqa: S608
        (account, *params),
    ).fetchone()
    if row is not None and row[1] > source:
        return False
    values = (
        int(source),
        document.subject,
        document.from_name,
        document.from_address,
        " ".join(document.recipients) or None,
        document.date,
        int(document.has_attachment),
        now,
    )
    if row is None:
        body_id = cache.execute(
            "INSERT INTO bodies (account, identity, folder, uidvalidity, uid, sha256, source, "
            "subject, from_name, from_address, recipients, date, has_attachment, indexed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (account, key.identity, key.folder, key.uidvalidity, key.uid, key.sha256, *values),
        ).lastrowid
    else:
        body_id = row[0]
        cache.execute(
            "UPDATE bodies SET source = ?, subject = ?, from_name = ?, from_address = ?, "
            "recipients = ?, date = ?, has_attachment = ?, indexed_at = ? WHERE id = ?",
            (*values, body_id),
        )
        cache.execute("DELETE FROM body_index WHERE rowid = ?", (body_id,))
    sender = " ".join(part for part in (document.from_name, document.from_address) if part)
    cache.execute(
        "INSERT INTO body_index (rowid, subject, sender, recipients, body) VALUES (?, ?, ?, ?, ?)",
        (body_id, document.subject, sender or None, values[4], document.body),
    )
    return True


def stale_bodies(cache: sqlite3.Connection, source: BodyText) -> list[tuple[str, BodyKey]]:
    """List the bodies indexed from less than a source covers, to be indexed again (#8).

    Args:
        cache: The header cache.
        source: What the caller's text covers.

    Returns:
        Each such body's account and key.
    """
    return [
        (account, BodyKey(identity, folder, uidvalidity, uid, sha256))
        for account, identity, folder, uidvalidity, uid, sha256 in cache.execute(
            "SELECT account, identity, folder, uidvalidity, uid, sha256 FROM bodies "
            "WHERE source < ? ORDER BY id",
            (int(source),),
        )
    ]


@dataclass(frozen=True, slots=True)
class IndexProgress:
    """Progress through :func:`index_vault`, reported after each batch.

    Attributes:
        done: How many files have been read.
        total: How many there are to read.
    """

    done: int
    total: int


@dataclass(slots=True)
class IndexResult:
    """What :func:`index_vault` did.

    Attributes:
        indexed: Messages indexed.
        failed: Files that couldn't be read, by their path under the vault's directory, with
            why. Untrusted text (D20).
    """

    indexed: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)


#: Of a vault row "v" in its folder "vf": whether its body is indexed from at least the source
#: :source covers, under its key (BodyKey.of).
_VAULT_BODY_INDEXED = """CASE
    WHEN v.identity IS NOT NULL THEN EXISTS (
        SELECT 1 FROM bodies b
        WHERE b.account = v.account AND b.identity = v.identity AND b.source >= :source
    )
    WHEN vf.name IS NOT NULL AND v.uid IS NOT NULL THEN EXISTS (
        SELECT 1 FROM bodies b
        WHERE b.account = v.account AND b.folder = vf.name AND b.uidvalidity = v.uidvalidity
            AND b.uid = v.uid AND b.source >= :source
    )
    ELSE EXISTS (
        SELECT 1 FROM bodies b
        WHERE b.account = v.account AND b.sha256 = v.sha256 AND b.source >= :source
    )
END"""


def index_vault(
    cache: sqlite3.Connection,
    vault: Vault,
    *,
    account: str | None = None,
    progress: Callable[[IndexProgress], object] | None = None,
    batch_size: int = 100,
    clock: Callable[[], datetime] = _now,
) -> IndexResult:
    """Index the archived mail that isn't indexed yet, from its vault files.

    Each vault file whose message has no body in the index, or only one indexed from less than
    :data:`BodyText.PLAIN` covers, is read and indexed (:func:`index_body`), once per key. A file
    rebuild-index found missing is passed over, and one that can't be read is reported and
    left for the next run. Batches are written one transaction each, so Ctrl-C keeps what was
    done.

    Args:
        cache: The header cache, with ``vault.db`` attached
            (:func:`~mail_archive.core.state.attach_vault`).
        vault: The vault, whose files are read.
        account: Only this account's mail; None for every account's.
        progress: Called with an :class:`IndexProgress` after each batch.
        batch_size: How many files one transaction indexes.
        clock: Tells the time, for ``indexed_at``.

    Returns:
        What it did.

    Raises:
        ValueError: If ``batch_size`` is below 1.
    """
    if batch_size < 1:
        raise ValueError(f"a batch holds at least one file, not {batch_size}")
    rows = cache.execute(
        f"""
        SELECT v.account, vf.path, v.file_name, v.identity, vf.name, v.uidvalidity, v.uid,
            v.sha256
        FROM {VAULT_SCHEMA}.messages v JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id
        WHERE v.missing_since IS NULL AND (:account IS NULL OR v.account = :account)
            AND NOT {_VAULT_BODY_INDEXED}
        ORDER BY v.id
        """,  # noqa: S608 - the fragments are constants
        {"account": account, "source": int(BodyText.PLAIN)},
    ).fetchall()
    work: dict[tuple[str, BodyKey], tuple[str, str]] = {}
    for owner, path, file_name, identity, folder, uidvalidity, uid, sha256 in rows:
        key = BodyKey.of(
            identity=identity, folder=folder, uidvalidity=uidvalidity, uid=uid, sha256=sha256
        )
        if key is not None:
            work.setdefault((owner, key), (f"{owner}/{path}", file_name))
    result = IndexResult()
    items = list(work.items())
    for start in range(0, len(items), batch_size):
        documents = []
        for (owner, key), (directory, file_name) in items[start : start + batch_size]:
            relative = f"{directory}/cur/{file_name}"
            try:
                raw = read_file(vault.maildir / relative)
            except OSError as error:
                why = error.strerror or str(error)
                logger.warning("couldn't index %s: %s", safe_line(relative), why)
                result.failed.append((relative, why))
                continue
            documents.append((owner, key, read_document(raw)))
        now = int(clock().timestamp())
        with transaction(cache):
            for owner, key, document in documents:
                result.indexed += _store_body(cache, owner, key, document, BodyText.PLAIN, now)
        if progress is not None:
            progress(IndexProgress(min(start + batch_size, len(items)), len(items)))
    if result.indexed or result.failed:
        logger.info(
            "indexed %d archived messages for search; %d couldn't be read",
            result.indexed,
            len(result.failed),
        )
    return result


# --- Running a query ----------------------------------------------------------------------------

#: The SPECIAL-USE attribute, and on Gmail the label, that each special folder name stands for
#: in ``in:``.
_ROLES: dict[str, tuple[str | None, str | None]] = {
    "inbox": (None, "\\Inbox"),
    "sent": ("\\Sent", "\\Sent"),
    "drafts": ("\\Drafts", "\\Draft"),
    "trash": ("\\Trash", None),
    "junk": ("\\Junk", None),
    "spam": ("\\Junk", None),
    "archive": ("\\Archive", None),
    "all": ("\\All", None),
}

#: The columns a short text term is matched with LIKE in, for each field: of a header cache row,
#: and of a body row.
_SERVER_COLUMNS = {
    Field.ANY: (
        "subject",
        "from_name",
        "from_address",
        "to_names",
        "to_addresses",
        "cc_names",
        "cc_addresses",
    ),
    Field.FROM: ("from_name", "from_address"),
    Field.TO: ("to_names", "to_addresses", "cc_names", "cc_addresses"),
    Field.SUBJECT: ("subject",),
}
_BODY_COLUMNS = {
    Field.ANY: ("subject", "from_name", "from_address", "recipients"),
    Field.FROM: ("from_name", "from_address"),
    Field.TO: ("recipients",),
    Field.SUBJECT: ("subject",),
}

#: The FTS5 column each field matches; None for every column.
_FTS_COLUMNS = {
    Field.ANY: None,
    Field.FROM: "sender",
    Field.TO: "recipients",
    Field.SUBJECT: "subject",
}

#: The shortest text the trigram index can match.
_TRIGRAM = 3


def _fts(term_field: Field, text: str) -> str:
    """Write a text term as FTS5 syntax: a quoted string, with its column filter.

    Quoting makes the text a string to find, whatever it holds: FTS5 reads nothing in it as
    syntax, such as ``AND``, ``NEAR`` or ``*``.

    Args:
        term_field: Where the text must appear.
        text: The text.

    Returns:
        The expression, such as ``sender : "kaur"``.
    """
    column = _FTS_COLUMNS[term_field]
    phrase = '"' + text.replace('"', '""') + '"'
    return phrase if column is None else f"{column} : {phrase}"


#: Of a server row "s": its body's row, when it has one. It reads the folder's name itself
#: rather than through "f", so that a term holding it can be tested before any folder is read.
_SERVER_BODY = """b.account = s.account AND (
    (s.identity IS NOT NULL AND b.identity = s.identity)
    OR (s.identity IS NULL AND b.uidvalidity = s.uidvalidity AND b.uid = s.uid
        AND b.folder = (SELECT name FROM folders WHERE id = s.folder_id))
)"""

#: Where a vault row "v" comes from, for a search: its folder "vf", its body "b" if indexed, and
#: the header cache's row "o" of it where it was archived from, if the cache has one, with that
#: row's folder "g".
_VAULT_ROWS = f"""
FROM {VAULT_SCHEMA}.messages v
    JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id
    LEFT JOIN bodies b ON b.account = v.account AND (
        (v.identity IS NOT NULL AND b.identity = v.identity)
        OR (v.identity IS NULL AND vf.name IS NOT NULL AND v.uid IS NOT NULL
            AND b.folder = vf.name AND b.uidvalidity = v.uidvalidity AND b.uid = v.uid)
        OR (v.identity IS NULL AND (vf.name IS NULL OR v.uid IS NULL) AND b.sha256 = v.sha256)
    )
    LEFT JOIN folders g ON g.account = vf.account AND g.name = vf.name
    LEFT JOIN server_messages o
        ON o.folder_id = g.id AND o.uidvalidity = v.uidvalidity AND o.uid = v.uid
"""


@dataclass(frozen=True, slots=True)
class Hit:
    """One message a search found.

    Attributes:
        kind: ``server`` for a header cache row, a copy on the server; ``vault`` for a vault
            copy the server has none of.
        id: Its row: in ``server_messages``, or in ``vault.db``'s ``messages``.
        account: The account id.
        folder: The folder it is in, or was archived from. Untrusted text (D20).
        internal_date: When the server received it (D18), in Unix seconds, or None.
        from_name: Its sender's name, or None. Untrusted text.
        from_address: Its sender's address, or None. Untrusted text.
        subject: Its subject, or None. Untrusted text.
        state: Where it lives.
    """

    kind: Literal["server", "vault"]
    id: int
    account: str
    folder: str
    internal_date: int | None
    from_name: str | None
    from_address: str | None
    subject: str | None
    state: MessageState


@dataclass(frozen=True, slots=True)
class SearchResults:
    """A page of what a search found.

    Attributes:
        hits: The messages, newest first.
        more: Whether more match, beyond this page.
    """

    hits: list[Hit]
    more: bool


def search(
    cache: sqlite3.Connection,
    query: Query | str,
    *,
    account: str | None = None,
    limit: int = 50,
    offset: int = 0,
    tz: tzinfo | None = None,
) -> SearchResults:
    """Find the messages that match a query, newest first.

    Args:
        cache: The header cache, with ``vault.db`` attached
            (:func:`~mail_archive.core.state.attach_vault`).
        query: The query, parsed or as typed.
        account: Only this account's mail; None for every account's.
        limit: The most hits to return.
        offset: How many to pass over first, for the next page.
        tz: The time zone that ``before:`` and ``after:`` days are in; None for the local one.

    Returns:
        A page of hits.

    Raises:
        QueryError: If the query can't be read.
        ValueError: If ``limit`` is below 1 or ``offset`` below 0.
    """
    if limit < 1 or offset < 0:
        raise ValueError(f"no page with limit {limit} and offset {offset}")
    if isinstance(query, str):
        query = parse_query(query)
    sql, params = _Plan(query, account, tz).sql()
    unmatched_vault_rows(cache)
    rows = cache.execute(sql, {**params, "limit": limit + 1, "offset": offset}).fetchall()
    page = rows[:limit]
    found = _hits(cache, [kind for kind, _ in page], [row_id for _, row_id in page])
    return SearchResults(found, more=len(rows) > limit)


class _Plan:
    """A query's SQL: which rows each of its terms lets through, on each side of the union.

    The server side reads header cache rows ``s``, in their folders ``f`` when a term needs
    them; the vault side reads vault rows ``v`` in their folders ``vf``, with their bodies ``b``
    and the cache's rows ``o`` of them where they were archived from (:data:`_VAULT_ROWS`).

    - **Words find their candidates through the indexes**, so a search never reads every row to
      find one. The words that must appear are looked up together, in one lookup of each index:
      a message matches them when its cached headers hold them all, or its own bytes do, which
      hold its headers too. That is every word in either, but for a message whose headers the
      server decodes otherwise than its bytes say, such as one in a charset no decoder knows,
      whose words are found only where they are all on one side. A negated word is looked up
      on its own, since it leaves out a message that holds it in either.
    - **The vault side** reads only vault rows that can lack a present server copy
      (:func:`~mail_archive.core.state.unmatched_vault_rows`): those its words match, or all of
      them for a query without words to look up. So it reads as many rows as match, however
      many only copies the vault holds, and :data:`VAULT_ON_SERVER` tells each exactly.
    """

    def __init__(self, query: Query, account: str | None, tz: tzinfo | None) -> None:
        """Plan a query.

        Args:
            query: The query.
            account: Only this account's mail, or None.
            tz: The time zone of its days, or None for the local one.
        """
        self.params: dict[str, object] = {"account": account}
        self.ctes: list[str] = []
        self.server: list[str] = []
        self.vault: list[str] = []
        self.tz = tz
        self.indexed = 0  # How many lookups go through the index, which numbers their CTEs.
        self.folders = False  # Whether a term reads the server row's folder, "f".
        # The terms the index finds together, in one lookup of each index: a message matches
        # them all when its headers do, or its own bytes do, which hold its headers too. Each
        # negated one is looked up on its own, as it must leave out a message that holds it in
        # either.
        together = [
            term
            for term in query.terms
            if isinstance(term, TextTerm) and not term.negated and len(term.text) >= _TRIGRAM
        ]
        if together:
            expression = " AND ".join(_fts(term.field, term.text) for term in together)
            server, vault = self._indexed(expression, drive=True)
            self.server.append(server)
            self.vault.append(vault)
        else:
            # The vault side reads only the vault rows that can lack a present server copy,
            # which search() keeps current (state.unmatched_vault_rows()), rather than test
            # every vault row; VAULT_ON_SERVER then tells exactly.
            self.vault.append(f"v.id IN temp.{UNMATCHED}")
        for term in query.terms:
            if any(term is found for found in together):
                continue
            server, vault = self._term(term)
            if term.negated:
                server, vault = f"NOT ({server})", f"NOT ({vault})"
            self.server.append(server)
            self.vault.append(vault)

    def sql(self) -> tuple[str, dict[str, object]]:
        """Write the statement.

        Returns:
            The statement, which takes ``:limit`` and ``:offset`` too, and its parameters.
        """
        server = " AND ".join(self.server)
        vault = " AND ".join(self.vault)
        with_ctes = f"WITH {', '.join(self.ctes)}" if self.ctes else ""
        folders = "CROSS JOIN folders f ON f.id = s.folder_id" if self.folders else ""
        # "+s.present" keeps SQLite from reading the rows through the index of present rows
        # by identity, which holds nearly all of them: it would fetch each row on its own. A
        # term that goes through the trigram index drives this side by row id instead.
        statement = f"""
            {with_ctes}
            SELECT kind, id FROM (
                SELECT 0 AS kind, s.id AS id, s.internal_date AS sort_date
                FROM server_messages s {folders}
                WHERE +s.present = 1 AND (:account IS NULL OR s.account = :account)
                    AND {server}
                UNION ALL
                SELECT 1, v.id, coalesce(v.internal_date, o.internal_date, b.date)
                {_VAULT_ROWS}
                WHERE v.missing_since IS NULL AND (:account IS NULL OR v.account = :account)
                    AND NOT {VAULT_ON_SERVER} AND {vault}
            )
            ORDER BY sort_date IS NULL, sort_date DESC, kind, id
            LIMIT :limit OFFSET :offset
        """  # noqa: S608 - built from constant fragments; every value is a parameter
        return statement, self.params

    def _param(self, value: object) -> str:
        """Add a parameter.

        Args:
            value: Its value.

        Returns:
            Its placeholder.
        """
        name = f"p{len(self.params)}"
        self.params[name] = value
        return f":{name}"

    def _term(self, term: Term) -> tuple[str, str]:
        """Write what one term lets through, before any negation.

        Args:
            term: The term.

        Returns:
            Its condition on the server side, and on the vault side. Neither is ever NULL,
            except where the term can't be known for a row, which then never matches.
        """
        match term:
            case TextTerm(field=term_field, text=text):
                if len(text) >= _TRIGRAM:
                    return self._indexed(_fts(term_field, text))
                return self._like(term_field, text)
            case FlagTerm(flag=flag):
                return self._flag(flag)
            case StateTerm(state=state):
                return self._state(state)
            case AttachmentTerm():
                return (
                    "coalesce(s.has_attachment, "  # noqa: S608 - a constant
                    f"(SELECT b.has_attachment FROM bodies b WHERE {_SERVER_BODY})) = 1",
                    "coalesce(b.has_attachment, o.has_attachment) = 1",
                )
            case FolderTerm(name=name):
                return self._folder(name)
            case DateTerm(before=before, day=day):
                start = datetime.combine(day, time(), tzinfo=self.tz)
                moment = self._param(int((start if self.tz else start.astimezone()).timestamp()))
                operator = "<" if before else ">="
                return (
                    f"s.internal_date {operator} {moment}",
                    f"coalesce(v.internal_date, o.internal_date, b.date) {operator} {moment}",
                )

    def _indexed(self, fts: str, *, drive: bool = False) -> tuple[str, str]:
        """Match text terms through the trigram indexes.

        The server side's candidates are the rows whose headers match, and the rows whose
        message's body matches, by identity or by where it was fetched from. A vault row
        matches by its own body, or, until its file is indexed, by the header cache's row of it
        where it was archived from.

        Args:
            fts: An FTS5 expression of quoted strings (:func:`_fts`), ANDed when several.
            drive: Whether these terms find the vault side's candidates, too: the vault rows
                they match among those that can lack a present server copy, so that the vault
                side reads as few rows as the matches, however many only copies the vault
                holds. Otherwise the condition tests the body and the header row that the
                vault side has joined.

        Returns:
            The two conditions.
        """
        expression = self._param(fts)
        n = self.indexed
        self.indexed += 1
        # Each index is read once: the header rows that match, and the bodies that match. The
        # joins from them are CROSS JOINs, which SQLite never reorders, so that each of these
        # short lists drives its join instead of a scan of every row probing it.
        self.ctes.append(
            f"h{n} AS MATERIALIZED ("  # noqa: S608 - the value is a placeholder
            f"SELECT rowid AS id FROM header_index WHERE header_index MATCH {expression})"
        )
        self.ctes.append(
            f"""b{n} AS MATERIALIZED (
                SELECT b.id, b.account, b.identity, b.folder, b.uidvalidity, b.uid, b.sha256
                FROM body_index CROSS JOIN bodies b ON b.id = body_index.rowid
                WHERE body_index MATCH {expression}
            )"""  # noqa: S608 - the value is a placeholder
        )
        self.ctes.append(
            f"""s{n} AS MATERIALIZED (
                SELECT id FROM h{n}
                UNION
                SELECT s.id FROM b{n} CROSS JOIN server_messages s
                    ON s.account = b{n}.account AND s.identity = b{n}.identity
                WHERE b{n}.identity IS NOT NULL
                UNION
                SELECT s.id FROM b{n}
                    CROSS JOIN folders f ON f.account = b{n}.account AND f.name = b{n}.folder
                    CROSS JOIN server_messages s ON s.folder_id = f.id
                        AND s.uidvalidity = b{n}.uidvalidity AND s.uid = b{n}.uid
                WHERE b{n}.folder IS NOT NULL AND s.identity IS NULL
            )"""  # noqa: S608 - names this plan made
        )
        if not drive:
            body = f"ifnull(b.id IN (SELECT id FROM b{n}), 0)"  # noqa: S608 - a name this made
            return f"s.id IN s{n}", f"({body} OR ifnull(o.id IN h{n}, 0))"
        # The vault rows whose body matches, by its key (BodyKey.of), or whose header row where
        # they were archived from, no longer present, does: only those that can lack a present
        # server copy, as no other is on the vault side.
        self.ctes.append(
            f"""v{n} AS MATERIALIZED (
                SELECT id FROM (
                    SELECT v.id FROM b{n} CROSS JOIN {VAULT_SCHEMA}.messages v
                        ON v.account = b{n}.account AND v.identity = b{n}.identity
                    WHERE b{n}.identity IS NOT NULL
                    UNION
                    SELECT v.id FROM b{n}
                        CROSS JOIN {VAULT_SCHEMA}.folders vf
                            ON vf.account = b{n}.account AND vf.name = b{n}.folder
                        CROSS JOIN {VAULT_SCHEMA}.messages v ON v.folder_id = vf.id
                            AND v.uidvalidity = b{n}.uidvalidity AND v.uid = b{n}.uid
                    WHERE b{n}.folder IS NOT NULL AND v.identity IS NULL
                    UNION
                    SELECT v.id FROM b{n}
                        CROSS JOIN {VAULT_SCHEMA}.folders vf ON vf.account = b{n}.account
                        CROSS JOIN {VAULT_SCHEMA}.messages v
                            ON v.folder_id = vf.id AND v.sha256 = b{n}.sha256
                    WHERE b{n}.sha256 IS NOT NULL
                    UNION
                    SELECT v.id FROM h{n} CROSS JOIN server_messages o ON o.id = h{n}.id
                        CROSS JOIN folders g ON g.id = o.folder_id
                        CROSS JOIN {VAULT_SCHEMA}.folders vf
                            ON vf.account = g.account AND vf.name = g.name
                        CROSS JOIN {VAULT_SCHEMA}.messages v ON v.folder_id = vf.id
                            AND v.uidvalidity = o.uidvalidity AND v.uid = o.uid
                    WHERE o.present = 0
                )
                -- "+": a filter of each match. As an index constraint, SQLite would try every
                -- row of the table against each match.
                WHERE +id IN temp.{UNMATCHED}
            )"""  # noqa: S608 - names this plan made
        )
        return f"s.id IN s{n}", f"v.id IN v{n}"

    def _like(self, term_field: Field, text: str) -> tuple[str, str]:
        """Match a text term too short for the trigram index with LIKE, outside body text.

        A row whose headers sync couldn't read is matched in its body's headers instead.

        Args:
            term_field: Where the text must appear.
            text: The text, one or two characters.

        Returns:
            The two conditions.
        """
        escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = self._param(f"%{escaped}%")

        def any_of(alias: str, columns: Iterable[str]) -> str:
            return " OR ".join(
                f"ifnull({alias}.{column} LIKE {pattern} ESCAPE '\\', 0)" for column in columns
            )

        server_columns, body_columns = _SERVER_COLUMNS[term_field], _BODY_COLUMNS[term_field]
        server = (
            f"({any_of('s', server_columns)} OR (s.unreadable_headers = 1 AND EXISTS ("  # noqa: S608
            f"SELECT 1 FROM bodies b WHERE {_SERVER_BODY} AND ({any_of('b', body_columns)}))))"
        )
        vault = f"({any_of('b', body_columns)} OR {any_of('o', server_columns)})"
        return server, vault

    def _flag(self, flag: str) -> tuple[str, str]:
        """Match ``is:``. A row's flags are the server's; a vault copy's, its file name's.

        Args:
            flag: ``unread``, ``read`` or ``starred``.

        Returns:
            The two conditions. A row whose flags sync couldn't read matches neither way.
        """
        if flag == "starred":
            needle, letter, present = "\\Flagged", "F", True
        else:
            needle, letter, present = "\\Seen", "S", flag == "read"
        placeholder = self._param(json.dumps(needle))
        found = "> 0" if present else "= 0"
        glob = f"v.file_name {'' if present else 'NOT '}GLOB '*[:;]2,*{letter}*'"
        return f"instr(s.flags, {placeholder}) {found}", glob

    def _state(self, state: str) -> tuple[str, str]:
        """Match ``state:``.

        Args:
            state: ``server``, ``vault``, ``only`` or ``backup``.

        Returns:
            The two conditions. A server row is never only copy; a vault row the server has no
            copy of is never server only.
        """
        self.folders = True  # SERVER_IN_VAULT matches by the folder's name.
        match state:
            case "server":
                return f"NOT {SERVER_IN_VAULT}", "0"
            case "vault":
                return SERVER_IN_VAULT, f"NOT {VAULT_ONLY_COPY}"
            case "only":
                return "0", VAULT_ONLY_COPY
            case _:
                return SERVER_BACKED_UP, "v.backed_up_at IS NOT NULL"

    def _folder(self, name: str) -> tuple[str, str]:
        """Match ``in:``: a folder by name in any case, a special-use folder, or a Gmail label.

        Args:
            name: The name, as typed.

        Returns:
            The two conditions.
        """
        self.folders = True
        use, label = _ROLES.get(name.lower(), (None, None))
        typed = self._param(name)
        special = self._param(use)
        tag = self._param(label)

        def labeled(column: str) -> str:
            return (
                f"EXISTS (SELECT 1 FROM json_each(iif(json_valid({column}), {column}, '[]')) "  # noqa: S608
                f"WHERE value = {typed} COLLATE NOCASE OR value = {tag})"
            )

        server = (
            f"(f.name = {typed} COLLATE NOCASE OR ifnull(f.special_use = {special}, 0) "
            f"OR {labeled('s.labels')})"
        )
        vault = (
            f"(ifnull({VAULT_FOLDER_NAME} = {typed} COLLATE NOCASE, 0) "
            f"OR ifnull(g.special_use = {special}, 0) OR {labeled('v.labels')})"
        )
        return server, vault


def _hits(cache: sqlite3.Connection, kinds: Sequence[int], ids: Sequence[int]) -> list[Hit]:
    """Read a page of hits, in order, with their states.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        kinds: Each hit's side: 0 for a server row, 1 for a vault row.
        ids: Each hit's row.

    Returns:
        The hits.
    """
    server_ids = [row_id for kind, row_id in zip(kinds, ids, strict=True) if kind == 0]
    vault_ids = [row_id for kind, row_id in zip(kinds, ids, strict=True) if kind == 1]
    server = {
        row[0]: row[1:]
        for row in cache.execute(
            f"""
            SELECT s.id, s.account, f.name, s.internal_date,
                coalesce(s.from_name, b.from_name), coalesce(s.from_address, b.from_address),
                coalesce(s.subject, b.subject)
            FROM server_messages s JOIN folders f ON f.id = s.folder_id
                LEFT JOIN bodies b ON s.unreadable_headers = 1 AND {_SERVER_BODY}
            WHERE s.id IN (SELECT value FROM json_each(?))
            """,  # noqa: S608 - the fragments are constants
            (json.dumps(server_ids),),
        )
    }
    vault = {
        row[0]: row[1:]
        for row in cache.execute(
            f"""
            SELECT v.id, v.account, {VAULT_FOLDER_NAME},
                coalesce(v.internal_date, o.internal_date, b.date),
                coalesce(b.from_name, o.from_name), coalesce(b.from_address, o.from_address),
                coalesce(b.subject, o.subject)
            {_VAULT_ROWS}
            WHERE v.id IN (SELECT value FROM json_each(?))
            """,  # noqa: S608 - the fragments are constants
            (json.dumps(vault_ids),),
        )
    }
    server_states = server_row_states(cache, server_ids)
    vault_states = vault_row_states(cache, vault_ids)
    found = []
    for kind, row_id in zip(kinds, ids, strict=True):
        rows, states = (server, server_states) if kind == 0 else (vault, vault_states)
        state = states.get(row_id)
        if row_id not in rows or state is None:
            continue  # Changed since the search, as by a sync in another thread.
        account, folder, internal_date, from_name, from_address, subject = rows[row_id]
        found.append(
            Hit(
                "server" if kind == 0 else "vault",
                row_id,
                account,
                folder,
                internal_date,
                from_name,
                from_address,
                subject,
                state,
            )
        )
    return found
