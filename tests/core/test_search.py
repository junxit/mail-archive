"""Search: the query language, the trigram index, and what a search shows.

The parser is tested on its own first: every operator, quoting, negation, and invalid input,
which gets a clear error. Then real mailboxes (``tests.core.test_state.Mailbox``) show what
each operator finds, that accents and parts of words match, and that nothing typed ever runs
as SQL or FTS5 syntax.
"""

import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from mail_archive.core import search as search_module
from mail_archive.core.db import transaction
from mail_archive.core.search import (
    MAX_BODY_TEXT,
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
    Query,
    QueryError,
    StateTerm,
    TextTerm,
    index_body,
    index_vault,
    parse_query,
    read_document,
    search,
    stale_bodies,
)
from mail_archive.core.state import attach_vault
from mail_archive.core.vault import MAILDIR
from mail_archive.demo.generator import BROKEN_CASES, AccountShape, generate
from tests.core.test_state import ACCOUNT, Mailbox
from tests.messages import INVOICE, NEWSLETTER, crlf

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
    ],
)
def test_each_operator(text: str, term: object) -> None:
    """Every operator of PLAN §4, with names and choices in any case, and quoted values."""
    assert terms(text) == (term,)


def test_every_operator_is_tested() -> None:
    """The operators are the ones above; #12 adds more."""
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
        ("--x", TextTerm(Field.ANY, "-x", negated=True)),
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
        ("state:archived", "it takes state:server, state:vault, state:only, state:backup", 0),
        ("has:pdf", 'has: can\'t be "pdf"; it takes has:attachment', 0),
        ("before:yesterday", "before: needs a day written YYYY-MM-DD, such as before:2026-0", 0),
        ("after:2026-02-30", 'not "2026-02-30"', 0),
        ("after:2026-1-5", 'not "2026-1-5"', 0),
        ("after:26-01-05", 'not "26-01-05"', 0),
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
    )
    invoice = read_document(INVOICE)
    assert invoice.has_attachment
    assert invoice.body == "Your invoice is attached."  # Not the HTML part (#8 adds it).
    assert read_document(NEWSLETTER).subject == MENU  # Folded, and encoded.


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
