"""Search: the query language, the trigram index, and what a search shows.

The parser is tested on its own first: every operator, quoting, negation, and invalid input,
which gets a clear error. Then real mailboxes (``tests.core.test_state.Mailbox``) show what
each operator finds, that accents and parts of words match, and that nothing typed ever runs
as SQL or FTS5 syntax.
"""

import hashlib
import json
import re
import sqlite3
import threading
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from mail_archive.core import search as search_module
from mail_archive.core.conversations import parent_ids
from mail_archive.core.db import BUSY_TIMEOUT, CACHE, connect, transaction
from mail_archive.core.imap import parse_header_fields
from mail_archive.core.links import link_by_bytes
from mail_archive.core.search import (
    MAX_BODY_TEXT,
    MAX_PART_DEPTH,
    OPERATORS,
    AttachmentTerm,
    BodyKey,
    BodyText,
    DateTerm,
    Document,
    Field,
    FlagTerm,
    FolderTerm,
    IndexProgress,
    IndexResult,
    MeTerm,
    NeedsReplyTerm,
    Query,
    QueryError,
    RelativeDateTerm,
    StateTerm,
    TextTerm,
    index_body,
    index_vault,
    parse_query,
    read_document,
    search,
    stale_bodies,
)
from mail_archive.core.state import attach_vault, vault_row_states
from mail_archive.core.sync import sync_account
from mail_archive.core.vault import MAILDIR
from mail_archive.demo.generator import BROKEN_CASES, AccountShape, generate
from tests.archiving import generated_server
from tests.core.test_jobs import Unreadable
from tests.core.test_state import ACCOUNT, Mailbox, report_other_sizes
from tests.messages import INVOICE, NEWSLETTER, PLAIN, crlf

# --- The query language -------------------------------------------------------------------------


def terms(text: str) -> tuple[object, ...]:
    """Parse a query into its terms."""
    return parse_query(text).terms


def test_words_and_phrases_match_anywhere() -> None:
    """Bare words and quoted phrases are text terms over every field."""
    assert terms('lunch "on friday"  river') == (
        TextTerm(Field.ANY, "lunch"),
        TextTerm(Field.ANY, "on friday"),
        TextTerm(Field.ANY, "river"),
    )


@pytest.mark.parametrize(
    ("text", "term"),
    [
        ("from:ines", TextTerm(Field.FROM, "ines")),
        ('from:"Ines Moreau"', TextTerm(Field.FROM, "Ines Moreau")),
        ("to:tobias@example.org", TextTerm(Field.TO, "tobias@example.org")),
        ('subject:"lunch on friday"', TextTerm(Field.SUBJECT, "lunch on friday")),
        ("has:attachment", AttachmentTerm()),
        ("is:unread", FlagTerm("unread")),
        ("is:read", FlagTerm("read")),
        ("is:starred", FlagTerm("starred")),
        ("state:server", StateTerm("server")),
        ("state:vault", StateTerm("vault")),
        ("state:only", StateTerm("only")),
        ("state:backup", StateTerm("backup")),
        ("in:INBOX", FolderTerm("INBOX")),
        ('in:"Clients.Café Rosière"', FolderTerm("Clients.Café Rosière")),
        ("before:2026-01-31", DateTerm(True, date(2026, 1, 31))),
        ("after:2024-02-29", DateTerm(False, date(2024, 2, 29))),
        ("FROM:ines", TextTerm(Field.FROM, "ines")),
        ("Is:UNREAD", FlagTerm("unread")),
        ("State:Only", StateTerm("only")),
        ("has:Attachment", AttachmentTerm()),
        ('is:"read"', FlagTerm("read")),
        ("from:me", MeTerm(Field.FROM)),
        ("to:me", MeTerm(Field.TO)),
        ("TO:Me", MeTerm(Field.TO)),
        ("from:meg", TextTerm(Field.FROM, "meg")),
        ("subject:me", TextTerm(Field.SUBJECT, "me")),
        ("is:needs-reply", NeedsReplyTerm()),
        ("is:Needs-Reply", NeedsReplyTerm()),
        ("after:30d", RelativeDateTerm(False, 30, "d")),
        ("before:7d", RelativeDateTerm(True, 7, "d")),
        ("after:2W", RelativeDateTerm(False, 2, "w")),
        ("after:6m", RelativeDateTerm(False, 6, "m")),
        ("before:1y", RelativeDateTerm(True, 1, "y")),
        ("after:0d", RelativeDateTerm(False, 0, "d")),
    ],
)
def test_each_operator(text: str, term: object) -> None:
    """Every operator of PLAN §4, with names and choices in any case, and quoted values; and
    #12's values: me, is:needs-reply and a time ago."""
    assert terms(text) == (term,)


def test_every_operator_is_tested() -> None:
    """The operators are the ones above; #12 gave from:, to:, is:, before: and after: more
    values, not more operators."""
    assert set(OPERATORS) == {
        "from",
        "to",
        "subject",
        "has",
        "is",
        "state",
        "in",
        "before",
        "after",
    }


@pytest.mark.parametrize(
    ("text", "term"),
    [
        ("-lunch", TextTerm(Field.ANY, "lunch", negated=True)),
        ('-"on friday"', TextTerm(Field.ANY, "on friday", negated=True)),
        ("-from:ines", TextTerm(Field.FROM, "ines", negated=True)),
        ("-is:read", FlagTerm("read", negated=True)),
        ("-state:server", StateTerm("server", negated=True)),
        ("-has:attachment", AttachmentTerm(negated=True)),
        ("-in:trash", FolderTerm("trash", negated=True)),
        ("-after:2026-01-01", DateTerm(False, date(2026, 1, 1), negated=True)),
        ("-from:me", MeTerm(Field.FROM, negated=True)),
        ("-is:needs-reply", NeedsReplyTerm(negated=True)),
        ("-before:7d", RelativeDateTerm(True, 7, "d", negated=True)),
        ("--x", TextTerm(Field.ANY, "-x", negated=True)),
        ("--", TextTerm(Field.ANY, "-", negated=True)),
    ],
)
def test_negation(text: str, term: object) -> None:
    """'-' right before any term negates it."""
    assert terms(text) == (term,)


def test_a_colon_after_anything_but_letters_is_text() -> None:
    """Only letters before a colon make an operator: a time, or a bare colon, is text; and
    quotes make anything text."""
    assert terms("10:30 :x") == (TextTerm(Field.ANY, "10:30"), TextTerm(Field.ANY, ":x"))
    assert terms('"re: lunch"') == (TextTerm(Field.ANY, "re: lunch"),)
    assert parse_query("x") == Query((TextTerm(Field.ANY, "x"),))


@pytest.mark.parametrize(
    ("text", "message", "position"),
    [
        ("", "there's nothing to search for", 0),
        ("   ", "there's nothing to search for", 0),
        ("lunch -", "the '-' at character 7 must come right before what it leaves out", 6),
        ("- lunch", "the '-' at character 1", 0),
        ('"lunch', "the quote at character 1 has no closing quote", 0),
        ('subject:"lunch', "the quote at character 9 has no closing quote", 8),
        ('""', "the quotes at character 1 hold nothing", 0),
        ('"   "', "the quotes at character 1 hold nothing", 0),
        ('"lunch"friday', "put a space after the closing quote at character 7", 6),
        ('lun"ch', "the quote at character 4 is inside a word", 3),
        ('from:ines"', "the quote at character 10 is inside a word", 9),
        ("from:", "from: at character 1 needs a value right after the colon, as in from:alice", 0),
        ("x is:", "is: at character 3 needs a value", 2),
        ("re:lunch", "there's no operator re: (at character 1)", 0),
        ("foo:bar", 'put it in quotes: "foo:bar"', 0),
        ("is:unred", 'is: can\'t be "unred"; it takes is:unread, is:read, is:starred', 0),
        ("is:needs", "is:starred, is:needs-reply", 0),
        ("state:archived", "it takes state:server, state:vault, state:only, state:backup", 0),
        ("has:pdf", 'has: can\'t be "pdf"; it takes has:attachment', 0),
        ("before:yesterday", "before: needs a day written YYYY-MM-DD, such as before:2026-0", 0),
        ("after:2026-02-30", 'not "2026-02-30"', 0),
        ("after:2026-1-5", 'not "2026-1-5"', 0),
        ("after:26-01-05", 'not "26-01-05"', 0),
        ("after:30", "or a time ago in days, weeks, months or years, such as after:30d", 0),
        ("after:30h", 'not "30h"', 0),
        ("before:-7d", 'not "-7d"', 0),
        ("after:1234567d", 'not "1234567d"', 0),
        ('re:"lunch"', "there's no operator re: (at character 1)", 0),
        ('re:"lunch"', 'put it in quotes: "re:lunch"', 0),
        ('x foo:"a b"', 'put it in quotes: "foo:a b"', 2),
        ("--from:alice", "the '-' at character 1 is doubled", 0),
        ("a" + chr(0) + "b", "the query holds a NUL character, at character 2", 1),
        ("x " + chr(0xDCFF), "the query holds bytes that aren't text, at character 3", 2),
    ],
)
def test_invalid_queries_get_clear_errors(text: str, message: str, position: int) -> None:
    """What is wrong, where, and how to write it."""
    with pytest.raises(QueryError) as caught:
        parse_query(text)
    assert message in str(caught.value)
    assert caught.value.position == position


def test_unknown_operator_errors_name_the_operators() -> None:
    """The error lists what there is."""
    with pytest.raises(QueryError, match="the operators are from:, to:, subject:, has:, is:"):
        parse_query("form:ines")


def test_every_operator_comes_with_an_example_that_reads() -> None:
    """An operator added without an example can't be: the error a missing value gets quotes it,
    and it is a query the parser takes."""
    for name, operator in OPERATORS.items():
        assert operator.example.startswith(f"{name}:")
        assert parse_query(operator.example).terms
        with pytest.raises(QueryError, match=f"as in {re.escape(operator.example)}"):
            parse_query(f"{name}:")


def test_a_term_with_no_plan_is_an_error() -> None:
    """A term type #12 adds without a case in the plan fails plainly, not with a NULL."""

    @dataclass(frozen=True)
    class Unplanned:
        negated: bool = False

    query = Query((Unplanned(),))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="no plan for the term"):
        search_module._Plan(query, None, None, backups=False)


# --- Searching ----------------------------------------------------------------------------------

LUNCH = crlf(
    """\
Date: Thu, 24 Sep 2026 10:48:00 +0200
From: Ines Moreau <ines@example.com>
To: Tobias Klein <tobias@example.org>
Cc: =?UTF-8?Q?Ren=C3=A9e_Faure?= <renee@example.net>
Subject: Lunch at the Café by the river
Message-ID: <lunch@example.com>
MIME-Version: 1.0
Content-Type: text/plain; charset=utf-8

They do a slow-smoked brisket on Fridays. Shall we?
"""
)

BODY_ONLY = crlf(
    """\
Date: Fri, 25 Sep 2026 09:00:00 +0000
From: Hugo Kaur <hugo@example.org>
To: Ines Moreau <ines@example.com>
Subject: Notes from Tuesday
Message-ID: <notes@example.org>
MIME-Version: 1.0
Content-Type: text/plain; charset=utf-8

The quarterly zeppelin numbers are in.
"""
)

INJECTION = crlf(
    """\
Date: Sat, 26 Sep 2026 09:00:00 +0000
From: Odd Sender <odd@example.org>
To: Ines Moreau <ines@example.com>
Subject: It's 100% NEAR(done) * OR "maybe"; DROP TABLE server_messages; --
Message-ID: <odd@example.org>
MIME-Version: 1.0
Content-Type: text/plain; charset=utf-8

Nothing to see.
"""
)

DAY = datetime(2026, 9, 24, 7, 30, tzinfo=UTC)


@pytest.fixture
def box(tmp_path: Path) -> Iterator[Mailbox]:
    """A mailbox with a few messages, synced, and the newsletter archived.

    Yields:
        The mailbox.
    """
    mailbox = Mailbox(tmp_path)
    server = mailbox.server
    server.add_message("INBOX", LUNCH, flags={"\\Seen"}, internal_date=DAY)
    server.add_message("INBOX", BODY_ONLY, internal_date=DAY + timedelta(days=1))
    server.add_message(
        "Archive", INVOICE, flags={"\\Flagged", "\\Seen"}, internal_date=DAY - timedelta(days=3)
    )
    server.add_message("INBOX", NEWSLETTER, internal_date=DAY - timedelta(days=1))
    server.add_message("Trash", INJECTION, internal_date=DAY + timedelta(days=2))
    mailbox.sync()
    mailbox.archive(folder="INBOX")
    yield mailbox
    mailbox.close()


def subjects(box: Mailbox, query: str, **options: object) -> list[str]:
    """Search, and list each hit's subject, newest first."""
    with attach_vault(box.cache, box.vault):
        index_vault(box.cache, box.vault)
        return [hit.subject or "" for hit in search(box.cache, query, **options).hits]


LUNCH_SUBJECT = "Lunch at the Café by the river"
NOTES = "Notes from Tuesday"
INVOICE_SUBJECT = "Invoice LU-2026-0917"
MENU = "Café menu for October"
ODD = """It's 100% NEAR(done) * OR "maybe"; DROP TABLE server_messages; --"""


def test_accents_and_parts_of_words_match(box: Mailbox) -> None:
    """The acceptance cases: "cafe" finds "Café", and "isket" finds "Brisket"."""
    assert subjects(box, "cafe") == [LUNCH_SUBJECT, MENU]
    assert subjects(box, "CAFÉ") == [LUNCH_SUBJECT, MENU]
    assert subjects(box, "isket") == [LUNCH_SUBJECT]  # In its body: "brisket".
    assert subjects(box, "BRISK") == [LUNCH_SUBJECT]
    assert subjects(box, "renee") == [LUNCH_SUBJECT, MENU]  # A Cc name: "Renée", encoded.


def test_body_text_is_found_for_archived_mail_only(box: Mailbox) -> None:
    """Bodies are indexed from the vault: the archived note's word, not the unarchived invoice's."""
    assert subjects(box, "zeppelin") == [NOTES]
    assert subjects(box, "attached") == []  # Only in the invoice's body, which isn't archived.
    box.archive()
    assert subjects(box, "attached") == [INVOICE_SUBJECT]


def test_field_operators_look_in_their_field(box: Mailbox) -> None:
    """from:, to: (To or Cc) and subject: each look only where they say."""
    assert subjects(box, "from:kaur") == [NOTES]
    assert subjects(box, "from:ines@example") == [LUNCH_SUBJECT]
    assert subjects(box, "to:renee") == [LUNCH_SUBJECT, MENU]
    assert subjects(box, "to:ines") == [ODD, NOTES, MENU]
    assert subjects(box, "subject:zeppelin") == []
    assert subjects(box, 'subject:"by the river"') == [LUNCH_SUBJECT]
    assert subjects(box, '"the river"') == [LUNCH_SUBJECT]
    assert subjects(box, '"river the"') == []


def test_every_term_must_match_and_negation_leaves_out(box: Mailbox) -> None:
    """Terms are ANDed; '-' leaves out what its term matches."""
    assert subjects(box, "cafe river") == [LUNCH_SUBJECT]
    assert subjects(box, "river brisket") == [LUNCH_SUBJECT]  # A subject's word and a body's.
    assert subjects(box, "from:ines brisket") == [LUNCH_SUBJECT]
    assert subjects(box, "invoice attached") == []  # Not archived: its body isn't indexed.
    assert subjects(box, "river -brisket") == []  # Left out by a word of its body.
    assert subjects(box, "cafe -river") == [MENU]
    assert subjects(box, "cafe -from:ines") == [MENU]
    assert subjects(box, "-cafe") == [ODD, NOTES, INVOICE_SUBJECT]


def test_flags_attachments_and_folders(box: Mailbox) -> None:
    """is:, has: and in:, by name in any case or by special use."""
    assert subjects(box, "is:unread") == [ODD, NOTES, MENU]
    assert subjects(box, "is:read") == [LUNCH_SUBJECT, INVOICE_SUBJECT]
    assert subjects(box, "is:starred") == [INVOICE_SUBJECT]
    assert subjects(box, "-is:starred") == [ODD, NOTES, LUNCH_SUBJECT, MENU]
    assert subjects(box, "has:attachment") == [INVOICE_SUBJECT]
    assert subjects(box, "in:archive") == [INVOICE_SUBJECT]
    assert subjects(box, "in:inbox") == [NOTES, LUNCH_SUBJECT, MENU]
    assert subjects(box, "in:Inbox") == subjects(box, "in:INBOX")
    assert subjects(box, "in:trash") == [ODD]
    assert subjects(box, "-in:inbox") == [ODD, INVOICE_SUBJECT]


def test_dates_are_the_days_the_server_received_mail_in_the_local_time_zone(box: Mailbox) -> None:
    """after: includes its day, before: doesn't, both by INTERNALDATE in the time zone (D18)."""
    assert subjects(box, "after:2026-09-24", tz=UTC) == [ODD, NOTES, LUNCH_SUBJECT]
    assert subjects(box, "before:2026-09-24", tz=UTC) == [MENU, INVOICE_SUBJECT]
    assert subjects(box, "after:2026-09-23 before:2026-09-25", tz=UTC) == [LUNCH_SUBJECT, MENU]
    # 07:30 UTC on the 24th is still the 23rd ten hours west of Greenwich.
    west = timezone(timedelta(hours=-10))
    assert subjects(box, "after:2026-09-24 before:2026-09-25", tz=west) == [NOTES]
    assert subjects(box, "-after:2026-09-24", tz=UTC) == [MENU, INVOICE_SUBJECT]


def test_a_time_ago_is_the_day_that_long_before_today(box: Mailbox) -> None:
    """after:2d and before:2d are the day two days before the search's today, in its time
    zone, taken as a day written out is (#12); they move on with the clock."""
    now = DAY + timedelta(days=2)  # 2026-09-26, 07:30 UTC.
    for ago, day in (("2d", "2026-09-24"), ("3d", "2026-09-23"), ("1w", "2026-09-19")):
        for operator in ("after", "before", "-after"):
            assert subjects(box, f"{operator}:{ago}", tz=UTC, now=now) == subjects(
                box, f"{operator}:{day}", tz=UTC
            ), (operator, ago)
    assert subjects(box, "after:0d", tz=UTC, now=now) == [ODD]  # Today: the 26th.
    assert subjects(box, "after:1d before:0d", tz=UTC, now=now) == [NOTES]
    assert subjects(box, "after:0d", tz=UTC, now=now + timedelta(days=1)) == []
    # Days start in the search's time zone: ten hours west of Greenwich, the 25th starts at
    # 10:00 UTC, after the notes came in.
    west = timezone(timedelta(hours=-10))
    noon = datetime(2026, 9, 26, 12, 0, tzinfo=UTC)
    assert subjects(box, "after:1d", tz=UTC, now=noon) == [ODD, NOTES]
    assert subjects(box, "after:1d", tz=west, now=noon) == [ODD]
    assert subjects(box, "after:1m", tz=UTC, now=now) == subjects(box, "after:2026-08-26", tz=UTC)
    assert subjects(box, "after:1y", tz=UTC, now=now) == subjects(box, "-zzzzqq")
    assert subjects(box, "before:999999y", tz=UTC, now=now) == []


@pytest.mark.parametrize(
    ("today", "count", "unit", "day"),
    [
        (date(2026, 9, 26), 30, "d", date(2026, 8, 27)),
        (date(2026, 9, 26), 2, "w", date(2026, 9, 12)),
        (date(2026, 3, 31), 1, "m", date(2026, 2, 28)),
        (date(2024, 3, 31), 1, "m", date(2024, 2, 29)),
        (date(2026, 1, 15), 13, "m", date(2024, 12, 15)),
        (date(2024, 2, 29), 1, "y", date(2023, 2, 28)),
        (date(2026, 9, 26), 0, "y", date(2026, 9, 26)),
        (date(2026, 9, 26), 999999, "d", date.min),
        (date(2026, 9, 26), 3000, "y", date.min),
        (date(2026, 9, 26), 999999, "m", date.min),
    ],
)
def test_months_and_years_ago_go_by_the_calendar(
    today: date, count: int, unit: str, day: date
) -> None:
    """A month ago is the same day last month, or its last day; past the first day Python
    holds, the first day."""
    assert search_module._ago(today, count, unit) == day


def test_states_in_a_query(box: Mailbox) -> None:
    """state: finds where mail lives (D10)."""
    assert subjects(box, "state:vault") == [NOTES, LUNCH_SUBJECT, MENU]
    assert subjects(box, "state:server") == [ODD, INVOICE_SUBJECT]
    assert subjects(box, "-state:server") == [NOTES, LUNCH_SUBJECT, MENU]
    assert subjects(box, "state:only") == []
    assert subjects(box, "state:backup") == []


def test_short_terms_fall_back_to_like_outside_bodies(box: Mailbox) -> None:
    """Under three characters the trigram index can't help: LIKE over the headers, not bodies."""
    assert subjects(box, "lu") == [LUNCH_SUBJECT, INVOICE_SUBJECT]
    assert subjects(box, "subject:by") == [LUNCH_SUBJECT]
    assert subjects(box, "from:hu") == [NOTES]
    assert subjects(box, "to:ob") == [LUNCH_SUBJECT, MENU, INVOICE_SUBJECT]  # tobias
    assert subjects(box, "in") == [ODD, NOTES, LUNCH_SUBJECT, MENU, INVOICE_SUBJECT]  # ines
    assert subjects(box, "sl") == []  # Only in a body: "slow-smoked".
    assert subjects(box, "-lu") == [ODD, NOTES, MENU]
    assert subjects(box, "100%") == [ODD]
    assert subjects(box, "0%") == [ODD]  # "%" matches itself, not anything.
    assert subjects(box, "_") == [ODD]  # So does "_": only "server_messages" has one.


@pytest.mark.parametrize(
    "query",
    [
        '"NEAR(done)"',
        '"* OR "',
        "DROP",
        "'; DROP TABLE server_messages; --",
        'subject:"DROP TABLE server_messages; --"',
        '"\'"',
        "it's",
        'maybe"',
    ],
)
def test_queries_only_ever_bind_their_text(box: Mailbox, query: str) -> None:
    """FTS5 and SQL syntax in a query is text to find, never code: the odd subject is found
    by its own words, and the cache is intact."""
    try:
        found = subjects(box, query)
    except QueryError:
        assert query == 'maybe"'  # A quote inside a word is a query error, not SQL.
        return
    assert found in ([ODD], [])
    (count,) = box.cache.execute("SELECT count(*) FROM server_messages").fetchone()
    assert count == 5


def test_nothing_typed_is_read_as_fts5(box: Mailbox) -> None:
    """Words FTS5 would read as operators, such as OR, NEAR and *, are just text to match."""
    assert subjects(box, "NEAR") == [ODD]
    assert subjects(box, '"* OR"') == [ODD]
    assert subjects(box, "river OR zeppelin") == []  # Every term must match: no OR.


def test_a_row_whose_headers_sync_couldnt_read_never_matches_flags(box: Mailbox) -> None:
    """A minimal row's flags are unknown: neither is:unread nor -is:unread finds it."""
    with transaction(box.cache):
        folder_id = box.cache.execute("SELECT id FROM folders WHERE name = 'Archive'").fetchone()[0]
        box.cache.execute(
            "INSERT INTO server_messages (account, folder_id, uidvalidity, uid, identity, "
            "message_id, size, unreadable_headers) VALUES (?, ?, 1, 999, NULL, NULL, 10, 1)",
            (ACCOUNT, folder_id),
        )
    with attach_vault(box.cache, box.vault):
        unread = {hit.id for hit in search(box.cache, "is:unread").hits}
        read = {hit.id for hit in search(box.cache, "-is:unread").hits}
        everything = {hit.id for hit in search(box.cache, "-zzzzqq").hits}
    (minimal,) = everything - unread - read
    assert box.cache.execute(
        "SELECT unreadable_headers FROM server_messages WHERE id = ?", (minimal,)
    ).fetchone() == (1,)


def test_mail_only_in_the_vault_shows_its_files_headers(box: Mailbox) -> None:
    """After the cache is lost and rebuilt, vault mail the server no longer has is still found,
    with the subject and sender its file gives."""
    with transaction(box.cache):
        box.cache.execute("DELETE FROM accounts")  # Every cached row goes with it.
    box.server.expunge("INBOX", [1, 2, 3])
    box.sync()
    with attach_vault(box.cache, box.vault):
        index_vault(box.cache, box.vault)
        hits = search(box.cache, "from:moreau").hits
    assert [(hit.kind, hit.subject, hit.from_name, hit.folder) for hit in hits] == [
        ("vault", LUNCH_SUBJECT, "Ines Moreau", "INBOX")
    ]
    assert hits[0].internal_date == int(DAY.timestamp())
    assert hits[0].state.glyph == "⊘"


def test_results_come_newest_first_in_pages(box: Mailbox) -> None:
    """By INTERNALDATE, newest first, a page at a time."""
    with attach_vault(box.cache, box.vault):
        first = search(box.cache, "-zzzzqq", limit=2)
        second = search(box.cache, "-zzzzqq", limit=2, offset=2)
        last = search(box.cache, "-zzzzqq", limit=2, offset=4)
        with pytest.raises(ValueError, match="no page"):
            search(box.cache, "x", limit=0)
    assert [hit.subject for hit in first.hits] == [ODD, NOTES]
    assert first.more and second.more and not last.more
    assert [hit.subject for hit in second.hits + last.hits] == [
        LUNCH_SUBJECT,
        MENU,
        INVOICE_SUBJECT,
    ]
    dates = [hit.internal_date for hit in first.hits + second.hits + last.hits]
    assert dates == sorted(dates, reverse=True)


def test_a_reader_sees_what_other_connections_commit(box: Mailbox, tmp_path: Path) -> None:
    """A connection that stays open, as the TUI's does, never searches what it read before:
    another connection's sync, or an archive into vault.db, shows in its next search."""
    from mail_archive.core.db import CACHE, connect

    reader = connect(tmp_path / "cache.db", CACHE)
    try:
        with attach_vault(reader, box.vault):
            index_vault(reader, box.vault)
            assert [h.state.glyph for h in search(reader, "zeppelin").hits] == ["▣"]
            assert search(reader, "state:only").hits == []

            box.server.expunge("INBOX", [2])  # The notes, archived.
            box.sync()  # Through the other connection.
            assert [h.state.glyph for h in search(reader, "zeppelin").hits] == ["⊘"]
            assert [h.subject for h in search(reader, "state:only").hits] == [NOTES]

            box.archive(folder="Archive")  # vault.db, through its own connection.
            assert [h.state.glyph for h in search(reader, "has:attachment").hits] == ["▣"]

            box.server.expunge("Archive", [1])
            box.sync()
            assert [h.subject for h in search(reader, "state:only").hits] == [
                NOTES,
                INVOICE_SUBJECT,
            ]
    finally:
        reader.close()


def test_a_search_can_keep_to_one_account(box: Mailbox) -> None:
    """--account's filter."""
    assert subjects(box, "cafe", account=ACCOUNT) == [LUNCH_SUBJECT, MENU]
    assert subjects(box, "cafe", account="other") == []


def test_gmail_folders_are_labels(tmp_path: Path) -> None:
    """On Gmail, in:inbox and in:LABEL look at X-GM-LABELS; in:trash at the Trash folder."""
    gmail = Mailbox(tmp_path, gmail=True)
    try:
        gmail.server.add_message("INBOX", LUNCH, internal_date=DAY, labels={"Receipts"})
        gmail.server.add_message("[Gmail]/All Mail", BODY_ONLY, internal_date=DAY)
        gmail.server.add_message("[Gmail]/Trash", INVOICE, internal_date=DAY)
        gmail.sync()
        assert subjects(gmail, "in:inbox") == [LUNCH_SUBJECT]
        assert subjects(gmail, "in:receipts") == [LUNCH_SUBJECT]
        assert subjects(gmail, 'in:"[Gmail]/All Mail"') == [LUNCH_SUBJECT, NOTES]
        assert subjects(gmail, "in:all") == [LUNCH_SUBJECT, NOTES]
        assert subjects(gmail, "in:trash") == [INVOICE_SUBJECT]
        gmail.archive()
        assert subjects(gmail, "in:inbox state:vault") == [LUNCH_SUBJECT]
    finally:
        gmail.close()


# --- What a message's bytes say -----------------------------------------------------------------


def test_a_document_holds_the_headers_and_the_plain_text() -> None:
    """Decoded headers, normalized addresses, the Date header, attachments, plain text."""
    document = read_document(LUNCH)
    assert document == Document(
        subject=LUNCH_SUBJECT,
        from_name="Ines Moreau",
        from_address="ines@example.com",
        recipients=("Tobias Klein", "tobias@example.org", "Renée Faure", "renee@example.net"),
        date=int(datetime(2026, 9, 24, 8, 48, tzinfo=UTC).timestamp()),
        has_attachment=False,
        body="They do a slow-smoked brisket on Fridays. Shall we?\n",
        message_id="<lunch@example.com>",
    )
    invoice = read_document(INVOICE)
    assert invoice.has_attachment
    assert invoice.body == "Your invoice is attached."  # Not the HTML part (#8 adds it).
    assert read_document(NEWSLETTER).subject == MENU  # Folded, and encoded.


def test_a_documents_threading_headers_are_read_as_sync_reads_a_header_rows() -> None:
    """A message's first Message-ID field, normalized as a vault copy's identity reads it, and
    its first In-Reply-To and References fields, unfolded, as sync keeps a header row's: what
    threads mail the header cache has no row for (#103). Without them, there are none."""
    raw = crlf(
        "Message-ID: < reply@example.com >\n"
        "Message-ID: <second@example.com>\n"
        "References: <start@example.com>\n <middle@example.com>\n"
        "References: <other@example.com>\n"
        "In-Reply-To: Ines's message of Monday <middle@example.com>\n"
        "Subject: Re: Plans\n\nYes.\n"
    )
    document = read_document(raw)
    assert document.message_id == "<reply@example.com>"
    assert document.references == parse_header_fields(raw)["references"]
    assert document.in_reply_to == "Ines's message of Monday <middle@example.com>"
    assert parent_ids(document.references, document.in_reply_to) == (
        "<start@example.com>",
        "<middle@example.com>",
    )
    bare = read_document(crlf("Subject: Plans\n\nYes.\n"))
    assert (bare.message_id, bare.in_reply_to, bare.references) == (None, None, None)


def test_a_body_is_cut_to_the_most_the_index_takes() -> None:
    """A huge text part is indexed up to MAX_BODY_TEXT characters."""
    huge = crlf("Subject: big\nContent-Type: text/plain\n\n" + "word " * (MAX_BODY_TEXT // 2))
    assert len(read_document(huge).body) == MAX_BODY_TEXT


@pytest.mark.parametrize("shape", list(AccountShape), ids=str)
def test_every_generated_message_can_be_read(shape: AccountShape) -> None:
    """The generator's whole corpus, broken cases included, reads without an error, and no
    text holds a lone surrogate, which SQLite couldn't store."""
    seen: set[str] = set()
    for message in generate(shape, seed=3, size=600):
        document = read_document(message.raw)
        for text in (
            document.subject,
            document.from_name,
            document.from_address,
            document.body,
            *document.recipients,
            document.message_id,
            document.in_reply_to,
            document.references,
        ):
            if text is not None:
                text.encode("utf-8")
        if message.case is not None:
            seen.add(message.case)
    assert BROKEN_CASES <= seen


@pytest.fixture
def cache(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """An empty header cache, with an empty vault attached.

    Yields:
        Its connection.
    """
    from mail_archive.core.db import CACHE, connect

    connection = connect(tmp_path / "cache.db", CACHE)
    with attach_vault(connection, None):
        yield connection
    connection.close()


def test_a_later_source_is_never_undone(cache: sqlite3.Connection) -> None:
    """A body indexed from HTML (#8's later source) stands against the plain-text indexer."""
    key = BodyKey(identity="mid:10:<a@example.com>")
    html = Document(subject="Weekly", body="seen only in html")
    later = BodyText.PLAIN + 1
    assert index_body(cache, ACCOUNT, key, html, source=later)  # type: ignore[arg-type]
    assert not index_body(cache, ACCOUNT, key, Document(subject="Weekly", body="plain"))
    rows = cache.execute("SELECT source FROM bodies").fetchall()
    assert rows == [(later,)]
    assert stale_bodies(cache, later) == []  # type: ignore[arg-type]
    assert stale_bodies(cache, later + 1) == [(ACCOUNT, key)]  # type: ignore[arg-type]
    matches = cache.execute(
        "SELECT count(*) FROM body_index WHERE body_index MATCH ?", ('"html"',)
    ).fetchone()
    assert matches == (1,)


def test_indexing_again_replaces_the_text(cache: sqlite3.Connection) -> None:
    """The same key indexed again keeps one row, with the new text only."""
    key = BodyKey(folder="INBOX", uidvalidity=7, uid=3)
    index_body(cache, ACCOUNT, key, Document(body="first words"))
    with transaction(cache):  # In the caller's transaction, as batches do.
        index_body(cache, ACCOUNT, key, Document(body="second words"))
    assert cache.execute("SELECT count(*) FROM bodies").fetchone() == (1,)
    for word, count in (("first", 0), ("second", 1)):
        assert cache.execute(
            "SELECT count(*) FROM body_index WHERE body_index MATCH ?", (f'"{word}"',)
        ).fetchone() == (count,)


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"identity": "gm:1", "sha256": "ab"},
        {"folder": "INBOX", "uidvalidity": 1},
        {"identity": "gm:1", "folder": "INBOX", "uidvalidity": 1, "uid": 2},
    ],
)
def test_a_body_key_is_exactly_one_key(fields: dict[str, object]) -> None:
    """An identity, a place, or a sha256: never none, nor two."""
    with pytest.raises(ValueError, match="a body key is"):
        BodyKey(**fields)  # type: ignore[arg-type]


def test_a_body_key_prefers_the_identity() -> None:
    """Identity, else place, else bytes."""
    place = {"folder": "INBOX", "uidvalidity": 1, "uid": 2}
    assert BodyKey.of(identity="gm:1", **place) == BodyKey(identity="gm:1")
    assert BodyKey.of(identity=None, **place) == BodyKey(**place)
    assert BodyKey.of(identity=None, folder=None, uidvalidity=1, uid=2, sha256="ab") == BodyKey(
        sha256="ab"
    )
    assert BodyKey.of(identity=None, folder=None, uidvalidity=None, uid=None) is None


def test_indexing_the_vault_reads_each_file_once_and_reports_what_it_cannot(
    box: Mailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each new archived message once; nothing the second time; an unreadable file reported,
    and indexed by a later run."""
    events: list[IndexProgress] = []
    with attach_vault(box.cache, box.vault):
        first = index_vault(box.cache, box.vault, progress=events.append, batch_size=2)
        again = index_vault(box.cache, box.vault)
    assert (first.indexed, first.failed) == (3, [])
    assert events == [IndexProgress(2, 3), IndexProgress(3, 3)]
    assert (again.indexed, again.failed) == (0, [])

    box.archive(folder="Archive")  # The invoice.
    (unreadable,) = (box.vault.root / MAILDIR / "work" / "Archive" / "cur").iterdir()

    def refuse(path: Path) -> bytes:
        raise PermissionError(13, "Permission denied", str(path))

    with monkeypatch.context() as patch:
        patch.setattr(search_module, "read_file", refuse)
        with attach_vault(box.cache, box.vault):
            result = index_vault(box.cache, box.vault)
    assert result.indexed == 0
    assert result.failed == [(f"work/Archive/cur/{unreadable.name}", "Permission denied")]
    with attach_vault(box.cache, box.vault):
        assert index_vault(box.cache, box.vault).indexed == 1


def test_one_file_that_cant_be_read_costs_only_itself(
    box: Mailbox, caplog: pytest.LogCaptureFixture
) -> None:
    """Whatever goes wrong reading one file's contents, the others are indexed, and the log
    names only the error's kind, never what the message says (D16)."""
    contents = "the-words-of-a-message"

    def reader(raw: bytes) -> Document:
        if b"zeppelin" in raw:
            raise ValueError(contents)
        return read_document(raw)

    with attach_vault(box.cache, box.vault):
        result = index_vault(box.cache, box.vault, reader=reader)
    assert result.indexed == 2
    ((relative, why),) = result.failed
    assert relative.startswith("work/INBOX/cur/")
    assert why == "its contents couldn't be read (ValueError)"
    assert contents not in caplog.text
    assert subjects(box, "zeppelin") == [NOTES]  # Indexed by the next run, which can read it.


def test_a_later_reader_indexes_again_what_an_earlier_one_did(box: Mailbox) -> None:
    """#8's way in: index_vault with a later source and its own reader replaces each body that
    an earlier source indexed, and leaves alone what it already covers."""
    later = BodyText.PLAIN + 1

    def with_html(raw: bytes) -> Document:
        return replace(read_document(raw), body="text found only in html parts")

    with attach_vault(box.cache, box.vault):
        assert index_vault(box.cache, box.vault).indexed == 3
        again = index_vault(box.cache, box.vault, source=later, reader=with_html)  # type: ignore[arg-type]
        assert again.indexed == 3
        assert index_vault(box.cache, box.vault, source=later).indexed == 0  # type: ignore[arg-type]
    assert subjects(box, '"only in html"') == [NOTES, LUNCH_SUBJECT, MENU]
    assert subjects(box, "zeppelin") == []  # The plain text was replaced.


def test_on_gmail_indexing_keeps_the_x_gm_thrid_vault_db_records(tmp_path: Path) -> None:
    """A Gmail copy's body keeps the X-GM-THRID that vault.db records for it, which threads it
    (#157). A body indexed before vault.db recorded it, as by an earlier version, or by the
    reader, takes it without its file being read again, and waits to be threaded again; one
    indexed from less than the source asked for takes it as it is indexed again."""
    gmail = Mailbox(tmp_path, gmail=True)
    try:
        gmail.add("[Gmail]/All Mail", PLAIN, gm_msgid=101, gm_thrid=7)
        gmail.add("[Gmail]/All Mail", INVOICE, gm_msgid=102, gm_thrid=7)
        gmail.add("[Gmail]/All Mail", NEWSLETTER, gm_msgid=103, gm_thrid=9)
        assert gmail.sync().swept
        gmail.archive()
        recorded = dict(gmail.vault_db.execute("SELECT identity, gm_thrid FROM messages"))
        assert sorted(recorded.values()) == [7, 7, 9]
        read: list[bytes] = []

        def reader(raw: bytes) -> Document:
            read.append(raw)
            return read_document(raw)

        def index(source: BodyText = BodyText.PLAIN) -> IndexResult:
            read.clear()
            with attach_vault(gmail.cache, gmail.vault):
                return index_vault(gmail.cache, gmail.vault, source=source, reader=reader)

        def bodies() -> dict[str, tuple[int | None, int]]:
            return {
                identity: (thrid, waiting)
                for identity, thrid, waiting in gmail.cache.execute(
                    "SELECT identity, gm_thrid, to_thread FROM bodies"
                )
            }

        assert index().indexed == 3
        assert bodies() == {identity: (thrid, 1) for identity, thrid in recorded.items()}
        gmail.cache.execute("UPDATE bodies SET gm_thrid = NULL, to_thread = 0")  # From before.

        assert (index().indexed, read) == (0, [])
        assert bodies() == {identity: (thrid, 1) for identity, thrid in recorded.items()}
        assert (index().indexed, read) == (0, [])  # Nothing is left to give.

        gmail.cache.execute("UPDATE bodies SET gm_thrid = NULL, to_thread = 0")
        assert (index(BodyText.HTML).indexed, len(read)) == (3, 3)  # Read again for HTML.
        assert bodies() == {identity: (thrid, 1) for identity, thrid in recorded.items()}
    finally:
        gmail.close()


def test_index_body_stores_what_any_reader_gives(cache: sqlite3.Connection) -> None:
    """A body longer than the index takes is cut, and a surrogate on its own in any field, which
    SQLite can't store, becomes U+FFFD."""
    lone, replacement = chr(0xDCFF), chr(0xFFFD)
    document = Document(
        subject=f"odd {lone} subject",
        from_name=lone,
        recipients=(f"to {lone}",),
        body="word " * MAX_BODY_TEXT + lone,
    )
    assert index_body(cache, ACCOUNT, BodyKey(identity="mid:1:<odd@example.com>"), document)
    stored = cache.execute("SELECT subject, from_name, recipients FROM bodies").fetchone()
    assert stored == (f"odd {replacement} subject", replacement, f"to {replacement}")


# --- Indexing that never holds up the reader (#113) ----------------------------------------------


def matches(cache: sqlite3.Connection, word: str) -> int:
    """Count the bodies the index finds a word in."""
    return cache.execute(
        "SELECT count(*) FROM body_index WHERE body_index MATCH ?", (f'"{word}"',)
    ).fetchone()[0]


class FailingIndex(sqlite3.Connection):
    """A connection whose writes to the body index fail, as a full disk would make them fail.

    Attributes:
        error: What such a write raises: KeyboardInterrupt for Ctrl-C landing just then.
    """

    error: type[BaseException] = sqlite3.OperationalError

    def execute(self, sql: str, *args: object) -> sqlite3.Cursor:
        """Run a statement, unless it writes the body index.

        Args:
            sql: The statement.
            *args: Its parameters.

        Returns:
            The cursor.

        Raises:
            BaseException: :attr:`error`, for a write to the body index.
        """
        if sql.startswith("INSERT INTO body_index"):
            raise self.error("between a body's statements")
        return super().execute(sql, *args)


@pytest.mark.parametrize("error", [sqlite3.OperationalError, KeyboardInterrupt])
def test_a_body_and_its_index_row_are_written_together_or_not_at_all(
    tmp_path: Path, error: type[BaseException]
) -> None:
    """An error between a body's statements, once its row is written and before its index row
    is, Ctrl-C included, leaves neither, and no transaction open on the connection, which has
    vault.db attached as the TUI's data thread's has. Indexing again so leaves the body indexed
    before as it was (#113)."""
    path = tmp_path / "cache.db"
    connect(path, CACHE).close()
    key = BodyKey(identity="mid:1:<weekly@example.com>")

    def index_failing(document: Document) -> None:
        with closing(sqlite3.connect(path, autocommit=True, factory=FailingIndex)) as failing:
            failing.error = error  # type: ignore[attr-defined]
            with attach_vault(failing, None):
                with pytest.raises(error):
                    index_body(failing, ACCOUNT, key, document, source=BodyText.HTML)
                assert not failing.in_transaction

    index_failing(Document(subject="Weekly", body="first words"))
    with closing(connect(path, CACHE)) as cache:
        assert cache.execute("SELECT count(*) FROM bodies").fetchone() == (0,)
        assert matches(cache, "first") == 0
        assert index_body(cache, ACCOUNT, key, Document(subject="Weekly", body="first words"))
    index_failing(Document(subject="Monthly", body="second words"))
    with closing(connect(path, CACHE)) as cache:
        assert cache.execute("SELECT subject, source FROM bodies").fetchall() == [
            ("Weekly", BodyText.PLAIN)
        ]
        assert (matches(cache, "first"), matches(cache, "second")) == (1, 0)


def test_indexing_waits_for_another_writer_of_cache_db_then_indexes(
    cache: sqlite3.Connection, tmp_path: Path
) -> None:
    """While another connection writes cache.db, as a sync does, indexing an opened message,
    on a connection with vault.db attached, waits for that commit, then indexes, rather than
    failing (#113)."""
    writing = threading.Event()

    def write() -> None:
        with closing(connect(tmp_path / "cache.db", CACHE)) as other, transaction(other):
            other.execute("INSERT INTO ui_state (key, value) VALUES ('scope', 'server')")
            writing.set()
            time.sleep(0.3)

    writer = threading.Thread(target=write)
    writer.start()
    try:
        assert writing.wait(BUSY_TIMEOUT)
        start = time.monotonic()
        indexed = index_body(
            cache,
            ACCOUNT,
            BodyKey(identity="mid:2:<report@example.com>"),
            Document(subject="Report", body="quarterly figures"),
            source=BodyText.HTML,
        )
        waited = time.monotonic() - start
    finally:
        writer.join()
    assert indexed
    assert 0.1 < waited < BUSY_TIMEOUT / 2
    assert matches(cache, "quarterly") == 1


def test_indexing_the_vault_never_waits_for_another_writer_of_vault_db(
    box: Mailbox, tmp_path: Path
) -> None:
    """While another connection holds vault.db's write lock, as an archive's planning does,
    index_vault indexes at once: its transactions lock cache.db alone (#113).

    It runs on a connection that attached vault.db as it opened, as the TUI's indexing job and
    the command line's do. Not on box.cache: sqlite3 keeps the BEGIN IMMEDIATE that its sync
    ran before vault.db was attached, which locks only what was attached then, and so would
    never wait here, fix or no fix."""
    with (
        closing(connect(tmp_path / "cache.db", CACHE)) as cache,
        attach_vault(cache, box.vault),
        closing(sqlite3.connect(box.vault.db_path, autocommit=True)) as writer,
    ):
        writer.execute("BEGIN IMMEDIATE")
        try:
            start = time.monotonic()
            result = index_vault(cache, box.vault)
            waited = time.monotonic() - start
        finally:
            writer.execute("ROLLBACK")
    assert waited < BUSY_TIMEOUT / 10
    assert (result.indexed, result.failed) == (3, [])


def test_a_batch_is_written_each_time_its_body_text_adds_up(box: Mailbox, tmp_path: Path) -> None:
    """A batch's bodies are written once it has read them, or before it reads on, each time
    their text reaches batch_text: so that a batch of long mail holds cache.db's write lock a
    little at a time, not for a second, while an opened message's indexing waits for it
    (#113)."""

    def written(source: BodyText) -> int:
        with closing(connect(tmp_path / "cache.db", CACHE)) as other:
            return other.execute(
                "SELECT count(*) FROM bodies WHERE source = ?", (int(source),)
            ).fetchone()[0]

    def noting(seen: list[int], source: BodyText) -> Callable[[bytes], Document]:
        def reader(raw: bytes) -> Document:
            seen.append(written(source))  # What was committed before this file was read.
            return read_document(raw)

        return reader

    whole: list[int] = []
    piecemeal: list[int] = []
    with attach_vault(box.cache, box.vault):
        first = index_vault(box.cache, box.vault, reader=noting(whole, BodyText.PLAIN))
        again = index_vault(
            box.cache,
            box.vault,
            source=BodyText.HTML,
            reader=noting(piecemeal, BodyText.HTML),
            batch_text=1,
        )
    assert (first.indexed, again.indexed) == (3, 3)
    assert whole == [0, 0, 0]
    assert piecemeal == [0, 1, 2]


@pytest.mark.parametrize("limits", [{"batch_size": 0}, {"batch_text": 0}])
def test_a_batch_reads_and_writes_something(box: Mailbox, limits: dict[str, int]) -> None:
    """A batch of no files, or one written each time it has read no text at all, is refused."""
    with attach_vault(box.cache, box.vault), pytest.raises(ValueError, match="at least one"):
        index_vault(box.cache, box.vault, **limits)  # type: ignore[arg-type]


# --- Messages built to break a reader ------------------------------------------------------------


def attached(depth: int) -> bytes:
    """Build a message whose attached message holds one, and so on, ``depth`` levels deep."""
    inner = b"Subject: core\r\nContent-Type: text/plain\r\n\r\ncore text\r\n"
    for _ in range(depth):
        inner = b"Subject: wrap\r\nContent-Type: message/rfc822\r\n\r\n" + inner
    return (
        b"From: Odd <odd@example.org>\r\nTo: jade@work.example\r\nSubject: nested deep\r\n"
        b"Message-ID: <nested@example.org>\r\nMIME-Version: 1.0\r\n" + inner
    )


def nested(depth: int) -> bytes:
    """Build a message whose multipart holds one, and so on, ``depth`` levels deep."""
    lines = ["Subject: nested deep", "Message-ID: <deep@example.com>", "MIME-Version: 1.0"]
    for level in range(depth):
        lines += [f'Content-Type: multipart/mixed; boundary="b{level}"', "", f"--b{level}"]
    lines += ["Content-Type: text/plain", "", "bottom text"]
    lines += [f"--b{level}--" for level in reversed(range(depth))]
    return ("\r\n".join(lines) + "\r\n").encode()


@pytest.mark.parametrize(
    "raw",
    [attached(1200), attached(5000), nested(1000), nested(3000)],
    ids=["attached-1200", "attached-5000", "multipart-1000", "multipart-3000"],
)
def test_a_message_too_deep_to_parse_gives_its_headers(raw: bytes) -> None:
    """Deeper than Python's parser can follow, a message still gives its top-level headers."""
    document = read_document(raw)
    assert document.subject == "nested deep"
    assert document.body == ""


def test_parts_deeper_than_the_index_reads_are_left_out() -> None:
    """Parsed, a message is read MAX_PART_DEPTH levels down, part by part, and no deeper."""
    assert read_document(nested(MAX_PART_DEPTH - 1)).body.strip() == "bottom text"
    assert read_document(nested(MAX_PART_DEPTH + 5)).body == ""
    deep = next(m for m in generate(AccountShape.IMAP, seed=3, size=60) if m.case == "deep-nesting")
    document = read_document(deep.raw)
    assert document.has_attachment
    assert "Here is the whole thread" in document.body
    assert "where the thread ends" not in document.body


def test_a_message_too_deep_to_parse_never_stops_a_search(box: Mailbox) -> None:
    """In the vault, as a real server would let one be archived, since the archive never
    parses mail, it is indexed by its headers, and every search goes on."""
    raw = attached(1200)
    uid = box.server.add_message("Archive", NO_TO, internal_date=DAY)  # Its stand-in, archived.
    box.sync()
    box.archive(folder="Archive")
    (path,) = (
        path
        for path in (box.vault.root / MAILDIR / "work" / "Archive" / "cur").iterdir()
        if b"nobody" in path.read_bytes()
    )
    path.chmod(0o644)
    path.write_bytes(raw)  # As the server sent it, with its records to match.
    with transaction(box.vault_db):
        box.vault_db.execute(
            "UPDATE messages SET sha256 = ?, size = ?, message_id = ?, identity = NULL "
            "WHERE file_name = ?",
            (hashlib.sha256(raw).hexdigest(), len(raw), "<nested@example.org>", path.name),
        )
    box.server.expunge("Archive", [uid])  # Only in the vault now.
    assert box.sync().swept

    assert subjects(box, "nested") == ["nested deep"]
    assert subjects(box, "zeppelin") == [NOTES]


# --- Dates, snapshots and short terms ------------------------------------------------------------


@pytest.mark.parametrize(
    "tz", [None, timezone(timedelta(hours=9)), timezone(timedelta(hours=-6)), UTC], ids=str
)
def test_days_at_the_edges_of_the_calendar_read(box: Mailbox, tz: timezone | None) -> None:
    """The first and the last day Python's dates hold work as bounds, in any time zone."""
    everything = subjects(box, "-zzzzqq", tz=tz)
    assert subjects(box, "after:0001-01-01", tz=tz) == everything
    assert subjects(box, "before:9999-12-31", tz=tz) == everything
    assert subjects(box, "before:0001-01-01", tz=tz) == []
    assert subjects(box, "after:9999-12-31", tz=tz) == []


#: The zones #374's probe ran in, set as the local one, west of UTC and east. Kiritimati's and
#: Pago Pago's offsets in year 1 are on the other side of it from theirs in 9999.
PROBE_ZONES = [
    "America/Chicago",
    "UTC",
    "Europe/Berlin",
    "Asia/Tokyo",
    "Pacific/Kiritimati",
    "Pacific/Pago_Pago",
]


@pytest.mark.parametrize("local_zone", PROBE_ZONES, indirect=True)
@pytest.mark.parametrize(
    "day", [date(1, 1, 1), date(1, 1, 2), date(9999, 12, 30), date(9999, 12, 31)], ids=str
)
def test_the_calendars_first_and_last_days_start_where_the_local_zone_starts_them(
    local_zone: str, day: date
) -> None:
    """In the local zone, as the app runs, 0001-01-01 and 9999-12-31 start at the zone's
    midnight, as zoneinfo has it, as the days beside them do (#374): ``astimezone()`` can't work
    their starts out, and they used to start at midnight UTC, wherever the zone was."""
    starts = datetime(day.year, day.month, day.day, tzinfo=ZoneInfo(local_zone))
    assert search_module._day_start(day, None) == int(starts.timestamp())


#: Havana's rules, as a POSIX TZ string no tzdata release changes: a gap skips midnight on the
#: second Sunday of March, 2026-03-08, and a fold repeats it on the first of November,
#: 2026-11-01.
MIDNIGHT_MOVES = "CST5CDT,M3.2.0/0,M11.1.0/1"


@pytest.mark.parametrize("local_zone", [MIDNIGHT_MOVES], indirect=True)
@pytest.mark.parametrize(
    ("day", "hours"),
    [
        (date(2026, 3, 7), 5),
        (date(2026, 3, 8), 5),  # Where the gap ends: midnight by the offset before it.
        (date(2026, 3, 9), 4),
        (date(2026, 10, 31), 4),
        (date(2026, 11, 1), 4),  # The first of the two midnights.
        (date(2026, 11, 2), 5),
    ],
    ids=str,
)
def test_a_day_whose_midnight_the_zone_skips_or_repeats_starts_as_astimezone_starts_it(
    local_zone: str, day: date, hours: int
) -> None:
    """Where the local zone's offset changes at midnight, the offsets ``_day_start()`` reads for
    0001-01-01 and 9999-12-31 give a day's start as ``astimezone()`` gives any other's (#374,
    PEP 495): after a gap that skips midnight, where the gap ends; in a fold that repeats it,
    at the first."""
    starts = int(datetime(day.year, day.month, day.day, hours, tzinfo=UTC).timestamp())
    assert search_module._day_start(day, None) == starts  # By astimezone().
    assert search_module._local_start(day) == starts


def test_one_search_reads_one_snapshot(
    box: Mailbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sync that commits while a search runs changes none of what that search shows: the
    message it marks gone still shows as it was, once; the next search shows it gone."""
    other = connect(tmp_path / "cache.db", CACHE)
    side = search_module._side

    def commit_between(
        cache: sqlite3.Connection, plan: object, which: str, *rest: object
    ) -> object:
        rows = side(cache, plan, which, *rest)  # type: ignore[arg-type]
        if which == "server":
            with transaction(other):
                other.execute("UPDATE server_messages SET present = 0 WHERE subject = ?", (NOTES,))
        return rows

    try:
        with attach_vault(box.cache, box.vault):
            index_vault(box.cache, box.vault)
            with monkeypatch.context() as patch:
                patch.setattr(search_module, "_side", commit_between)
                racing = search(box.cache, "zeppelin").hits
            after = search(box.cache, "zeppelin").hits
    finally:
        other.close()
    assert [(hit.kind, hit.state.glyph) for hit in racing] == [("server", "▣")]
    assert [(hit.kind, hit.state.glyph) for hit in after] == [("vault", "⊘")]


def test_a_decomposed_short_word_falls_back_to_like(box: Mailbox) -> None:
    """Two letters written with a combining accent are three code points, yet too short for
    the trigram index: they are matched with LIKE, composed."""
    decomposed = unicodedata.normalize("NFD", "né")
    assert len(decomposed) == 3
    assert subjects(box, decomposed) == subjects(box, "né") == [LUNCH_SUBJECT, MENU]


ONE_TO = crlf("Subject: solo\nFrom: a@example.com\nTo: b@example.com\nMessage-ID: <solo@x>\n\nx\n")
TWO_TO = crlf(
    "Subject: pair\nFrom: a@example.com\nTo: b@example.com, c@example.com\n"
    "Message-ID: <pair@x>\n\nx\n"
)
NO_TO = crlf("Subject: nobody\nFrom: a@example.com\nMessage-ID: <none@x>\n\nx\n")


def test_short_terms_never_match_the_lists_syntax(tmp_path: Path) -> None:
    """The cache keeps names and addresses as JSON lists, such as ["Ines",null]: a short term
    matches their values, never their brackets, commas, quotes, escapes or nulls."""
    box = Mailbox(tmp_path)
    try:
        for raw in (ONE_TO, TWO_TO, NO_TO):
            box.server.add_message("INBOX", raw, internal_date=DAY)
        box.sync()
        with transaction(box.cache):  # A name with a tab and one with a backslash, as stored.
            box.cache.execute(
                "UPDATE server_messages SET to_names = ? WHERE subject = 'solo'",
                (json.dumps(["Ra\tbo"]),),
            )
            box.cache.execute(
                "UPDATE server_messages SET to_names = ? WHERE subject = 'pair'",
                (json.dumps(["O\\Brien", None]),),
            )
        for query in ("[", "]", "[]", ",", "nu", "ul", "ll", "tb", "n\\"):
            assert subjects(box, query) == [], query
        assert subjects(box, "-[") == ["solo", "pair", "nobody"]
        assert subjects(box, "\\b") == ["pair"]  # O\Brien, case aside.
        assert subjects(box, "Br") == ["pair"]
        assert subjects(box, "bo") == ["solo", "nobody"]  # Ra<tab>bo, and the subject "nobody".
    finally:
        box.close()


def test_search_finds_the_same_without_its_indexes_by_date(box: Mailbox) -> None:
    """A database without the indexes search reads in date order, as a cache.db that this pull
    request's first build made is at its schema version, and without #127's index of the
    present rows with an attachment: searching is slower, never wrong."""
    queries = ("cafe", "-zzzzqq", "state:vault", "is:unread", "lu", "has:attachment")
    queries += ("has:attachment lu", "-has:attachment", "-has:attachment cafe")
    expected = {query: subjects(box, query) for query in queries}
    assert expected["has:attachment lu"] == [INVOICE_SUBJECT]
    with transaction(box.cache):
        box.cache.execute("DROP INDEX server_messages_present_by_date")
        box.cache.execute("DROP INDEX server_messages_present_with_attachment_by_date")
    with transaction(box.vault_db):
        box.vault_db.execute("DROP INDEX messages_by_date")
        box.vault_db.execute("DROP INDEX messages_undated")
    assert {query: subjects(box, query) for query in queries} == expected


def test_has_attachment_reads_the_rows_with_an_attachment_through_their_index(
    box: Mailbox,
) -> None:
    """With has:attachment, the server side reads its rows in date order, and finds the end of
    its window, through the index of the present rows with an attachment (#127), so a common
    word with it reads about as many rows as have an attachment, not every match of the word.
    Negated, or without it, a search reads them through the index of every present row."""

    def indexes(query: str) -> list[str]:
        plan = search_module._Plan(parse_query(query), None, UTC, backups=False)
        with attach_vault(box.cache, box.vault):
            plan.look_up(box.cache)
            try:
                return [
                    " ".join(
                        detail
                        for *_, detail in box.cache.execute(f"EXPLAIN QUERY PLAN {sql}", params)
                        if " USING " in detail and "server_messages_present" in detail
                    )
                    for sql, params in (
                        plan.statement("server", "walk", 50),
                        plan.edge("server", 500, None),
                    )
                ]
            finally:
                plan.forget(box.cache)

    with_attachment = "INDEX server_messages_present_with_attachment_by_date "
    every_row = "INDEX server_messages_present_by_date "
    for query in ("has:attachment", "has:attachment lunch", "is:unread has:attachment"):
        walk, edge = indexes(query)
        assert with_attachment in walk, query
        assert with_attachment in edge, query
    for query in ("-has:attachment", "-has:attachment lunch", "lunch"):
        walk, edge = indexes(query)
        assert every_row in walk, query
        assert every_row in edge, query


def test_a_query_sqlite_cant_take_is_refused() -> None:
    """A NUL, or a surrogate on its own, as invalid UTF-8 in argv decodes to, is a QueryError
    before anything is run."""
    with closing(sqlite3.connect(":memory:")) as nowhere:
        for text in ("ab" + chr(0) + "cd", chr(0xDCFF) * 3):
            with pytest.raises(QueryError):
                search(nowhere, text)


# --- Every way to read a side finds the same ------------------------------------------------------

#: Each way a side can be read, forced: by (_RARE, _WINDOW, _LEAD_COST). A window of 100 rows
#: holds a page of some queries' matches, and fewer dated rows than either side has.
WAYS = {
    "lead": (10**9, 500, 1),
    "walk": (0, 10**9, 1),
    "window, then walk": (0, 3, 10**9),
    "window, then lead": (0, 3, 0),
    "a window that holds a page": (0, 100, 1),
}

#: The UIDs whose header rows sync can't read, in every folder, so that they get minimal rows.
UNREADABLE = frozenset({2, 9, 16, 23, 30})


@pytest.mark.parametrize("shape", list(AccountShape), ids=str)
def test_every_way_to_read_a_side_finds_the_same(
    tmp_path: Path, shape: AccountShape, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Starting from the words' matches, reading in date order, a window of each followed by the
    other, and a window that holds a page: the same hits in the same order, page by page, over
    generated mail with only copies, unknowns and mail never archived. Each side has rows
    without an INTERNALDATE: minimal rows, on the server and archived from it, and vault rows
    dated by their cache rows, as a vault.db rebuilt from scratch has them until an archive
    fills them in."""
    box = Mailbox(tmp_path)

    def sync() -> bool:
        with box.server.connect() as session:  # The retries can't read them either.
            return sync_account(Unreadable(session, UNREADABLE), box.cache, ACCOUNT).swept

    try:
        box.server, _ = generated_server(shape, seed=13, size=160)
        assert sync()
        box.archive()
        rows = box.cache.execute(
            "SELECT f.name, s.uid FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE f.special_use IS NOT '\\Trash' ORDER BY s.id"
        ).fetchall()
        words = Counter(
            word.lower()
            for (subject,) in box.cache.execute("SELECT subject FROM server_messages")
            for word in (subject or "").split()
            if len(word) >= 4 and word.isalpha()
        )
        common = [word for word, _ in words.most_common(3)]
        for name, uid in rows[::4]:
            box.server.expunge(name, [uid])  # On Gmail, to Trash.
        for name, uid in rows[1::9]:
            box.add(name, crlf(f"Subject: later {uid}\nMessage-ID: <later{uid}@x>\n\nlater\n"))
        assert sync()
        trash = box.server.special_folder("\\Trash")
        with box.server.connect() as session:
            session.examine(trash)
            emptied = session.search_all_uids()[::2]
        box.server.expunge(trash, emptied)  # Deleted for good.
        assert sync()
        box.record_gone()
        with transaction(box.vault_db):  # As rebuilt from scratch: dated by their cache rows.
            box.vault_db.execute("UPDATE messages SET internal_date = NULL WHERE id % 5 = 0")
        queries = [
            *common,
            f"{common[0]} {common[1]}",
            f"-{common[0]}",
            f"{common[0]} is:unread",
            f"{common[1]} -state:server",
            "state:only",
            "state:vault",
            "-is:read",
            "re",
            f"{common[0]} state:only",
            f"{common[1]} state:only",
            f"{common[0][:3]} state:only",
            "has:attachment",  # Through the index of the rows with an attachment (#127).
            f"has:attachment {common[0][:3]}",
            "has:attachment -state:server",
            f"-has:attachment {common[1]}",
        ]

        def pages(query: str) -> list[list[tuple[str, int]]]:
            found = [search(box.cache, query, limit=6, offset=at).hits for at in (0, 6, 12)]
            found.append(search(box.cache, query, limit=10_000).hits)
            return [[(hit.kind, hit.id) for hit in hits] for hits in found]

        made: Counter[tuple[str, str, str]] = Counter()  # Statements: by side, how and bound.
        statement = search_module._Plan.statement

        def counted(plan: object, side: str, how: str, wanted: int, **options: object) -> object:
            bound = next((name for name in ("until", "after") if options.get(name)), "")
            made[side, how, bound] += 1
            return statement(plan, side, how, wanted, **options)

        monkeypatch.setattr(search_module._Plan, "statement", counted)
        with attach_vault(box.cache, box.vault):
            index_vault(box.cache, box.vault)
            found, reads = {}, {}
            for way, (rare, window, lead_cost) in WAYS.items():
                monkeypatch.setattr(search_module, "_RARE", rare)
                monkeypatch.setattr(search_module, "_WINDOW", window)
                monkeypatch.setattr(search_module, "_LEAD_COST", lead_cost)
                made.clear()
                found[way] = {query: pages(query) for query in queries}
                reads[way] = made.copy()
        reference = found.pop("lead")
        for way, results in found.items():
            assert results == reference, way
        found_nothing = [query for query in queries if not reference[query][-1]]
        assert set(found_nothing) <= {queries[3], queries[5], queries[6]}  # Words together.
        for side in ("server", "vault"):  # Each way is taken: a window then reads on, or not.
            assert reads["window, then walk"][side, "walk", "after"] > 0
            assert reads["window, then lead"][side, "lead", "after"] > 0
            held = reads["a window that holds a page"]
            past = held[side, "walk", "after"] + held[side, "lead", "after"]
            assert held[side, "walk", "until"] > past
        undated = {
            ("server", row_id)
            for (row_id,) in box.cache.execute(
                "SELECT id FROM server_messages WHERE present = 1 AND internal_date IS NULL"
            )
        } | {
            ("vault", row_id)
            for (row_id,) in box.vault_db.execute(
                "SELECT id FROM messages WHERE internal_date IS NULL"
            )
        }
        shown = {hit for query in queries for hit in reference[query][-1]}
        assert {kind for kind, _ in undated & shown} == {"server", "vault"}
    finally:
        box.close()


def test_a_row_without_a_date_never_ends_a_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server row whose headers sync couldn't read has no INTERNALDATE, and comes after every
    dated row, so a window counts dated rows only: with fewer than it holds, as here 7 of 12 for
    a window of 8, the side is read whole, rather than up to a row with no place in its order."""
    box = Mailbox(tmp_path)
    try:
        for n in range(12):
            box.server.add_message(
                "INBOX",
                crlf(f"Subject: about number {n}\nMessage-ID: <n{n}@x>\n\nOn number {n}.\n"),
                internal_date=DAY + timedelta(days=n),
            )
        with box.server.connect() as session:
            sync_account(Unreadable(session, frozenset({2, 4, 6, 8, 10})), box.cache, ACCOUNT)
        box.archive()  # So their bodies match.
        monkeypatch.setattr(search_module, "_RARE", 0)
        monkeypatch.setattr(search_module, "_WINDOW", 8)
        dated, undated = (11, 10, 8, 6, 4, 2, 0), (1, 3, 5, 7, 9)  # Each is UID n + 1.
        assert subjects(box, "about", limit=20) == [f"about number {n}" for n in dated + undated]
    finally:
        box.close()


# --- Mail linked to another place is found by its body (#78) ------------------------------------

#: A message without a Message-ID, one of whose words, "periwinkle", is in its body alone.
PAINT = crlf(
    "Date: Thu, 24 Sep 2026 10:48:00 +0200\n"
    "From: Ines Moreau <ines@example.com>\n"
    "To: Tobias Klein <tobias@example.org>\n"
    "Subject: Paint for the shed\n"
    "MIME-Version: 1.0\n"
    "Content-Type: text/plain; charset=utf-8\n"
    "\n"
    "The color is periwinkle.\n"
)


@pytest.mark.parametrize(
    "change",
    [
        "moved",
        "moved to Trash",
        "renumbered",
        "renumbered under new sizes",
        "renumbered under new sizes, with a Message-ID",
        "renumbered, then archived",
    ],
)
def test_linked_mail_is_found_by_a_word_only_its_body_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """An archived message leaves the place it was archived from: another client moves it, or the
    server renumbers its folder, reporting the sizes it did or new ones. A sweep links its new
    place to the vault copy by its bytes, or an archive of the folder finds them in the vault, so
    the message shows as its server row there, in your vault, and its vault copy doesn't show.
    That row reaches the copy's body through the link: a word only the body holds finds the
    message once, by every way of reading a side, and a search that leaves the word out
    doesn't find it."""
    box = Mailbox(tmp_path)
    try:
        raw = PAINT
        if "Message-ID" in change:
            raw = PAINT.replace(b"MIME-Version", b"Message-ID: <paint@example.com>\r\nMIME-Version")
        uid = box.add("INBOX", raw)
        box.sync()
        box.archive()
        folder = "INBOX"
        if change.startswith("moved"):
            folder = "Trash" if "Trash" in change else "Archive"
            box.server.expunge("INBOX", [uid])  # Another client's MOVE: a new UID in the folder.
            box.add(folder, raw)
        else:
            box.server.reset_uidvalidity("INBOX")
            if "new sizes" in change:
                report_other_sizes(monkeypatch)
        if change.endswith("archived"):
            assert box.sync().swept
            box.archive()  # Finds the bytes already in the vault, and journals them.
        else:
            assert box.sweep().copies == 1
        detail = "server copy in Trash" if folder == "Trash" else ""
        for way, (rare, window, lead_cost) in WAYS.items():
            monkeypatch.setattr(search_module, "_RARE", rare)
            monkeypatch.setattr(search_module, "_WINDOW", window)
            monkeypatch.setattr(search_module, "_LEAD_COST", lead_cost)
            assert box.hits("periwinkle") == [("server", folder, "▣", detail)], way
            assert box.hits("shed periwinkle") == [("server", folder, "▣", detail)], way
            assert box.hits("-periwinkle") == [], way
    finally:
        box.close()


#: PAINT with a swatch attached.
SWATCH = crlf(
    "Date: Thu, 24 Sep 2026 10:48:00 +0200\n"
    "From: Ines Moreau <ines@example.com>\n"
    "To: Tobias Klein <tobias@example.org>\n"
    "Subject: Paint for the shed\n"
    "MIME-Version: 1.0\n"
    'Content-Type: multipart/mixed; boundary="swatch"\n'
    "\n"
    "--swatch\n"
    "Content-Type: text/plain; charset=utf-8\n"
    "\n"
    "The color is periwinkle.\n"
    "--swatch\n"
    "Content-Type: image/png\n"
    'Content-Disposition: attachment; filename="swatch.png"\n'
    "Content-Transfer-Encoding: base64\n"
    "\n"
    "iVBORw0KGgo=\n"
    "--swatch--\n"
)


def test_linked_mail_whose_headers_sync_couldnt_read_shows_its_copys(tmp_path: Path) -> None:
    """Another client moves an archived message without a Message-ID, and sync can't read its
    headers where it is now, so its row holds no more than where it is and its size. Once a sweep
    links it, its copy's body stands in for them, as the row's own would: the hit shows its
    sender and subject, a term too short for the index finds it there, and so does
    has:attachment (#78)."""
    box = Mailbox(tmp_path)
    try:
        uid = box.add("INBOX", SWATCH)
        box.sync()
        box.archive()
        box.server.expunge("INBOX", [uid])
        moved = box.add("Archive", SWATCH)
        with box.server.connect() as session:
            assert sync_account(Unreadable(session, frozenset({moved})), box.cache, ACCOUNT).swept
            with attach_vault(box.cache, box.vault):
                assert link_by_bytes(session, box.cache, box.vault_db, ACCOUNT).copies == 1

        found = [("server", "Archive", "▣", "")]
        assert box.hits("periwinkle") == found
        assert box.hits("sh") == found  # In its subject: "shed".
        assert box.hits("has:attachment") == found
        with attach_vault(box.cache, box.vault):
            (hit,) = search(box.cache, "periwinkle").hits
        assert (hit.from_name, hit.subject) == ("Ines Moreau", "Paint for the shed")
    finally:
        box.close()


def test_a_copy_not_indexed_yet_has_an_attachment_as_its_cache_row_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Until its file is indexed, a vault copy has an attachment as its cache row says, as its
    words are found there. has:attachment tests a copy's body first (#127), and a copy without
    one passes that test: an only copy of the invoice is found before anything is indexed, by
    every way of reading a side, and the newsletter beside it isn't; -has:attachment finds the
    newsletter alone. Once both files are indexed, their bodies say the same."""
    box = Mailbox(tmp_path)
    try:
        uids = [box.add("INBOX", raw) for raw in (INVOICE, NEWSLETTER)]
        box.sync()
        box.archive()
        box.server.expunge("INBOX", uids)
        assert box.sync().swept
        box.record_gone()
        expected = {
            "has:attachment": [("vault", INVOICE_SUBJECT)],
            "has:attachment invoice": [("vault", INVOICE_SUBJECT)],
            "-has:attachment": [("vault", MENU)],
            "-has:attachment invoice": [],
        }

        def found() -> dict[str, list[tuple[str, str | None]]]:
            return {
                query: [(hit.kind, hit.subject) for hit in search(box.cache, query).hits]
                for query in expected
            }

        with attach_vault(box.cache, box.vault):
            assert box.cache.execute("SELECT count(*) FROM bodies").fetchone() == (0,)
            for way, (rare, window, lead_cost) in WAYS.items():
                monkeypatch.setattr(search_module, "_RARE", rare)
                monkeypatch.setattr(search_module, "_WINDOW", window)
                monkeypatch.setattr(search_module, "_LEAD_COST", lead_cost)
                assert found() == expected, way
            index_vault(box.cache, box.vault)
            assert box.cache.execute("SELECT count(*) FROM bodies").fetchone() == (2,)
            assert found() == expected
    finally:
        box.close()


# --- A retired account is searched through its vault copies alone (#116) -------------------------


@pytest.mark.parametrize("way", list(WAYS), ids=str)
def test_a_retired_accounts_hits_come_from_its_vault_copies_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """A retired account's hits are its vault copies, each once, in the state its folder shows,
    and none of its server rows: archived mail the server still has shows as its copy, in your
    vault, and mail never archived, which nothing can open, doesn't show at all. The same
    searches with no id retired find the server's rows instead. Every way of reading a side
    agrees (D7)."""
    rare, window, lead_cost = WAYS[way]
    monkeypatch.setattr(search_module, "_RARE", rare)
    monkeypatch.setattr(search_module, "_WINDOW", window)
    monkeypatch.setattr(search_module, "_LEAD_COST", lead_cost)
    box = Mailbox(tmp_path)
    try:
        box.add("INBOX", INVOICE)  # Archived, and still on the server.
        left = box.add("INBOX", PLAIN)  # Archived, then gone from the server.
        box.add("Archive", NEWSLETTER)  # Never archived: on the server only.
        assert box.sync().swept
        box.archive(folder="INBOX")
        box.server.expunge("INBOX", [left])
        assert box.sync().swept
        box.record_gone()

        def hits(query: str, **options: object) -> list[tuple[str, str, str, str]]:
            with attach_vault(box.cache, box.vault):
                index_vault(box.cache, box.vault)
                found = search(box.cache, query, **options).hits
            return [(hit.kind, hit.folder, hit.subject or "", hit.state.glyph) for hit in found]

        retired = [ACCOUNT]
        assert hits("invoice") == [("server", "INBOX", INVOICE_SUBJECT, "▣")]
        assert hits("invoice", retired=retired) == [("vault", "INBOX", INVOICE_SUBJECT, "▣")]
        assert hits("lunch") == [("vault", "INBOX", "Lunch on Friday?", "⊘")]
        assert hits("lunch", retired=retired) == [("vault", "INBOX", "Lunch on Friday?", "⊘")]
        assert hits("menu") == [("server", "Archive", MENU, "☁")]
        assert hits("menu", retired=retired) == []
        # Its server side isn't read at all, so state:server finds nothing of it.
        assert hits("state:server") == [("server", "Archive", MENU, "☁")]
        assert hits("state:server", retired=retired) == []
        assert hits("state:vault", retired=retired) == [("vault", "INBOX", INVOICE_SUBJECT, "▣")]
        assert hits("state:only", retired=retired) == [("vault", "INBOX", "Lunch on Friday?", "⊘")]
        # An account of its own, and one the config lists again, which is no longer retired.
        assert hits("invoice", account=ACCOUNT, retired=retired) == [
            ("vault", "INBOX", INVOICE_SUBJECT, "▣")
        ]
        assert hits("menu", account=ACCOUNT, retired=retired) == []
        assert hits("menu", retired=["other"]) == [("server", "Archive", MENU, "☁")]
    finally:
        box.close()


def test_a_copy_whose_two_bodies_disagree_shows_by_the_one_it_takes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A vault copy can match by two bodies: its key's, and one keyed by its bytes, which a copy
    of the same bytes without a key of its own was indexed under. Should they disagree on an
    attachment, as bodies two builds indexed could, has:attachment takes the body the copy takes
    for any query, by every way of reading a side: starting from the words' matches, it doesn't
    start from the bodies with an attachment alone while one keyed by bytes matches (#127)."""
    box = Mailbox(tmp_path)
    try:
        uid = box.add("INBOX", LUNCH)
        box.sync()
        box.archive()
        (sha256,) = box.vault_db.execute("SELECT sha256 FROM messages").fetchone()
        claims = replace(read_document(LUNCH), has_attachment=True)
        with attach_vault(box.cache, box.vault):
            # First, so that the body under the copy's own key, indexed next, comes after it.
            index_body(box.cache, ACCOUNT, BodyKey(sha256=sha256), claims)
            index_vault(box.cache, box.vault)
        bodies = box.cache.execute(
            "SELECT identity IS NOT NULL, has_attachment FROM bodies ORDER BY id"
        ).fetchall()
        assert bodies == [(0, 1), (1, 0)]
        box.server.expunge("INBOX", [uid])
        assert box.sync().swept
        box.record_gone()
        expected = {
            "has:attachment brisket": [],
            "-has:attachment brisket": [("vault", LUNCH_SUBJECT)],
            "brisket": [("vault", LUNCH_SUBJECT)],
        }
        with attach_vault(box.cache, box.vault):
            for way, (rare, window, lead_cost) in WAYS.items():
                monkeypatch.setattr(search_module, "_RARE", rare)
                monkeypatch.setattr(search_module, "_WINDOW", window)
                monkeypatch.setattr(search_module, "_LEAD_COST", lead_cost)
                found = {
                    query: [(hit.kind, hit.subject) for hit in search(box.cache, query).hits]
                    for query in expected
                }
                assert found == expected, way
    finally:
        box.close()


def test_a_retired_accounts_copy_is_found_by_its_cache_row_alone(tmp_path: Path) -> None:
    """A word only the header cache's row holds, as of a message whose bytes no indexing has
    read yet, still finds a retired account's copy, through the row it was archived from,
    present or not (D7)."""
    box = Mailbox(tmp_path)
    try:
        box.add("INBOX", INVOICE)
        assert box.sync().swept
        box.archive()
        with transaction(box.cache):  # As before its file is indexed, its headers alone known.
            box.cache.execute("UPDATE server_messages SET subject = 'periwinkle ledger'")
        with attach_vault(box.cache, box.vault):
            found = search(box.cache, "periwinkle", retired=[ACCOUNT]).hits
            (alone,) = found
            assert (alone.kind, alone.folder, alone.state.glyph) == ("vault", "INBOX", "▣")
            assert [hit.kind for hit in search(box.cache, "periwinkle").hits] == ["server"]
    finally:
        box.close()


def test_a_retired_gmail_accounts_state_filters_agree_with_what_its_hits_show(
    tmp_path: Path,
) -> None:
    """Every ``state:`` term lists exactly the copies whose shown state it names, for a retired
    account on Gmail, where an archive reads All Mail and leaves the mail there: such a copy is
    in your vault (▣) though the vault side gives it, so ``state:vault`` lists it and
    ``state:only`` doesn't; one the server has nowhere any more is only copy (⊘), the other way
    round. A copy is never server only (☁), on the server or not, and mail the account never
    archived doesn't show at all. The states are ``vault_row_states()``', which the list's rows
    carry too, so no term can disagree with the glyph beside a hit (#116)."""
    gmail = Mailbox(tmp_path, gmail=True)
    try:
        gmail.add("[Gmail]/All Mail", INVOICE, gm_msgid=101)
        left = gmail.add("[Gmail]/All Mail", LUNCH, gm_msgid=102)
        gmail.add("[Gmail]/All Mail", NEWSLETTER, gm_msgid=103)  # Never archived.
        assert gmail.sync().swept
        archived = [
            row_id
            for (row_id,) in gmail.cache.execute(
                "SELECT id FROM server_messages WHERE subject IN (?, ?)",
                (INVOICE_SUBJECT, LUNCH_SUBJECT),
            )
        ]
        assert len(archived) == 2
        gmail.archive(ids=archived)
        gmail.server.expunge("[Gmail]/All Mail", [left])  # Gmail's delete: to Trash.
        with gmail.server.connect() as session:
            session.examine("[Gmail]/Trash")
            (in_trash,) = session.search_all_uids()
        gmail.server.expunge("[Gmail]/Trash", [in_trash])  # Trash emptied: gone for good.
        assert gmail.sync().swept
        with attach_vault(gmail.cache, gmail.vault):
            index_vault(gmail.cache, gmail.vault)
            copies = [row for (row,) in gmail.cache.execute("SELECT id FROM vault.messages")]
            shown = vault_row_states(gmail.cache, copies)
            assert {state.glyph for state in shown.values()} == {"▣", "⊘"}  # One of each.

            def hits(query: str) -> set[tuple[str, str, int]]:
                return {
                    (hit.kind, hit.state.glyph, hit.id)
                    for hit in search(gmail.cache, query, retired=[ACCOUNT]).hits
                }

            every = {("vault", state.glyph, row) for row, state in shown.items()}
            assert hits("example") == every  # Its copies alone: the newsletter has none.
            for glyph, term in (("▣", "state:vault"), ("⊘", "state:only"), ("☁", "state:server")):
                wanted = {found for found in every if found[1] == glyph}
                assert hits(term) == wanted, term
                assert hits(f"example {term}") == wanted, term
    finally:
        gmail.close()
