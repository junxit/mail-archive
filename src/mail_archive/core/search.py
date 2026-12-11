"""Search: every message the header cache or the vault knows, offline, with a small query language.

**The index** lives in ``cache.db`` (``migrations/cache/0004_search.sql``), as two contentless
FTS5 tables with the trigram tokenizer and ``remove_diacritics 1``: any run of three or more
characters matches, inside a word too, ignoring case and accents, so "isket" finds "Brisket" and
"cafe" finds "Café".

- ``header_index``: each cached message's subject, sender and recipients. Triggers on
  ``server_messages`` keep it in step, so sync indexes headers as it writes them.
- ``body_index``: what a message's own bytes say, its headers and body text, one row per row of
  ``bodies``. :func:`index_body` is the hook that fills it. :func:`index_vault` reads archived
  mail's files into it, and the reader (#8) the mail it opens. Both read the text of HTML parts
  too (:func:`mail_archive.core.mime.read_document`), marked with a later :class:`BodyText`,
  so that bodies indexed earlier from text/plain parts alone are indexed again.

**The query language** (docs/PLAN.md §4), parsed by :func:`parse_query`. Every term must match:

- words and ``"quoted phrases"``, anywhere in the subject, names, addresses or body;
- ``from:``, ``to:`` (To or Cc) and ``subject:``, each with a word or a quoted phrase;
- ``from:me`` and ``to:me``: from, or to, one of my addresses, which :func:`search` is given
  (``me``): each account's address from the config, and from #18 its identities';
- ``has:attachment``; ``is:unread``, ``is:read``, ``is:starred``;
- ``is:needs-reply``: mail to me, not from me, outside Junk and Trash, with no later message
  from me in its conversation (#10), wherever that is, Sent included, on the server, gone from
  it, or only in the vault (#159), a draft not counting;
- ``state:server``, ``state:vault``, ``state:only``, ``state:backup`` (decisions D10);
- ``in:FOLDER``: a folder's name, any case; ``inbox``, ``sent``, ``drafts``, ``trash``,
  ``junk`` or ``spam``, ``archive`` and ``all`` also name the folder of that special use, and on
  Gmail a label;
- ``before:YYYY-MM-DD`` and ``after:YYYY-MM-DD``, by the day the server received the message
  (INTERNALDATE) in the local time zone (D18): ``after:`` includes its day, ``before:`` doesn't;
  and the same with a time ago, ``after:30d``, ``before:2w``, ``after:6m``, ``before:1y``: the
  day that many days, weeks, months or years before today, so ``after:0d`` is today;
- ``-`` before any term leaves out what it matches.

A text term shorter than three characters can't use the trigram index, so it falls back to
``LIKE`` over the subject, names and addresses, which leaves out body text. A term that can't be
known for a message, such as the flags of one whose headers sync couldn't read, never matches
it, negated or not. Every value reaches SQLite as a bound parameter; an FTS5 expression is one
too, with each term quoted as an FTS5 string, so nothing typed is ever read as FTS5 or SQL.

**What a search finds.** Each message the server has, once per folder holding it, and each vault
copy the server has none of, such as only-copy mail, from its file's own headers. Each hit
carries its state (:mod:`mail_archive.core.state`), and they come newest first by INTERNALDATE:
a vault copy without one by its cache row's, else by its Date header (D18), and a message with
no date at all, such as one whose headers sync couldn't read, last.

**A retired account** (D7, #116) is found through its vault copies alone, each once: nothing
reads its server, so its mail that has no copy can't be opened, and its header cache rows, which
retiring it leaves as they were, are no part of a search. This module never reads the config
file, so the caller names the retired ids (:func:`search`'s ``retired``); an id the file lists
again is not one of them, and searches as any other account does.

Typical usage example:

    with attach_vault(cache, vault):
        index_vault(cache, vault)
        for hit in search(cache, 'from:ines "lunch on friday" -is:read').hits:
            print(hit.state.glyph, safe_line(hit.subject or ""))
"""

import calendar
import email
import email.parser
import json
import logging
import re
import sqlite3
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from email import policy
from email.message import EmailMessage
from enum import IntEnum, StrEnum
from time import localtime
from typing import Literal

from mail_archive.core.conversations import VAULT_THREAD_TABLE, own_copies
from mail_archive.core.db import cache_transaction, read_transaction
from mail_archive.core.identity import normalize_address
from mail_archive.core.imap import threading_fields
from mail_archive.core.state import (
    ANY_BACKED_UP,
    SERVER_BACKED_UP,
    SERVER_IN_VAULT,
    VAULT_FOLDER_NAME,
    VAULT_ON_SERVER_BY_IDENTITY,
    VAULT_ON_SERVER_BY_JOURNAL,
    VAULT_ON_SERVER_BY_MESSAGE_ID,
    VAULT_SCHEMA,
    VAULT_SHOWS_ONLY_COPY,
    MessageState,
    server_row_states,
    vault_row_states,
)
from mail_archive.core.text import replace_surrogates, safe_line
from mail_archive.core.vault import Vault, message_id_of, read_file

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


@dataclass(frozen=True, slots=True)
class RelativeDateTerm:
    """``before:`` or ``after:`` with a time ago, such as ``after:30d`` (#12): the day that many
    days, weeks, months or years before today, in the local time zone, taken as
    :class:`DateTerm` takes a day. Today is the search's, so a saved view moves on with the
    calendar.

    Attributes:
        before: True for ``before:``, False for ``after:``.
        count: How many.
        unit: ``d`` days, ``w`` weeks, ``m`` months or ``y`` years.
        negated: Whether it leaves out what it matches.
    """

    before: bool
    count: int
    unit: Literal["d", "w", "m", "y"]
    negated: bool = False


@dataclass(frozen=True, slots=True)
class MeTerm:
    """``from:me`` or ``to:me`` (#12): mail from one of my addresses, or to one, in To or Cc.
    My addresses are the search's ``me``: the config's accounts', and, from #18, identities'.

    Attributes:
        field: :attr:`Field.FROM` or :attr:`Field.TO`.
        negated: Whether it leaves out what it matches.
    """

    field: Literal[Field.FROM, Field.TO]
    negated: bool = False


@dataclass(frozen=True, slots=True)
class NeedsReplyTerm:
    """``is:needs-reply`` (#12): mail to me, not from me, outside Junk and Trash, with no later
    message from me in its conversation (#10).

    Attributes:
        negated: Whether it leaves out what it matches.
    """

    negated: bool = False


#: One term of a query.
type Term = (
    TextTerm
    | FlagTerm
    | StateTerm
    | AttachmentTerm
    | FolderTerm
    | DateTerm
    | RelativeDateTerm
    | MeTerm
    | NeedsReplyTerm
)


@dataclass(frozen=True, slots=True)
class Query:
    """A parsed query: every term must match.

    Attributes:
        terms: The terms, in the order typed.
    """

    terms: tuple[Term, ...]


#: Reads an operator's value into its term: (value, negated, position) -> term.
type OperatorParser = Callable[[str, bool, int], Term]


@dataclass(frozen=True, slots=True)
class Operator:
    """One operator of the query language.

    Attributes:
        parse: Reads its value into its term.
        example: How it is written, for the error that a missing value gets, such as
            ``from:alice``.
    """

    parse: OperatorParser
    example: str


#: An operator's name: letters only, then a colon.
_OPERATOR = re.compile(r"([A-Za-z]+):")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
#: A time ago: a count, then d, w, m or y, in either case.
_AGO = re.compile(r"([0-9]{1,6})([dwmy])", re.IGNORECASE)

#: What ``from:`` and ``to:`` take, in any case, for my addresses.
ME = "me"

_FLAGS = ("unread", "read", "starred")
_NEEDS_REPLY = "needs-reply"
_STATES = ("server", "vault", "only", "backup")


def _text(term_field: Field) -> OperatorParser:
    """Make the parser of a text operator: ``from:me`` and ``to:me`` are my addresses.

    Args:
        term_field: Where its term looks.

    Returns:
        The parser.
    """

    def parse(value: str, negated: bool, position: int) -> Term:
        if term_field in (Field.FROM, Field.TO) and value.lower() == ME:
            return MeTerm(term_field, negated)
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
    """Parse ``is:``: a flag, or ``needs-reply``."""
    chosen = _choice("is", value, (*_FLAGS, _NEEDS_REPLY), position)
    if chosen == _NEEDS_REPLY:
        return NeedsReplyTerm(negated)
    return FlagTerm(chosen, negated)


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
    """Make the parser of ``before:`` or ``after:``: a day, or a time ago (#12).

    Args:
        before: True for ``before:``.

    Returns:
        The parser.
    """
    name = "before" if before else "after"

    def parse(value: str, negated: bool, position: int) -> Term:
        ago = _AGO.fullmatch(value)
        if ago is not None:
            unit = ago.group(2).lower()
            return RelativeDateTerm(before, int(ago.group(1)), unit, negated)
        try:
            if not _DAY.fullmatch(value):
                raise ValueError
            day = date.fromisoformat(value)
        except ValueError:
            raise QueryError(
                f"{name}: needs a day written YYYY-MM-DD, such as {name}:2026-01-31, or a time "
                f"ago in days, weeks, months or years, such as {name}:30d, {name}:2w, "
                f'{name}:6m or {name}:1y; not "{value}"',
                position,
            ) from None
        return DateTerm(before, day, negated)

    return parse


#: Each operator, by name: what reads its value, and an example of it. A name is letters only
#: (:data:`_OPERATOR`). #12's to:me, from:me, relative dates and is:needs-reply are values of
#: operators here, each read into a term of its own (:class:`MeTerm`, :class:`RelativeDateTerm`
#: and :class:`NeedsReplyTerm`), which ``_Plan._term()`` writes as SQL with what
#: :func:`search` is given for them: my addresses for "me", and the time for a time ago.
OPERATORS: dict[str, Operator] = {
    "from": Operator(_text(Field.FROM), "from:alice"),
    "to": Operator(_text(Field.TO), "to:alice"),
    "subject": Operator(_text(Field.SUBJECT), 'subject:"lunch on friday"'),
    "has": Operator(_has, "has:attachment"),
    "is": Operator(_is, "is:unread"),
    "state": Operator(_state, "state:only"),
    "in": Operator(_in, "in:inbox"),
    "before": Operator(_date(before=True), "before:2026-01-31"),
    "after": Operator(_date(before=False), "after:2026-01-31"),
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
    _check_characters(text)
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
            if text[position] == "-" and _OPERATOR.match(text, position + 1):
                raise QueryError(
                    f"the '-' at character {start + 1} is doubled; one '-' leaves out what "
                    "follows it, as in -from:alice",
                    start,
                )
        term, position = _term(text, position, start, negated)
        terms.append(term)
    if not terms:
        raise QueryError("there's nothing to search for", 0)
    return Query(tuple(terms))


def _check_characters(text: str) -> None:
    """Refuse what no message's text can hold, and SQLite can't take.

    Args:
        text: The query.

    Raises:
        QueryError: At a NUL character, or a surrogate on its own, as invalid UTF-8 in a
            command's arguments decodes to.
    """
    for position, character in enumerate(text):
        code = ord(character)
        if code == 0:
            raise QueryError(
                f"the query holds a NUL character, at character {position + 1}, which no "
                "message's text holds",
                position,
            )
        if 0xD800 <= code <= 0xDFFF:
            raise QueryError(
                f"the query holds bytes that aren't text, at character {position + 1}: "
                "write it in UTF-8",
                position,
            )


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
    known = OPERATORS.get(name)
    if known is None:
        # Before the value is read, which an unknown operator's may not be, as with re:"lunch".
        value = _loose_value(text, operator.end())
        names = ", ".join(f"{one}:" for one in OPERATORS)
        raise QueryError(
            f"there's no operator {operator.group(1)}: (at character {start + 1}); the "
            f"operators are {names}. To search for the text itself, put it in quotes: "
            f'"{operator.group(1)}:{value}"',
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
            f"{known.example}",
            start,
        )
    return known.parse(value, negated, start), end


def _loose_value(text: str, position: int) -> str:
    """Read what follows an unknown operator's colon, for its error, never failing.

    Args:
        text: The query.
        position: Where the value starts.

    Returns:
        A quoted phrase's text, or the word up to white space, without quotes.
    """
    if position < len(text) and text[position] == '"':
        close = text.find('"', position + 1)
        value = text[position + 1 :] if close < 0 else text[position + 1 : close]
    else:
        end = position
        while end < len(text) and not text[end].isspace():
            end += 1
        value = text[position:end]
    return value.replace('"', "")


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

    A body indexed with less is indexed again by whatever covers more: an archive or a search
    of the command line, or the reader opening the message, indexes what ``PLAIN`` indexed
    again with ``HTML``.
    """

    PLAIN = 1  # its text/plain parts
    HTML = 2  # its text/plain parts, and its HTML parts converted to text (mime.read_document)


#: The most characters of body text indexed for one message. A trigram index grows with every
#: character, and no message written by a person runs this long.
MAX_BODY_TEXT = 256 * 1024

#: How much body text, in characters as stored, :func:`index_vault` gathers before it writes,
#: even mid-batch. One transaction then writes less than this, plus one body of at most
#: :data:`MAX_BODY_TEXT`, and holds ``cache.db``'s write lock for tens of milliseconds, where a
#: batch of 100 long messages held it for seconds, while indexing an opened message waits for
#: it (#113). On a mix of mail, four times as much doubled the longest hold, and saved 4% of
#: the time indexing takes.
BATCH_TEXT = 64 * 1024

#: The deepest a MIME part is read, counting the message itself as level 0: as deep as Dovecot
#: parses, and as the IMAP adapter reads a ``BODYSTRUCTURE``. A message can nest parts far
#: deeper, which no person writes, and reading them part by part would exhaust the stack.
MAX_PART_DEPTH = 100

#: The blank line that ends a message's header, so that its fields are read from the header
#: alone, never by splitting a big message's every line.
_HEADER_END = re.compile(rb"\r?\n\r?\n")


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
        message_id: The first Message-ID field, normalized, as a vault copy's identity reads
            it (:func:`~mail_archive.core.vault.message_id_of`), or None.
        in_reply_to: The first In-Reply-To field, unfolded, or None.
        references: The first References field, unfolded, or None. With ``message_id`` and
            ``in_reply_to``, what threads mail the header cache has no row for (#103), as sync
            reads a header row's.
    """

    subject: str | None = None
    from_name: str | None = None
    from_address: str | None = None
    recipients: tuple[str, ...] = ()
    date: int | None = None
    has_attachment: bool = False
    body: str = ""
    message_id: str | None = None
    in_reply_to: str | None = None
    references: str | None = None


def read_document(raw: bytes, *, html: Callable[[str], str] | None = None) -> Document:
    """Read what a message's bytes say, for the index: its headers, and its text parts.

    It never fails on a malformed message: a header that can't be read is left out, and a part
    whose charset isn't known is decoded as UTF-8 with replacement characters. Parts of an
    attached message count too, down to :data:`MAX_PART_DEPTH` levels. A message nested too
    deeply for Python's parser to read at all gives its top-level headers alone.

    Args:
        raw: The message's bytes, as the server sent them.
        html: Turns an HTML part's text into plain text. Given one, as
            :func:`mail_archive.core.mime.read_document` does, the text/html parts are read
            too, which :attr:`BodyText.HTML` covers; else only the text/plain parts are.

    Returns:
        What it says.
    """
    try:
        message = email.message_from_bytes(raw, policy=policy.default)
        parts = list(_parts(message)) if isinstance(message, EmailMessage) else []
    except RecursionError:
        # The parser recurses once a level, and a crafted message can nest a thousand.
        logger.debug("a message nests its parts too deeply to read; reading its headers alone")
        message = email.parser.BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
        parts = []
    if not isinstance(message, EmailMessage):  # policy.default always makes one.
        return Document()
    sender = next(iter(_addresses(message, "from")), None)
    recipients: list[str] = []
    for name, address in (*_addresses(message, "to"), *_addresses(message, "cc")):
        recipients += [part for part in (name, address) if part]
    texts: list[str] = []
    length = 0
    for part in parts:
        if length >= MAX_BODY_TEXT:
            break
        content_type = part.get_content_type()
        if content_type == "text/plain" and not _is_attachment(part):
            text = _part_text(part)
        elif html is not None and content_type == "text/html" and not _is_attachment(part):
            text = html(_part_text(part))
        else:
            continue
        texts.append(text)
        length += len(text)
    # Read from the header's bytes, as sync reads a header row's, so that both thread alike
    # (#103), and as the minimal fetch reads a minimal row's (#136). Its Date stays the one the
    # email package reads (_date_header()).
    end = _HEADER_END.search(raw)
    header = raw if end is None else raw[: end.end()]
    threading = threading_fields(header)
    return Document(
        subject=_header(message, "subject"),
        from_name=None if sender is None else sender[0],
        from_address=None if sender is None else sender[1],
        recipients=tuple(recipients),
        date=_date_header(message),
        has_attachment=any(_is_attachment(part) for part in parts),
        body=replace_surrogates("\n".join(texts)[:MAX_BODY_TEXT]),
        message_id=message_id_of(header),
        in_reply_to=threading.in_reply_to,
        references=threading.references,
    )


def _parts(message: EmailMessage) -> Iterator[EmailMessage]:
    """Walk a message's MIME parts in order, as ``walk()`` does, without recursion.

    Args:
        message: The message.

    Yields:
        Each part, the message itself first, down to :data:`MAX_PART_DEPTH` levels.
    """
    stack: list[tuple[EmailMessage, int]] = [(message, 0)]
    while stack:
        part, depth = stack.pop()
        yield part
        if depth < MAX_PART_DEPTH and part.is_multipart():
            children = part.get_payload()
            if isinstance(children, list):
                stack.extend((child, depth + 1) for child in reversed(children))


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

    The archive's indexer (:func:`index_vault`) calls it with each vault file's text, and the
    reader (:func:`mail_archive.core.opening.index_opened`) with each message it opens, both
    with the text of HTML parts too, under :attr:`BodyText.HTML`.

    Whatever text it is given, the body is cut to :data:`MAX_BODY_TEXT` characters, and each
    surrogate on its own in any field, which SQLite can't store, becomes U+FFFD. A body indexed
    from a later source than ``source`` stands: a plain-text indexer never undoes an HTML one.
    It runs in the caller's transaction when one is open, so that many bodies can be indexed in
    one, and else in one of its own, which locks ``cache.db`` alone
    (:func:`~mail_archive.core.db.cache_transaction`): an attached ``vault.db`` that another
    connection is writing, as an archive does, never makes it wait.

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
    with cache_transaction(cache):
        return _store_body(cache, account, key, document, source, now)


def _storable(document: Document) -> Document:
    """Make a document fit to store: its body cut to the most indexed, and no lone surrogate.

    Args:
        document: The document, from any reader.

    Returns:
        The same document, so changed.
    """

    def clean(text: str | None) -> str | None:
        return None if text is None else replace_surrogates(text)

    return replace(
        document,
        subject=clean(document.subject),
        from_name=clean(document.from_name),
        from_address=clean(document.from_address),
        recipients=tuple(replace_surrogates(one) for one in document.recipients),
        body=replace_surrogates(document.body[:MAX_BODY_TEXT]),
        message_id=clean(document.message_id),
        in_reply_to=clean(document.in_reply_to),
        references=clean(document.references),
    )


def _store_body(
    cache: sqlite3.Connection,
    account: str,
    key: BodyKey,
    document: Document,
    source: BodyText,
    now: int,
    *,
    gm_thrid: int | None = None,
) -> bool:
    """Do what :func:`index_body` says, in the caller's transaction.

    Args:
        cache: The header cache, in a transaction.
        account: The account id.
        key: The body's key.
        document: What to index.
        source: What its text covers.
        now: The time, in Unix seconds.
        gm_thrid: The X-GM-THRID that ``vault.db`` records for the message's vault copy, on
            Gmail (#157), which threads the body; None keeps the one it has.

    Returns:
        True if it was indexed.
    """
    document = _storable(document)
    condition, params = key.condition("b")
    row = cache.execute(
        f"SELECT id, source, gm_thrid FROM bodies b WHERE b.account = ? AND {condition}",  # noqa: S608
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
        document.message_id,
        document.in_reply_to,
        document.references,
    )
    if row is None:
        # A new body waits for conversations.update() to thread it (to_thread, #103).
        body_id = cache.execute(
            "INSERT INTO bodies (account, identity, folder, uidvalidity, uid, sha256, source, "
            "subject, from_name, from_address, recipients, date, has_attachment, indexed_at, "
            "message_id, in_reply_to, refs, gm_thrid) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?, ?, ?)",
            (
                account,
                key.identity,
                key.folder,
                key.uidvalidity,
                key.uid,
                key.sha256,
                *values,
                gm_thrid,
            ),
        ).lastrowid
    else:
        body_id = row[0]
        cache.execute(
            "UPDATE bodies SET source = ?, subject = ?, from_name = ?, from_address = ?, "
            "recipients = ?, date = ?, has_attachment = ?, indexed_at = ?, message_id = ?, "
            "in_reply_to = ?, refs = ? WHERE id = ?",
            (*values, body_id),
        )
        if gm_thrid is not None and gm_thrid != row[2]:
            _give_gm_thrids(cache, [(gm_thrid, body_id)])
        cache.execute("DELETE FROM body_index WHERE rowid = ?", (body_id,))
    sender = " ".join(part for part in (document.from_name, document.from_address) if part)
    cache.execute(
        "INSERT INTO body_index (rowid, subject, sender, recipients, body) VALUES (?, ?, ?, ?, ?)",
        (body_id, document.subject, sender or None, values[4], document.body),
    )
    return True


def stale_bodies(cache: sqlite3.Connection, source: BodyText) -> list[tuple[str, BodyKey]]:
    """List the bodies indexed from less than a source covers, to be indexed again.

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
#: :source covers, under its key (BodyKey.of), with the X-GM-THRID the row records on Gmail
#: (#157). Only a row with an identity has one: vault.db keeps it beside an X-GM-MSGID.
_VAULT_BODY_INDEXED = """CASE
    WHEN v.identity IS NOT NULL THEN EXISTS (
        SELECT 1 FROM bodies b
        WHERE b.account = v.account AND b.identity = v.identity AND b.source >= :source
            AND (v.gm_thrid IS NULL OR b.gm_thrid = v.gm_thrid)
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

#: Of a vault row "v" that :data:`_VAULT_BODY_INDEXED` finds unindexed: the body that lacks
#: only the X-GM-THRID the row records, as one indexed before vault.db recorded it does, which
#: takes it without its file being read again; else NULL.
_VAULT_BODY_WITHOUT_THREAD = """CASE WHEN v.gm_thrid IS NOT NULL THEN (
    SELECT b.id FROM bodies b
    WHERE b.account = v.account AND b.identity = v.identity AND b.source >= :source
) END"""


def _give_gm_thrids(cache: sqlite3.Connection, given: Sequence[tuple[int, int]]) -> None:
    """Give bodies the X-GM-THRID that ``vault.db`` records for their copies, on Gmail (#157),
    in the caller's transaction: each is threaded again, by it (``to_thread``, which
    :func:`~mail_archive.core.conversations.update` reads).

    Args:
        cache: The header cache, in a transaction.
        given: Each body's X-GM-THRID, and its id.
    """
    cache.executemany("UPDATE bodies SET gm_thrid = ?, to_thread = 1 WHERE id = ?", given)


def index_vault(
    cache: sqlite3.Connection,
    vault: Vault,
    *,
    account: str | None = None,
    source: BodyText = BodyText.PLAIN,
    reader: Callable[[bytes], Document] = read_document,
    progress: Callable[[IndexProgress], object] | None = None,
    batch_size: int = 100,
    batch_text: int = BATCH_TEXT,
    clock: Callable[[], datetime] = _now,
) -> IndexResult:
    """Index the archived mail that isn't indexed yet, from its vault files.

    Each vault file whose message has no body in the index, or only one indexed from less than
    ``source`` covers, is read and indexed (:func:`index_body`), once per key. A file
    rebuild-index found missing is passed over. One that can't be read, or whose contents the
    reader can't make out, is reported, logged by its path alone, and left for the next run;
    the others are indexed all the same. Files are read in batches, and what a batch's files say
    is written in one transaction once they are read, or sooner, each time their body text
    reaches ``batch_text``: so that a transaction holds ``cache.db``'s write lock briefly, and
    never while files are read, as indexing an opened message waits for it. Ctrl-C keeps what
    was written. A transaction locks ``cache.db`` alone
    (:func:`~mail_archive.core.db.cache_transaction`), never the attached ``vault.db``: an
    archive writing ``vault.db`` and the indexing never wait for each other.

    On Gmail a body also keeps the X-GM-THRID that ``vault.db`` records for its copy (#157),
    which threads it into Gmail's conversation. A body indexed before ``vault.db`` recorded it,
    as by an earlier version, or by the reader, takes it without its file being read again,
    first, and is threaded again.

    Args:
        cache: The header cache, with ``vault.db`` attached
            (:func:`~mail_archive.core.state.attach_vault`).
        vault: The vault, whose files are read.
        account: Only this account's mail; None for every account's.
        source: What the reader's text covers. The command line passes
            :attr:`BodyText.HTML`, with :func:`mail_archive.core.mime.read_document`, which
            adds the text of HTML parts, so that what ``PLAIN`` indexed is indexed again.
        reader: Reads a file's bytes into what is indexed.
        progress: Called with an :class:`IndexProgress` after each batch.
        batch_size: How many files one batch reads.
        batch_text: Once the body text a batch hasn't written reaches this many characters, as
            stored (cut to :data:`MAX_BODY_TEXT`), it is written before the batch reads on.
        clock: Tells the time, for ``indexed_at``.

    Returns:
        What it did.

    Raises:
        ValueError: If ``batch_size`` or ``batch_text`` is below 1.
    """
    if batch_size < 1:
        raise ValueError(f"a batch holds at least one file, not {batch_size}")
    if batch_text < 1:
        raise ValueError(f"a batch writes at least one character at a time, not {batch_text}")
    rows = cache.execute(
        f"""
        SELECT v.account, vf.path, v.file_name, v.identity, vf.name, v.uidvalidity, v.uid,
            v.sha256, v.gm_thrid, {_VAULT_BODY_WITHOUT_THREAD}
        FROM {VAULT_SCHEMA}.messages v JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id
        WHERE v.missing_since IS NULL AND (:account IS NULL OR v.account = :account)
            AND NOT {_VAULT_BODY_INDEXED}
        ORDER BY v.id
        """,  # noqa: S608 - the fragments are constants
        {"account": account, "source": int(source)},
    ).fetchall()
    work: dict[tuple[str, BodyKey], tuple[str, str, int | None]] = {}
    threads: list[tuple[int, int]] = []
    for owner, path, file_name, identity, folder, uidvalidity, uid, sha256, thrid, body in rows:
        if body is not None:
            threads.append((thrid, body))  # Indexed, but before vault.db recorded the id.
            continue
        key = BodyKey.of(
            identity=identity, folder=folder, uidvalidity=uidvalidity, uid=uid, sha256=sha256
        )
        if key is not None:
            work.setdefault((owner, key), (f"{owner}/{path}", file_name, thrid))
    if threads:
        with cache_transaction(cache):
            _give_gm_thrids(cache, threads)
        logger.debug("gave %d archived Gmail messages their conversations' ids", len(threads))
    result = IndexResult()

    def write(documents: list[tuple[str, BodyKey, Document, int | None]]) -> None:
        now = int(clock().timestamp())
        with cache_transaction(cache):
            for owner, key, document, thrid in documents:
                result.indexed += _store_body(
                    cache, owner, key, document, source, now, gm_thrid=thrid
                )

    items = list(work.items())
    for start in range(0, len(items), batch_size):
        documents = []
        text = 0
        for (owner, key), (directory, file_name, thrid) in items[start : start + batch_size]:
            relative = f"{directory}/cur/{file_name}"
            try:
                raw = read_file(vault.maildir / relative)
            except OSError as error:
                why = error.strerror or str(error)
                logger.warning("couldn't index %s: %s", safe_line(relative), why)
                result.failed.append((relative, why))
                continue
            try:
                document = reader(raw)
            except Exception as error:  # A bug a message could trigger: it costs that one alone.
                # Only the error's kind: what it says could quote the message (D16).
                why = f"its contents couldn't be read ({type(error).__name__})"
                logger.warning("couldn't index %s: %s", safe_line(relative), why)
                result.failed.append((relative, why))
                continue
            documents.append((owner, key, document, thrid))
            text += min(len(document.body), MAX_BODY_TEXT)
            if text >= batch_text:  # So that the lock is free while the next files are read.
                write(documents)
                documents, text = [], 0
        if documents:
            write(documents)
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

#: The header cache's columns that hold JSON lists, such as ``["Ines Moreau",null]``.
_LISTS = frozenset({"to_names", "to_addresses", "cc_names", "cc_addresses"})

#: What a short term can match in a JSON list's own syntax, rather than in its values.
_JSON_SYNTAX = frozenset('[]",\\')

#: The FTS5 column each field matches; None for every column.
_FTS_COLUMNS = {
    Field.ANY: None,
    Field.FROM: "sender",
    Field.TO: "recipients",
    Field.SUBJECT: "subject",
}

#: The shortest text the trigram index can match.
_TRIGRAM = 3

#: Below this many index matches, the words a query needs are rare, and each side of a search
#: starts from their matches, which costs less than reading any mail in date order.
_RARE = 2000

#: How many of a side's newest rows a search reads first, in date order, when the words it
#: needs are common. If they hold no page, it weighs reading on against starting from the
#: words' matches (:func:`_side`). A page's worth of matches in so few rows means reading on
#: is cheap; fewer, and what it read was little.
_WINDOW = 500

#: What testing one of the words' matches costs, against reading one row in date order: about
#: the same, as measured on the bench's corpus.
_LEAD_COST = 1


def _indexable(text: str) -> bool:
    """Say whether text is long enough for the trigram index, as FTS5 sees it.

    FTS5 folds accents away, so a letter written with a combining mark (decomposed, NFD) is one
    character to it, though two code points.

    Args:
        text: The text.

    Returns:
        Whether it holds at least three characters, not counting combining marks.
    """
    composed = unicodedata.normalize("NFC", text)
    return sum(not unicodedata.combining(character) for character in composed) >= _TRIGRAM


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


#: Of a server row "s": its own body's row "b", by its key, when it has one. It reads the
#: folder's name itself rather than through "f", so that a term holding it can be tested before
#: any folder is read.
_SERVER_BODY = """b.account = s.account AND (
    (s.identity IS NOT NULL AND b.identity = s.identity)
    OR (s.identity IS NULL AND b.uidvalidity = s.uidvalidity AND b.uid = s.uid
        AND b.folder = (SELECT name FROM folders WHERE id = s.folder_id))
)"""

#: A vault row "v"'s folder "vf".
_VAULT_FOLDER = f"CROSS JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id"

#: That a body "b" is a vault row "v"'s, in its folder "vf", by the row's key (BodyKey.of).
_VAULT_BODY_KEY = """b.account = v.account AND (
    (v.identity IS NOT NULL AND b.identity = v.identity)
    OR (v.identity IS NULL AND vf.name IS NOT NULL AND v.uid IS NOT NULL
        AND b.folder = vf.name AND b.uidvalidity = v.uidvalidity AND b.uid = v.uid)
    OR (v.identity IS NULL AND (vf.name IS NULL OR v.uid IS NULL) AND b.sha256 = v.sha256)
)"""

#: A vault row's body "b", if indexed.
_VAULT_BODY = f"LEFT JOIN bodies b ON {_VAULT_BODY_KEY}"

#: Of a server row "s": the bodies "b" of the vault copies "v" that the archive journal links its
#: place to from another, each by its copy's key (BodyKey.of). A link by bytes (#78), or an
#: archive that finds the bytes in the vault, ties a row to a copy archived from elsewhere, as
#: after another client moved it or the server renumbered its folder; the copy then shows only
#: as that row, but its body is under the copy's key, not the row's. The FROM and WHERE clauses
#: of a statement, for its caller to add to.
_LINKED_BODY = f"""FROM {VAULT_SCHEMA}.job_items i
    CROSS JOIN {VAULT_SCHEMA}.messages v ON v.id = i.message
    CROSS JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id
    CROSS JOIN bodies b ON {_VAULT_BODY_KEY}
WHERE i.folder = (SELECT name FROM folders WHERE id = s.folder_id)
    AND i.uidvalidity = s.uidvalidity AND i.uid = s.uid AND i.state = 'done'
    AND v.account = s.account
    AND NOT (i.folder IS vf.name AND i.uidvalidity IS v.uidvalidity AND i.uid IS v.uid)"""  # noqa: S608 - built from constants

#: Of a server row "s": the id of its body, or NULL while none is indexed. That is its own
#: (_SERVER_BODY) when it has one, else one the journal links it to (_LINKED_BODY): only a row
#: without a body of its own reads the journal, so mail archived where it is costs no more.
_SERVER_BODY_ID = (
    f"coalesce((SELECT b.id FROM bodies b WHERE {_SERVER_BODY}), (SELECT b.id {_LINKED_BODY}))"  # noqa: S608 - constants
)

#: has:attachment of a server row "s": its own flag, else its body's, as for a row whose headers
#: sync couldn't read, which has no flag.
_SERVER_ATTACHMENT = (
    "coalesce(s.has_attachment, "  # noqa: S608 - a constant
    f"(SELECT b.has_attachment FROM bodies b WHERE b.id = {_SERVER_BODY_ID})) = 1"
)

#: The same of a row with an INTERNALDATE, which only a header row has, whose flag is never NULL
#: (cache migration 0002). A side read in date order tests it in these words, so that SQLite
#: reads the present rows with an attachment through their own index by date (0009).
_DATED_ATTACHMENT = "s.has_attachment = 1"

#: The header cache's row "o" of a vault row where it was archived from, if the cache has one,
#: in its folder "g".
_VAULT_CACHE_ROW = """LEFT JOIN folders g ON g.account = vf.account AND g.name = vf.name
LEFT JOIN server_messages o
    ON o.folder_id = g.id AND o.uidvalidity = v.uidvalidity AND o.uid = v.uid"""

#: Everything a vault row joins, for a search: its folder, its body and its cache row. The body
#: comes before the cache row, so that terms on the body are tested before what reads both.
_VAULT_JOINS = f"{_VAULT_FOLDER}\n{_VAULT_BODY}\n{_VAULT_CACHE_ROW}"

#: A vault row's date, by which it sorts: its INTERNALDATE, else the cache row's, else its Date
#: header (D18).
_VAULT_DATE = "coalesce(v.internal_date, o.internal_date, b.date)"

#: has:attachment of a vault row: its body's flag, else its cache row's. A body's flag is never
#: NULL, so the first of the two terms, which the second implies, rules out a row whose body has
#: no attachment as soon as the body is read, before its cache row is.
_VAULT_ATTACHMENT = (
    "ifnull(b.has_attachment, 1) = 1 AND coalesce(b.has_attachment, o.has_attachment) = 1"
)


def _vault_not_on_server(retired: str | None) -> tuple[str, str]:
    """Build what a vault row must meet for the vault side to keep it: that the server has no
    present copy of it, in two terms, so that SQLite tests the cheaper one first, with one
    probe, and the other only once the row has passed the query's own terms. The second finds
    the copy where the vault row was archived from in the cache row the statement has joined,
    rather than looking it up again.

    Args:
        retired: An SQL expression that is true for a retired account's row (D7), whose
            server rows show nowhere, so that every copy of it is the vault side's; None when
            no account is retired, which leaves the terms as they were.

    Returns:
        The two terms.
    """
    terms = (
        f"NOT {VAULT_ON_SERVER_BY_IDENTITY}",
        f"NOT (ifnull(o.present = 1, 0) OR {VAULT_ON_SERVER_BY_JOURNAL} "
        f"OR {VAULT_ON_SERVER_BY_MESSAGE_ID})",
    )
    if retired is None:
        return terms
    return (f"({retired} OR {terms[0]})", f"({retired} OR {terms[1]})")


#: That the vault row has no present server copy, with no account retired.
_VAULT_NOT_ON_SERVER = _vault_not_on_server(None)

#: The condition of a side that a term rules out whole, as ``state:only`` does the server side,
#: which is then not read at all.
_NEVER = "0"

#: A statement that gives no rows.
_NOTHING = "SELECT NULL, NULL WHERE 0"

#: Which side of a search a statement reads: the header cache's rows, or the vault's.
type Side = Literal["server", "vault"]

#: How a statement reads a side: its rows with an INTERNALDATE newest first, through an index
#: by date; from the words' matches; or its rows without an INTERNALDATE.
type How = Literal["walk", "lead", "undated"]

#: A row's place in a side's order: its date, and its id.
type Edge = tuple[int, int]

#: The rows after an edge in a side's order, with ``{0}`` the rows' alias and a dot, or
#: nothing: as a range of the index by date, with the rows of the edge's own date after it.
#: Neither this nor :data:`_UNTIL` holds a row without an INTERNALDATE, which is read on its
#: own (:func:`_side`).
_AFTER = "{0}internal_date <= :after_date AND ({0}internal_date < :after_date OR {0}id > :after_id)"

#: The rows up to an edge, the edge's own included, in the same way.
_UNTIL = (
    "{0}internal_date >= :until_date AND ({0}internal_date > :until_date OR {0}id <= :until_id)"
)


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


@dataclass(frozen=True, slots=True)
class Restriction:
    """Only some of the mail a search reads, such as one folder's, or an Explorer group's (#11):
    what each side's rows must meet besides the query's terms.

    Attributes:
        server: The condition on a header cache row ``s``; ``0`` for none.
        vault: The condition on a vault row ``v``, in its folder ``vf``; ``0`` for none.
        params: Their named parameters, whose names none of a search's own statements use.
    """

    server: str
    vault: str
    params: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Filter:
    """What a query lets through on each side of a search, as conditions for a statement of the
    caller's own (#163): a saved view's mail, which Explorer groups and the list pages as it
    does a folder's (:class:`mail_archive.core.listing.Matching`).

    A server row is the header cache's ``s``, in its folder ``f``. A vault copy is
    ``vault.db``'s ``v``, with its folder ``vf``, its body ``b`` by its key, and its row ``o``
    of the header cache where it was archived from, in that row's folder ``g``, as
    :data:`mail_archive.core.listing.VAULT_SHOWN_JOINS` joins them. The words a query needs
    are looked up by each statement that tests them, so nothing has to be set up first, as a
    search's temp tables are.

    Attributes:
        server: What a server row must meet: present, of an account that isn't retired (D7),
            and every term's; ``0`` when a term rules every one out.
        vault: What a vault copy must meet: its file there, and every term's; ``0`` when a term
            rules every one out.
        off_server: The two terms a vault copy must meet besides to be a search's, which finds
            each message once: that the server has no present copy of it, unless its account
            is retired. Tested around :attr:`vault`, the first before it and the second after,
            as a search tests them.
        params: The conditions' named parameters.
        bodies: Whether :attr:`vault` reads a copy's body ``b``, which a statement need join
            only then; ``vf``, ``g`` and ``o`` are read in any case.
    """

    server: str
    vault: str
    off_server: tuple[str, str]
    params: Mapping[str, object]
    bodies: bool = True


def query_filter(
    query: Query | str,
    *,
    retired: Iterable[str] = (),
    tz: tzinfo | None = None,
    me: Iterable[str] = (),
    now: datetime | None = None,
) -> Filter:
    """Write what a query lets through on each side, as :func:`search` tests it, for a
    statement that reads the rows itself: a server row matches the conditions of the server
    side of a search with the same arguments, and a vault copy those of its vault side, so the
    rows are the ones it finds.

    One difference costs nothing in what matches: ``state:backup`` is tested on every row,
    where a search reads none while no copy is on the backup drive, which it looks up first.

    Args:
        query: The query, parsed or as typed.
        retired: The accounts the config file no longer lists (D7), as :func:`search` takes
            them.
        tz: The time zone of ``before:`` and ``after:`` days; None for the local one.
        me: My addresses, as :func:`search` takes them.
        now: The time a time ago counts back from; None for now.

    Returns:
        The conditions.

    Raises:
        QueryError: If the query can't be read.
    """
    if isinstance(query, str):
        query = parse_query(query)
    moment = now if now is not None else _now()
    today = (moment.astimezone(tz) if tz is not None else moment.astimezone()).date()
    plan = _Plan(query, None, tz, backups=True, me=me, today=today, retired=retired, inline=True)
    server, vault = ["s.present = 1"], ["v.missing_since IS NULL"]
    if plan.member is not None:
        server.append(plan.member[0])
        vault.append(plan.member[1])
    server += plan.server
    vault += plan.vault
    retired_copy = None if plan._retired_param is None else plan._is_retired("v")
    # A date term reads a copy's date as a search sorts it, its body's Date header the last.
    bodies = plan.bodies or any(_VAULT_DATE in term for term in plan.vault)
    return Filter(
        _NEVER if _NEVER in plan.server else " AND ".join(server),
        _NEVER if _NEVER in plan.vault else " AND ".join(vault),
        _vault_not_on_server(retired_copy),
        {name: value for name, value in plan.params.items() if name != "account"},
        bodies,
    )


def search(
    cache: sqlite3.Connection,
    query: Query | str,
    *,
    account: str | None = None,
    retired: Iterable[str] = (),
    limit: int = 50,
    offset: int = 0,
    tz: tzinfo | None = None,
    me: Iterable[str] = (),
    now: datetime | None = None,
    within: Restriction | None = None,
) -> SearchResults:
    """Find the messages that match a query, newest first.

    Every statement reads one snapshot of the cache and the vault
    (:func:`~mail_archive.core.db.read_transaction`), so a sync or an archive that commits
    meanwhile changes none of what one search shows, and the next one sees all of it. What
    the indexes find for its words is kept for the search in temp tables, which the snapshot's
    end drops.

    Args:
        cache: The header cache, with ``vault.db`` attached
            (:func:`~mail_archive.core.state.attach_vault`).
        query: The query, parsed or as typed.
        account: Only this account's mail; None for every account's.
        retired: The accounts the config file no longer lists, which the vault records as
            retired (D7): their hits are their vault copies alone, each once, since nothing
            reads their servers. This module doesn't read the config, so the caller, which
            knows what the file lists, says which ids these are; an id the file lists again
            isn't one of them, and searches as any other account does.
        limit: The most hits to return.
        offset: How many to pass over first, for the next page.
        tz: The time zone that ``before:`` and ``after:`` days are in; None for the local one.
        me: My addresses, for ``from:me``, ``to:me`` and ``is:needs-reply``
            (:meth:`mail_archive.config.Config.me`: the config file's accounts', and the
            retired accounts' that ``vault.db`` recorded), each as
            :func:`~mail_archive.core.identity.normalize_address` writes it. With none, they
            match nothing.
        now: The time a time ago counts back from, such as ``after:30d``'s; None for now.
        within: Only the mail that also meets this, such as one folder's or an Explorer
            group's (:func:`mail_archive.core.listing.restriction`); None for all of it.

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
    wanted = offset + limit + 1  # One more than the page, to say whether more match.
    moment = now if now is not None else _now()
    today = (moment.astimezone(tz) if tz is not None else moment.astimezone()).date()
    with read_transaction(cache):
        (backups,) = cache.execute(f"SELECT {ANY_BACKED_UP}").fetchone()
        plan = _Plan(
            query,
            account,
            tz,
            backups=bool(backups),
            me=me,
            today=today,
            retired=retired,
            within=within,
        )
        try:
            matches = plan.look_up(cache)
            server = _side(cache, plan, "server", wanted, None, matches)
            # A vault row older than the server side's last needn't be read: that many are newer.
            floor = server[-1][0] if len(server) == wanted else None
            vault = _side(cache, plan, "vault", wanted, floor, matches)
            found = sorted(
                [(when, 0, row_id) for when, row_id in server]
                + [(when, 1, row_id) for when, row_id in vault],
                key=lambda row: (row[0] is None, -(row[0] or 0), row[1], row[2]),
            )[offset:wanted]
            page = found[:limit]
            kinds = [kind for _, kind, _ in page]
            hits = _hits(cache, kinds, [row_id for _, _, row_id in page])
        finally:
            plan.forget(cache)
    return SearchResults(hits, more=len(found) > limit)


def hits_of(cache: sqlite3.Connection, keys: Sequence[tuple[int, int]]) -> list[Hit]:
    """Read some messages as a search's hits, in that order, with their states, whether or not
    a query finds them: as a list keeps showing the message the reader shows, though a search
    run again no longer finds it (#404).

    Args:
        cache: The header cache, with ``vault.db`` attached.
        keys: The messages, each as ``(kind, id)``: 0 for a header cache row, 1 for a vault row.

    Returns:
        The hits. One whose row is gone is left out: a server row no longer present, as after a
        move or a delete, or a vault copy no longer in the vault.
    """
    return _hits(cache, [kind for kind, _ in keys], [row_id for _, row_id in keys])


def _together(query: Query) -> list[TextTerm]:
    """Pick the text terms the indexes look up together: those that must match, long enough.

    Args:
        query: The query.

    Returns:
        The terms, in the order typed.
    """
    return [
        term
        for term in query.terms
        if isinstance(term, TextTerm) and not term.negated and _indexable(term.text)
    ]


def _expression(terms: Sequence[TextTerm]) -> str:
    """Join text terms into one FTS5 expression that matches what holds them all.

    Args:
        terms: The terms.

    Returns:
        The expression.
    """
    return " AND ".join(_fts(term.field, term.text) for term in terms)


def _side(
    cache: sqlite3.Connection,
    plan: _Plan,
    side: Side,
    wanted: int,
    floor: int | None,
    matches: int,
) -> list[tuple[int | None, int]]:
    """Find the first matching rows of one side of a search, newest first.

    A query whose words are rare starts from their matches, every one. Otherwise the side's
    rows with an INTERNALDATE are read in date order, and those without one on their own
    (``undated``). Of the dated rows, a query with no words to look up reads as many as a page
    needs. One with words reads the side's newest :data:`_WINDOW` rows at most; if those hold
    no page, it reads on in date order when that should cost less, at the pace it found matches
    so far, than testing every match of the words, and else tests the matches older than what
    it read.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        plan: The query's plan, its words looked up (:meth:`_Plan.look_up`).
        side: Which side.
        wanted: How many rows it needs at most.
        floor: For the vault side, the date of the server side's last row when that side gave
            ``wanted``: no older row can be on the page. None otherwise.
        matches: How many matches the words have in both indexes, or 0 without words.

    Returns:
        Each row's date and id, newest first but for the rows without an INTERNALDATE, which
        come after. The server side gives at most ``wanted``. The vault side can give more: a
        vault row without an INTERNALDATE is dated by its cache row or its Date header
        (:data:`_VAULT_DATE`), so any of them can come before the dated rows it read.
    """

    def read(how: How, count: int, **options: Edge | None) -> list[tuple[int | None, int]]:
        sql, params = plan.statement(side, how, count, floor=floor, **options)
        return cache.execute(sql, params).fetchall()

    def dated() -> list[tuple[int | None, int]]:
        if plan.leads is None:
            return read("walk", wanted)
        edge = cache.execute(*plan.edge(side, _WINDOW, floor)).fetchone()
        if edge is None:  # No more dated rows than the window holds.
            return read("walk", wanted)
        edge = (edge[0], edge[1])
        window = read("walk", wanted, until=edge)
        if len(window) >= wanted:
            return window
        rest = wanted - len(window)
        pace = _WINDOW / max(len(window), 1)  # Rows read for each one found.
        if rest * pace <= matches * _LEAD_COST:
            return window + read("walk", rest, after=edge)
        return window + read("lead", rest, after=edge)

    if plan.leads is not None and matches < _RARE:
        return read("lead", wanted)
    rows = dated()
    if side == "vault":
        return rows + read("undated", wanted)
    # A server row without an INTERNALDATE, whose headers sync couldn't read, has no date at
    # all: it comes after every dated row, so only what those left of a page can be one.
    return rows + read("undated", wanted - len(rows)) if len(rows) < wanted else rows


class _Plan:
    """A query's SQL: which rows each of its terms lets through, on each side of a search.

    The server side reads header cache rows ``s``, in their folders ``f`` when a term needs
    them; the vault side reads vault rows ``v`` in their folders ``vf``, with their bodies ``b``
    when a term needs them, and the cache's rows ``o`` of them where they were archived from
    (:data:`_VAULT_JOINS`). Each side gives its first rows newest first (:func:`_side`), and
    :func:`search` merges them.

    - **The words that must appear are looked up together**, in one lookup of each index: a
      message matches them when its cached headers hold them all, or its own bytes do, which
      hold its headers too. That is every word in either, but for a message whose headers the
      server decodes otherwise than its bytes say, such as one in a charset no decoder knows,
      whose words are found only where they are all on one side. A side either starts from
      those matches (``lead``), so a rare word never reads every row to find a few, or reads its
      rows newest first through an index by date (``walk``), and those without a date on their
      own (``undated``), testing each row against what the lookups found, so a common word, a
      filter or a negation reads about as many rows as a page needs when the query matches much
      of the mail. When it matches little, a search reads every row, or every match of the
      words. A negated word is always such a test, since it leaves out a message that holds it
      in either.
    - **Each lookup is done once a search**, into the temp tables ``search_h<n>``, the header
      cache's rows that match, and ``search_b<n>``, the bodies that match (:meth:`look_up`).
    - **has:attachment** makes the server side read its dated rows through the index of the
      present rows with an attachment (cache migration 0009), its window their newest, so a
      common word with it reads about as many rows as have an attachment. On the vault side, a
      row whose body has no attachment is ruled out as soon as its body is read
      (:data:`_VAULT_ATTACHMENT`), and a side that starts from the words' matches starts from
      the bodies with an attachment among them (:data:`_LEAD_BODIES_WITH_ATTACHMENT`), each
      match's body read first.
    - **The vault side** keeps the vault rows the server has no present copy of
      (:data:`_VAULT_NOT_ON_SERVER`); one with a present copy shows as that copy's server row.
    - **A retired account** (D7) has no server side at all, and every copy of it is the vault
      side's: nothing reads its server, so its header cache rows, which retiring it leaves as
      they were, show nowhere, and its archived mail shows once, as its copy.
    """

    def __init__(
        self,
        query: Query,
        account: str | None,
        tz: tzinfo | None,
        *,
        backups: bool,
        me: Iterable[str] = (),
        today: date | None = None,
        retired: Iterable[str] = (),
        within: Restriction | None = None,
        inline: bool = False,
    ) -> None:
        """Plan a query.

        Args:
            query: The query.
            account: Only this account's mail, or None.
            tz: The time zone of its days, or None for the local one.
            backups: Whether any vault copy is on the backup drive yet; while none is,
                ``state:backup`` matches nothing, and reads no row.
            me: My addresses, normalized.
            today: The day a time ago counts back from, in ``tz``; None for today, there.
            retired: The retired accounts, as :func:`search` says; with none, no statement
                changes.
            within: Only the mail that also meets this, or None. A side it rules out whole
                (``0``) is not read at all.
            inline: Look the words up in each condition that tests them, rather than in the
                temp tables :meth:`look_up` fills, for a statement of another module's
                (:func:`query_filter`).
        """
        self.inline = inline
        self.params: dict[str, object] = {"account": account}
        self.lookups: list[str] = []  # Each lookup's FTS5 expression, by number.
        self.server: list[str] = []
        self.vault: list[str] = []
        self.tz = tz
        self.backups = backups
        self.me = sorted(set(me))
        self.today = today if today is not None else _now().astimezone(tz).date()
        self._mine: str | None = None  # My addresses' parameter, once a term needs it.
        self.folders = False  # Whether a term reads the server row's folder, "f".
        self.bodies = False  # Whether a term reads the vault row's body, "b".
        # Whether every row the query finds has an attachment: has:attachment, not negated.
        self.attachment = any(
            isinstance(term, AttachmentTerm) and not term.negated for term in query.terms
        )
        self.retired = sorted(set(retired))
        # The retired ids' parameter; None while no account is retired, when no statement reads
        # them and every one is what it was.
        self._retired_param: str | None = None
        if self.retired:
            self._retired_param = self._param(json.dumps(self.retired))
            if account is not None and account in self.retired:
                self.server.append(_NEVER)  # Its server side isn't read at all.
            else:
                self.server.append(f"NOT {self._is_retired('s')}")
        # The words that must appear: a test of each row a side reads in date order, and the
        # CTEs that give their matches, which a side can start from.
        self.member: tuple[str, str] | None = None
        self.leads: tuple[str, str] | None = None
        together = _together(query)
        if together:
            self.member = self._indexed(_expression(together))
            self.leads = ("s", "v")
        for term in query.terms:
            if any(term is found for found in together):
                continue
            server, vault = self._term(term)
            if term.negated:
                server, vault = f"NOT ({server})", f"NOT ({vault})"
            self.server.append(server)
            self.vault.append(vault)
        if within is not None:
            for conditions, condition in ((self.server, within.server), (self.vault, within.vault)):
                conditions.append(condition if condition == _NEVER else f"({condition})")
            self.params.update(within.params)

    def look_up(self, cache: sqlite3.Connection) -> int:
        """Look up each of the query's words in the indexes, into this search's temp tables.

        Args:
            cache: The header cache, in the search's read transaction.

        Returns:
            How many header rows and bodies hold the words that must appear, or 0 when the
            query has none.
        """
        counts = []
        for n, expression in enumerate(self.lookups):
            found = 0
            for table, index in ((f"search_h{n}", "header_index"), (f"search_b{n}", "body_index")):
                cache.execute(f"CREATE TEMP TABLE IF NOT EXISTS {table} (id INTEGER PRIMARY KEY)")
                cache.execute(f"DELETE FROM temp.{table}")  # noqa: S608 - a name this made
                found += cache.execute(
                    f"INSERT INTO temp.{table} SELECT rowid FROM {index} WHERE {index} MATCH ?",  # noqa: S608
                    (expression,),
                ).rowcount
            counts.append(found)
        return counts[0] if self.member is not None else 0

    def forget(self, cache: sqlite3.Connection) -> None:
        """Drop this search's temp tables, if a transaction the caller holds kept them.

        Args:
            cache: The header cache.
        """
        for n in range(len(self.lookups)):
            for table in (f"search_h{n}", f"search_b{n}"):
                cache.execute(f"DROP TABLE IF EXISTS temp.{table}")

    def statement(
        self,
        side: Side,
        how: How,
        wanted: int,
        *,
        floor: int | None = None,
        until: Edge | None = None,
        after: Edge | None = None,
    ) -> tuple[str, dict[str, object]]:
        """Write a statement that gives a side's first matching rows, newest first.

        Args:
            side: Which side.
            how: How it reads the side.
            wanted: How many rows it gives at most.
            floor: For the vault side, the date no row it gives is as old as; or None.
            until: Give only the rows up to this one in the side's order, itself included.
            after: Give only the rows after this one in the side's order.

        Returns:
            The statement, giving each row's date and id, and its parameters.

        Raises:
            ValueError: For ``lead`` in a query without words to look up.
        """
        conditions = self.server if side == "server" else self.vault
        if _NEVER in conditions:
            return _NOTHING, {}
        if how == "lead" and self.leads is None:
            raise ValueError("a query without words to look up has no matches to start from")
        params: dict[str, object] = {**self.params, "wanted": wanted}
        terms = list(conditions)
        if how != "lead" and self.member is not None:  # A lead starts from the matches instead.
            terms.insert(0, self.member[0 if side == "server" else 1])
        bounds: list[str] = []
        if until is not None:
            params["until_date"], params["until_id"] = until
            bounds.append(_UNTIL)
        if after is not None:
            params["after_date"], params["after_id"] = after
            bounds.append(_AFTER)
        if side == "server":
            return self._server(how, terms, bounds, params)
        params["floor"] = floor
        return self._vault(how, terms, bounds, params)

    def _server(
        self, how: How, terms: list[str], bounds: list[str], params: dict[str, object]
    ) -> tuple[str, dict[str, object]]:
        """Write a statement of the server side; see :meth:`statement`."""
        dates = [bound.format("s.") for bound in bounds]
        if how == "lead":
            prefix = f"WITH {_LEAD_BODIES}, {_LEAD_COPIES}, {_LEAD_SERVER}"
            rows = "s0 CROSS JOIN server_messages s ON s.id = s0.id"
        else:
            # SQLite reads the present rows through their index by date, which gives the order,
            # so the statement stops at a page: the dated rows, or those without a date. It
            # isn't forced: without the index, as in a cache an earlier build made, the
            # statement reads every row instead, and is slow. With has:attachment, the dated
            # rows are read through the index of those with an attachment, also unforced.
            prefix = ""
            rows = "server_messages s"
            dates.insert(0, f"s.internal_date IS {'NOT ' if how == 'walk' else ''}NULL")
            if how == "walk":
                terms = [term.replace(_SERVER_ATTACHMENT, _DATED_ATTACHMENT) for term in terms]
        folders = "CROSS JOIN folders f ON f.id = s.folder_id" if self.folders else ""
        conditions = " AND ".join(["1", *dates, *terms])
        statement = f"""
            {prefix}
            SELECT s.internal_date, s.id
            FROM {rows} {folders}
            WHERE s.present = 1 AND (:account IS NULL OR s.account = :account) AND {conditions}
            ORDER BY s.internal_date DESC, s.id
            LIMIT :wanted
        """  # noqa: S608 - built from constant fragments; every value is a parameter
        return statement, params

    def _vault(
        self, how: How, terms: list[str], bounds: list[str], params: dict[str, object]
    ) -> tuple[str, dict[str, object]]:
        """Write a statement of the vault side; see :meth:`statement`."""
        prefix = ""
        dates = [bound.format("v.") for bound in bounds]
        if how == "walk":
            # Only rows with an INTERNALDATE, which is then their date.
            terms = [term.replace(_VAULT_DATE, "v.internal_date") for term in terms]
            when = "v.internal_date"
            # Through the index by date, as on the server side, unforced.
            rows = f"{VAULT_SCHEMA}.messages AS v"
            # Ranges of the index, so that the statement stops at the floor.
            floor = [] if params["floor"] is None else ["v.internal_date > :floor"]
            dates = ["v.internal_date IS NOT NULL", *floor, *dates]
            joins = _VAULT_JOINS if self.bodies else f"{_VAULT_FOLDER}\n{_VAULT_CACHE_ROW}"
        else:
            when = _VAULT_DATE
            joins = _VAULT_JOINS
            if how == "lead":
                # Every match, by its date; within bounds, which compare INTERNALDATEs, only the
                # dated ones, since an undated read gives the rest.
                lead = (
                    _LEAD_VAULT
                    if self._retired_param is None
                    else _lead_vault(self._is_retired("o"))
                )
                prefix = f"WITH {_LEAD_BODIES}, {lead}"
                rows = f"v0 CROSS JOIN {VAULT_SCHEMA}.messages v ON v.id = v0.id"
                body = "LEFT JOIN bodies b ON b.id = v0.body"  # Found with the row (_LEAD_VAULT).
                joins = f"{_VAULT_FOLDER}\n{body}\n{_VAULT_CACHE_ROW}"
                if self.attachment:
                    # From the bodies with an attachment; and each match's body first, so that
                    # one without, as a row found by its cache row can have, is ruled out
                    # before the vault row is read (_VAULT_ATTACHMENT).
                    prefix = f"WITH {_LEAD_BODIES_WITH_ATTACHMENT}, {lead}"
                    rows = f"v0 {body}\nCROSS JOIN {VAULT_SCHEMA}.messages v ON v.id = v0.id"
                    joins = f"{_VAULT_FOLDER}\n{_VAULT_CACHE_ROW}"
            else:
                rows = f"{VAULT_SCHEMA}.messages AS v"  # Through messages_undated.
                dates = ["v.internal_date IS NULL"]
            dates.append(f"(:floor IS NULL OR {_VAULT_DATE} > :floor)")
        # A retired account's server rows show nowhere, so every copy of it is this side's (D7).
        kept = (
            _VAULT_NOT_ON_SERVER
            if self._retired_param is None
            else _vault_not_on_server(self._is_retired("v"))
        )
        conditions = " AND ".join(["1", *terms])
        statement = f"""
            {prefix}
            SELECT {when}, v.id
            FROM {rows} {joins}
            WHERE {" AND ".join(dates)} AND v.missing_since IS NULL
                AND (:account IS NULL OR v.account = :account)
                AND {kept[0]} AND {conditions} AND {kept[1]}
            ORDER BY 1 DESC, v.id
            LIMIT :wanted
        """  # noqa: S608 - built from constant fragments; every value is a parameter
        return statement, params

    def edge(self, side: Side, budget: int, floor: int | None) -> tuple[str, dict[str, object]]:
        """Write the statement that finds the last row of a side's window, in its order.

        Args:
            side: Which side.
            budget: How many of the side's newest rows the window holds.
            floor: For the vault side, the date no row it reads is as old as; or None.

        Returns:
            The statement, giving that row's date and id, or no row when the side holds no
            more dated rows than the window; and its parameters. The index by date alone
            answers it. The rows without an INTERNALDATE are no part of a window. With
            has:attachment, the server side's window holds the newest rows with an attachment,
            which the side then reads, through their own index (cache migration 0009).
        """
        if side == "server":
            attachment = "AND has_attachment = 1 " if self.attachment else ""
            sql = (
                "SELECT internal_date, id FROM server_messages "  # noqa: S608 - constants
                f"WHERE present = 1 AND internal_date IS NOT NULL {attachment}"
                "ORDER BY internal_date DESC, id LIMIT 1 OFFSET :skip"
            )
            return sql, {"skip": budget - 1}
        above = "" if floor is None else "AND internal_date > :floor "
        sql = (
            f"SELECT internal_date, id FROM {VAULT_SCHEMA}.messages "  # noqa: S608 - constants
            f"WHERE internal_date IS NOT NULL {above}"
            "ORDER BY internal_date DESC, id LIMIT 1 OFFSET :skip"
        )
        return sql, {"skip": budget - 1, "floor": floor}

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

    def _is_retired(self, alias: str) -> str:
        """Write that a row's account is retired (D7).

        Args:
            alias: The row's alias, which has an ``account`` column.

        Returns:
            The condition, which only a plan with a retired account asks for.
        """
        ids = self._retired_param
        return f"{alias}.account IN (SELECT value FROM json_each({ids}))"  # noqa: S608

    def _term(self, term: Term) -> tuple[str, str]:
        """Write what one term lets through, before any negation.

        Args:
            term: The term.

        Returns:
            Its condition on the server side, and on the vault side. Neither is ever NULL,
            except where the term can't be known for a row, which then never matches.

        Raises:
            TypeError: For a term this plan has no case for.
        """
        match term:
            case TextTerm(field=term_field, text=text):
                if _indexable(text):
                    return self._indexed(_fts(term_field, text))
                return self._like(term_field, text)
            case FlagTerm(flag=flag):
                return self._flag(flag)
            case StateTerm(state=state):
                return self._state(state)
            case AttachmentTerm():
                self.bodies = True
                return _SERVER_ATTACHMENT, _VAULT_ATTACHMENT
            case FolderTerm(name=name):
                return self._folder(name)
            case DateTerm(before=before, day=day):
                return self._date(before, day)
            case RelativeDateTerm(before=before, count=count, unit=unit):
                return self._date(before, _ago(self.today, count, unit))
            case MeTerm(field=Field.FROM):
                return self._from_me()
            case MeTerm():
                return self._to_me()
            case NeedsReplyTerm():
                return self._needs_reply()
            case _:
                raise TypeError(f"search has no plan for the term {term!r}")

    def _date(self, before: bool, day: date) -> tuple[str, str]:
        """Match ``before:`` or ``after:`` a day, by INTERNALDATE (D18).

        Args:
            before: True for ``before:``, which leaves out the day itself.
            day: The day, in the plan's time zone.

        Returns:
            The two conditions.
        """
        moment = self._param(_day_start(day, self.tz))
        operator = "<" if before else ">="
        return f"s.internal_date {operator} {moment}", f"{_VAULT_DATE} {operator} {moment}"

    def _me(self) -> str:
        """My addresses, as a subquery of their values, for ``IN``; one parameter a plan."""
        if self._mine is None:
            self._mine = self._param(json.dumps(self.me))
        return f"(SELECT value FROM json_each({self._mine}))"  # noqa: S608 - a placeholder

    def _from_me(self) -> tuple[str, str]:
        """Match ``from:me``: the sender's address is one of mine.

        A server row whose headers sync couldn't read is matched by its body's sender; a vault
        row, by its body's, or until its file is indexed, its cache row's.

        Returns:
            The two conditions.
        """
        self.bodies = True
        mine = self._me()
        server = (
            f"(ifnull(s.from_address IN {mine}, 0) OR (s.unreadable_headers = 1 AND EXISTS ("  # noqa: S608
            f"SELECT 1 FROM bodies b WHERE b.id = {_SERVER_BODY_ID} AND b.from_address IN {mine})))"
        )
        vault = f"(ifnull(b.from_address IN {mine}, 0) OR ifnull(o.from_address IN {mine}, 0))"
        return server, vault

    def _to_me(self) -> tuple[str, str]:
        """Match ``to:me``: one of mine is among the To and Cc addresses.

        The header cache's lists are matched value by value; a body's recipients, its names
        and addresses joined by spaces, word by word, as addresses hold no spaces.

        Returns:
            The two conditions.
        """
        self.bodies = True
        mine = self._me()

        def listed(column: str) -> str:
            return (
                f"EXISTS (SELECT 1 FROM json_each(iif(json_valid({column}), {column}, '[]')) "  # noqa: S608
                f"WHERE value IN {mine})"
            )

        def recipients(alias: str) -> str:
            return (
                f"EXISTS (SELECT 1 FROM json_each({self._mine}) m "  # noqa: S608
                f"WHERE instr(' ' || {alias}.recipients || ' ', ' ' || m.value || ' ') > 0)"
            )

        server = (
            f"({listed('s.to_addresses')} OR {listed('s.cc_addresses')} "  # noqa: S608
            f"OR (s.unreadable_headers = 1 AND EXISTS (SELECT 1 FROM bodies b "
            f"WHERE b.id = {_SERVER_BODY_ID} AND {recipients('b')})))"
        )
        vault = f"({recipients('b')} OR {listed('o.to_addresses')} OR {listed('o.cc_addresses')})"
        return server, vault

    def _needs_reply(self) -> tuple[str, str]:
        """Match ``is:needs-reply``: to me, not from me, not in a ``\\Junk`` or ``\\Trash``
        folder, and no message of its conversation (#10) from me is later, by INTERNALDATE.

        Its folder is the server row's, or the one a vault row was archived from, as the header
        cache lists it: on Gmail too, whose Spam and Trash are folders of their own. The
        conversation is the row's thread: a vault row's, that of its server copies, else its
        own file's (:data:`~mail_archive.core.conversations.VAULT_THREAD`, #103). Its messages
        are every row of the thread in the header cache, present or not, so a reply that has
        left the server, archived or not, still counts; and every vault copy the header cache
        has no row for that its own file threads there, so a reply only in the vault counts
        too (#159), with its body's sender, and dated as the vault side dates such a copy
        (:data:`_VAULT_DATE`): by its INTERNALDATE, else its Date header, so one with neither
        is never later. A draft never counts, kept or discarded: a row with the ``\\Draft``
        flag, in a ``\\Drafts`` folder, or on Gmail, where a draft is in All Mail with its
        conversation's X-GM-THRID, under the ``\\Draft`` label; and a copy with the flag's
        letter in its file's name, archived from a ``\\Drafts`` folder, as the header cache
        lists it, or archived with that label. Both sides count the same replies. A row without
        a thread yet has no later message.

        Returns:
            The two conditions.
        """
        to_server, to_vault = self._to_me()
        from_server, from_vault = self._from_me()
        mine = self._me()
        self.folders = True
        junk, trash = self._param("\\Junk"), self._param("\\Trash")

        def kept(folder: str) -> str:
            return f"NOT ifnull({folder}.special_use IN ({junk}, {trash}), 0)"

        flag = self._param(json.dumps("\\Draft"))  # As the cache's JSON lists spell it.
        drafts, label = self._param("\\Drafts"), self._param("\\Draft")
        draft = (
            f"(ifnull(instr(r.flags, {flag}) > 0, 0) "  # noqa: S608 - placeholders
            f"OR r.folder_id IN (SELECT id FROM folders WHERE special_use = {drafts}) "
            f"OR EXISTS (SELECT 1 FROM json_each(iif(json_valid(r.labels), r.labels, '[]')) "
            f"WHERE value = {label}))"
        )
        # The same of a vault copy "rv", in its folder "rvf": the flag's letter in its file's
        # name (D2), the folder it was archived from, or the labels it was archived with.
        copy_draft = (
            "(rv.file_name GLOB '*[:;]2,*D*' OR EXISTS (SELECT 1 FROM folders rg "  # noqa: S608 - placeholders
            f"WHERE rg.account = rvf.account AND rg.name = rvf.name AND rg.special_use = {drafts}) "
            f"OR EXISTS (SELECT 1 FROM json_each(iif(json_valid(rv.labels), rv.labels, '[]')) "
            f"WHERE value = {label}))"
        )

        def replied(thread: str, when: str) -> str:
            # A row of the header cache, or a copy only in the vault: a body of mine, "rt", that
            # its own file threads there, found once through the index by thread, then the
            # copies whose key it is, each through its key's own index, the body again as "rb".
            copy = (
                f"rb.id = rt.id AND coalesce(rv.internal_date, rb.date) > {when} "
                f"AND NOT {copy_draft}"
            )
            return (
                "(EXISTS (SELECT 1 FROM server_messages r "  # noqa: S608
                f"WHERE r.thread = {thread} AND r.internal_date > {when} "
                f"AND r.from_address IN {mine} AND NOT {draft}) "
                f"OR EXISTS (SELECT 1 FROM bodies rt WHERE rt.thread = {thread} "
                f"AND rt.from_address IN {mine} "
                f"AND EXISTS ({own_copies('1', copy, b='rb', v='rv', vf='rvf')})))"
            )

        # A vault row's thread, worked out once for both of replied()'s reads (#160), in the
        # check's own subquery: only for a row that SQLite tests the check on.
        vault_replied = (
            f"EXISTS (SELECT 1 FROM {VAULT_THREAD_TABLE} rth "  # noqa: S608 - built from constants
            f"WHERE {replied('rth.value', _VAULT_DATE)})"
        )
        return (
            f"({to_server} AND NOT {from_server} AND {kept('f')} "
            f"AND NOT {replied('s.thread', 's.internal_date')})",
            f"({to_vault} AND NOT {from_vault} AND {kept('g')} AND NOT {vault_replied})",
        )

    def _indexed(self, fts: str) -> tuple[str, str]:
        """Match text terms through the trigram indexes, by testing each row a side reads.

        A server row matches when its headers do, or its message's body does: its own, by
        identity or by where it was fetched from, or, while it has none, that of any vault copy
        the archive journal links it to (:data:`_SERVER_BODY_ID`). A vault row matches by its
        own body, or, until its file is indexed, by the header cache's row of it where it was
        archived from.

        Args:
            fts: An FTS5 expression of quoted strings (:func:`_fts`), ANDed when several.

        Returns:
            The two conditions, over the lookup's temp tables; for an inline plan, over the
            indexes' matches, which SQLite looks up once a statement.
        """
        n = len(self.lookups)
        self.lookups.append(fts)
        self.bodies = True
        headers, bodies = f"temp.search_h{n}", f"temp.search_b{n}"
        if self.inline:
            matched = self._param(fts)
            headers = f"(SELECT rowid FROM header_index WHERE header_index MATCH {matched})"  # noqa: S608
            bodies = f"(SELECT rowid FROM body_index WHERE body_index MATCH {matched})"  # noqa: S608
        # Whether its own body matches, or NULL when it has none.
        own = f"(SELECT b.id IN {bodies} FROM bodies b WHERE {_SERVER_BODY})"  # noqa: S608
        linked = f"EXISTS (SELECT 1 {_LINKED_BODY} AND b.id IN {bodies})"
        return (
            f"(s.id IN {headers} OR coalesce({own}, {linked}))",
            f"(ifnull(b.id IN {bodies}, 0) OR ifnull(o.id IN {headers}, 0))",
        )

    def _like(self, term_field: Field, text: str) -> tuple[str, str]:
        """Match a text term too short for the trigram index with LIKE, outside body text.

        A row whose headers sync couldn't read is matched in its body's headers instead. In the
        cache's JSON lists, only the values are matched, never the list's own syntax.

        Args:
            term_field: Where the text must appear.
            text: The text, one or two characters.

        Returns:
            The two conditions.
        """
        self.bodies = True
        composed = unicodedata.normalize("NFC", text)
        escaped = composed.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = self._param(f"%{escaped}%")
        # A term that could match a list's brackets, commas, quotes, escapes or nulls is matched
        # in each value; any other matches the list's text as it is, but for one with an escape.
        plain = not (
            any(character in _JSON_SYNTAX or ord(character) < 0x20 for character in composed)
            or composed.lower() in "null"
        )

        def like(column: str) -> str:
            return f"ifnull({column} LIKE {pattern} ESCAPE '\\', 0)"

        def matches(alias: str, column: str) -> str:
            qualified = f"{alias}.{column}"
            if column not in _LISTS:
                return like(qualified)
            values = (
                f"EXISTS (SELECT 1 FROM json_each(iif(json_valid({qualified}), {qualified}, "  # noqa: S608
                f"'[]')) WHERE {like('value')})"
            )
            if not plain:
                return values
            return f"(CASE WHEN instr({qualified}, '\\') THEN {values} ELSE {like(qualified)} END)"

        def any_of(alias: str, columns: Iterable[str]) -> str:
            return " OR ".join(matches(alias, column) for column in columns)

        server_columns, body_columns = _SERVER_COLUMNS[term_field], _BODY_COLUMNS[term_field]
        server = (
            f"({any_of('s', server_columns)} OR (s.unreadable_headers = 1 AND EXISTS ("  # noqa: S608
            f"SELECT 1 FROM bodies b WHERE b.id = {_SERVER_BODY_ID} "
            f"AND ({any_of('b', body_columns)}))))"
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

        Each condition is the state the row shows
        (:func:`~mail_archive.core.state.message_state`), so that a filter never disagrees
        with the glyph beside the hit. A vault row is only copy (⊘) when the server has no
        copy of its message at all and the evidence says it is absent
        (:data:`~mail_archive.core.state.VAULT_SHOWS_ONLY_COPY`), and in your vault (▣)
        otherwise; it is never server only (☁), whether it is on the server or not. A retired
        account's copy can be on the server (D7), which is why the whole rule is tested here
        rather than the evidence alone (#116).

        Args:
            state: ``server``, ``vault``, ``only`` or ``backup``.

        Returns:
            The two conditions. While no copy is on the backup drive, nothing is on it.
        """
        self.folders = True  # SERVER_IN_VAULT matches by the folder's name.
        match state:
            case "server":
                return f"NOT {SERVER_IN_VAULT}", _NEVER
            case "vault":
                return SERVER_IN_VAULT, f"NOT {VAULT_SHOWS_ONLY_COPY}"
            case "only":
                return _NEVER, VAULT_SHOWS_ONLY_COPY
            case _ if not self.backups:
                return _NEVER, _NEVER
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


# The matches of the words that must appear (lookup 0), for a side to start from. The joins from
# each short list are CROSS JOINs, which SQLite never reorders, so that the list drives its join
# instead of a scan of every row probing it.

#: The bodies that match, with their keys.
_LEAD_BODIES = """d0 AS MATERIALIZED (
    SELECT b.id, b.account, b.identity, b.folder, b.uidvalidity, b.uid, b.sha256
    FROM temp.search_b0 CROSS JOIN bodies b ON b.id = search_b0.id
)"""

#: The same for a vault side whose query holds has:attachment: those with an attachment. A
#: vault row starts from two matches at most (_LEAD_VAULT): its key's body (BodyKey.of), and
#: one keyed by its bytes, which a row with another key can have too. A row whose only match
#: has no attachment never shows, but one with both takes the one with the larger id, which
#: needn't say what the other does. So while any body keyed by bytes matches, every match is
#: kept; the scan for one reads only those bodies, through their index (bodies_by_sha256).
_LEAD_BODIES_WITH_ATTACHMENT = """d0 AS MATERIALIZED (
    SELECT b.id, b.account, b.identity, b.folder, b.uidvalidity, b.uid, b.sha256
    FROM temp.search_b0 CROSS JOIN bodies b ON b.id = search_b0.id
    WHERE b.has_attachment = 1 OR EXISTS (
        SELECT 1 FROM bodies k CROSS JOIN temp.search_b0 m ON m.id = k.id
        WHERE k.sha256 IS NOT NULL
    )
)"""

#: The vault rows whose body matches, by their keys (BodyKey.of), each with where it was
#: archived from.
_LEAD_COPIES = f"""w0 AS (
    SELECT v.id, v.account, vf.name, v.uidvalidity, v.uid FROM d0
        CROSS JOIN {VAULT_SCHEMA}.messages v ON v.account = d0.account AND v.identity = d0.identity
        CROSS JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id
    WHERE d0.identity IS NOT NULL
    UNION ALL
    SELECT v.id, v.account, vf.name, v.uidvalidity, v.uid FROM d0
        CROSS JOIN {VAULT_SCHEMA}.folders vf ON vf.account = d0.account AND vf.name = d0.folder
        CROSS JOIN {VAULT_SCHEMA}.messages v ON v.folder_id = vf.id
            AND v.uidvalidity = d0.uidvalidity AND v.uid = d0.uid
    WHERE d0.folder IS NOT NULL AND v.identity IS NULL
    UNION ALL
    SELECT v.id, v.account, vf.name, v.uidvalidity, v.uid FROM d0
        CROSS JOIN {VAULT_SCHEMA}.folders vf ON vf.account = d0.account
        CROSS JOIN {VAULT_SCHEMA}.messages v ON v.folder_id = vf.id AND v.sha256 = d0.sha256
    WHERE d0.sha256 IS NOT NULL AND v.identity IS NULL AND (vf.name IS NULL OR v.uid IS NULL)
)"""  # noqa: S608 - built from constants

#: The header cache's present rows that match, by their headers, or their message's body; the
#: latter through the index of present rows, so that mail gone from the server isn't read. A row
#: without a body of its own matches by the body of a copy the archive journal links it to,
#: found from the copy (_SERVER_BODY_ID).
_LEAD_SERVER = f"""s0 AS MATERIALIZED (
    SELECT id FROM temp.search_h0
    UNION
    SELECT s.id FROM d0 CROSS JOIN server_messages s
        ON s.account = d0.account AND s.identity = d0.identity AND s.present = 1
    WHERE d0.identity IS NOT NULL
    UNION
    SELECT s.id FROM d0
        CROSS JOIN folders f ON f.account = d0.account AND f.name = d0.folder
        CROSS JOIN server_messages s ON s.folder_id = f.id
            AND s.uidvalidity = d0.uidvalidity AND s.uid = d0.uid AND s.present = 1
    WHERE d0.folder IS NOT NULL AND s.identity IS NULL
    UNION
    SELECT s.id FROM w0
        CROSS JOIN {VAULT_SCHEMA}.job_items i ON i.message = w0.id AND i.state = 'done'
        CROSS JOIN folders f ON f.account = w0.account AND f.name = i.folder
        CROSS JOIN server_messages s ON s.folder_id = f.id
            AND s.uidvalidity = i.uidvalidity AND s.uid = i.uid AND s.present = 1
    WHERE NOT (i.folder IS w0.name AND i.uidvalidity IS w0.uidvalidity AND i.uid IS w0.uid)
        AND NOT EXISTS (SELECT 1 FROM bodies b WHERE {_SERVER_BODY})
)"""  # noqa: S608 - built from constants


def _lead_vault(retired: str | None) -> str:
    """Build the CTE of the vault rows whose body matches, by its key (BodyKey.of), or whose
    header row where they were archived from, no longer present, does: none dated before the
    statement's floor. Each comes with its body's row, so that the statement needn't find it
    by its key again: the one that matched, else, for a row found by its header row, the one
    its key finds, if any. Rows of the same bytes have the same body, so a row found more than
    one way may take any of them.

    Args:
        retired: An SQL expression over the header row ``o`` that is true for a retired
            account's (D7), whose rows show nowhere, so that a copy of one is read through its
            header row whether that row is present or not; None when no account is retired,
            which leaves the CTE as it was.

    Returns:
        The CTE.
    """
    gone = "o.present = 0" if retired is None else f"(o.present = 0 OR {retired})"
    return f"""v0 AS MATERIALIZED (
    SELECT id, max(body) AS body FROM (
        SELECT v.id, v.internal_date, d0.id AS body FROM d0
            CROSS JOIN {VAULT_SCHEMA}.messages v
                ON v.account = d0.account AND v.identity = d0.identity
        WHERE d0.identity IS NOT NULL
        UNION ALL
        SELECT v.id, v.internal_date, d0.id FROM d0
            CROSS JOIN {VAULT_SCHEMA}.folders vf
                ON vf.account = d0.account AND vf.name = d0.folder
            CROSS JOIN {VAULT_SCHEMA}.messages v ON v.folder_id = vf.id
                AND v.uidvalidity = d0.uidvalidity AND v.uid = d0.uid
        WHERE d0.folder IS NOT NULL AND v.identity IS NULL
        UNION ALL
        SELECT v.id, v.internal_date, d0.id FROM d0
            CROSS JOIN {VAULT_SCHEMA}.folders vf ON vf.account = d0.account
            CROSS JOIN {VAULT_SCHEMA}.messages v
                ON v.folder_id = vf.id AND v.sha256 = d0.sha256
        WHERE d0.sha256 IS NOT NULL
        UNION ALL
        SELECT v.id, v.internal_date, (
            SELECT b.id FROM bodies b WHERE b.account = v.account AND (
                (v.identity IS NOT NULL AND b.identity = v.identity)
                OR (v.identity IS NULL AND v.uid IS NOT NULL AND b.folder = vf.name
                    AND b.uidvalidity = v.uidvalidity AND b.uid = v.uid)
                OR (v.identity IS NULL AND v.uid IS NULL AND b.sha256 = v.sha256)
            )
        ) FROM temp.search_h0
            CROSS JOIN server_messages o ON o.id = search_h0.id
            CROSS JOIN folders g ON g.id = o.folder_id
            CROSS JOIN {VAULT_SCHEMA}.folders vf
                ON vf.account = g.account AND vf.name = g.name
            CROSS JOIN {VAULT_SCHEMA}.messages v ON v.folder_id = vf.id
                AND v.uidvalidity = o.uidvalidity AND v.uid = o.uid
        WHERE {gone}
    )
    WHERE :floor IS NULL OR internal_date IS NULL OR internal_date > :floor
    GROUP BY id
)"""  # noqa: S608 - built from constants


#: The vault rows a lead starts from, with no account retired.
_LEAD_VAULT = _lead_vault(None)


def _ago(today: date, count: int, unit: str) -> date:
    """Find the day a time ago, such as ``30d``, points to.

    Months and years go back by the calendar, to the same day of the month, or the month's
    last day when it is shorter: a month before March 31 is February's last day.

    Args:
        today: The day it counts back from.
        count: How many.
        unit: ``d`` days, ``w`` weeks, ``m`` months or ``y`` years.

    Returns:
        The day; the first day Python's dates hold, for a time before it.
    """
    try:
        if unit in ("d", "w"):
            return today - timedelta(days=count * (7 if unit == "w" else 1))
        months = today.year * 12 + today.month - 1 - count * (12 if unit == "y" else 1)
        year, month = divmod(months, 12)
        if year < date.min.year:
            return date.min
        return date(year, month + 1, min(today.day, calendar.monthrange(year, month + 1)[1]))
    except OverflowError:
        return date.min


def _day_start(day: date, tz: tzinfo | None) -> int:
    """Find when a day starts, in Unix seconds, for ``before:`` and ``after:``.

    Args:
        day: The day.
        tz: Its time zone; None for the local one.

    Returns:
        The moment it starts there.
    """
    start = datetime.combine(day, time(), tzinfo=tz)
    if tz is not None:
        return int(start.timestamp())
    try:
        return int(start.astimezone().timestamp())
    except ValueError, OverflowError, OSError:  # 0001-01-01 or 9999-12-31.
        return _local_start(day)


#: A day, in seconds.
_DAY_SECONDS = 24 * 60 * 60


def _local_start(day: date) -> int:
    """Find when a day starts in the local time zone from the zone's offsets from UTC, for
    0001-01-01 and 9999-12-31 (#374).

    ``astimezone()`` of a naive time looks a day either side of it for a fold, outside what
    Python's dates hold for those two days, while ``localtime()`` reads the zone's offset at
    any moment, whatever its year there. The offsets the zone has a day before the day's
    midnight, read as UTC's, at it and a day after each give a moment, that midnight less the
    offset. The day starts at the first of them the zone dates midnight: in a fold that repeats
    midnight, the first of two. In a gap that skips it, where none is, it starts at the last,
    midnight by the offset before the gap, where a gap that starts at midnight ends: as
    ``astimezone()`` has any other day start (PEP 495).

    Args:
        day: The day.

    Returns:
        The moment it starts, in Unix seconds.
    """
    midnight = int(datetime.combine(day, time(), tzinfo=UTC).timestamp())
    starts = {midnight - localtime(midnight + days * _DAY_SECONDS).tm_gmtoff for days in (-1, 0, 1)}
    dated = [start for start in starts if start + localtime(start).tm_gmtoff == midnight]
    return min(dated) if dated else max(starts)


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
                LEFT JOIN bodies b ON s.unreadable_headers = 1 AND b.id = {_SERVER_BODY_ID}
            WHERE s.id IN (SELECT value FROM json_each(?))
            """,  # noqa: S608 - the fragments are constants
            (json.dumps(server_ids),),
        )
    }
    vault = {
        row[0]: row[1:]
        for row in cache.execute(
            f"""
            SELECT v.id, v.account, {VAULT_FOLDER_NAME}, {_VAULT_DATE},
                coalesce(b.from_name, o.from_name), coalesce(b.from_address, o.from_address),
                coalesce(b.subject, o.subject)
            FROM {VAULT_SCHEMA}.messages v {_VAULT_JOINS}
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
            continue  # Gone between the statements; within one snapshot, never.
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
