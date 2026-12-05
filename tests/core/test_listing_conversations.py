"""The message list's conversations (#10): each conversation once in a folder, at its newest row,
with every message of it, across the account's folders, against the demo mailbox; and with a
new cache.db, by the vault copies' own files (#103). A search's hits gathered into the same
conversations, for ``mail-archive search`` (#158). A message archived from two folders, shown
in each by that folder's copy (#224).

Pages are checked against the folder's rows worked out the slow way, as the list's own tests
do (:func:`tests.core.test_listing.reference`), then grouped in Python by thread.
"""

import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import pytest

from mail_archive.core import listing
from mail_archive.core.conversations import update_indexed
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.listing import (
    SERVER,
    VAULT,
    Edge,
    Row,
    Scope,
    Size,
    Source,
    account_folders,
    conversation,
    conversation_rows,
    found,
    gathered,
    last_page,
    page,
    retired_folders,
    size,
)
from mail_archive.core.listing import rows as read_rows
from mail_archive.core.mime import read_document
from mail_archive.core.search import BodyKey, BodyText, Hit, index_vault, search
from mail_archive.core.state import Detail, Place, attach_vault, vault_row_states
from mail_archive.core.sync import sync_account
from mail_archive.core.vault import Vault, open_vault, retire_account
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.mailbox import DemoMailbox
from tests.archiving import archive
from tests.conftest import copy_demo
from tests.core.test_jobs import leave_gmail
from tests.core.test_listing import reference
from tests.core.test_removal import twin_of
from tests.messages import crlf


@pytest.fixture(scope="module")
def cache(demo_mailbox: DemoMailbox) -> Iterator[sqlite3.Connection]:
    """The demo's header cache, with its vault.db attached.

    Yields:
        The connection.
    """
    path = demo_mailbox.backends.data_dir / CACHE_FILE
    with closing(connect(path, CACHE)) as connection:
        with attach_vault(connection, open_vault(demo_mailbox.vault_root)):
            yield connection


@pytest.fixture(scope="module")
def sources(cache: sqlite3.Connection) -> list[Source]:
    """Every folder of both demo accounts that holds mail of its own."""
    return [
        folder.source
        for account in ("personal", "work")
        for folder in account_folders(cache, account)
        if folder.source is not None
    ]


def vault_thread(cache: sqlite3.Connection, vault_id: int) -> int | None:
    """A vault copy's thread, the slow way: a threaded server row of its message, by identity,
    else by provenance; else its own file's, through its row of bodies, by its key (#103)."""
    account, identity, folder, uidvalidity, uid, sha256 = cache.execute(
        "SELECT v.account, v.identity, vf.name, v.uidvalidity, v.uid, v.sha256 "
        "FROM vault.messages v JOIN vault.folders vf ON vf.id = v.folder_id WHERE v.id = ?",
        (vault_id,),
    ).fetchone()
    if identity is not None:
        found = cache.execute(
            "SELECT thread FROM server_messages WHERE account = ? AND identity = ? "
            "AND thread IS NOT NULL",
            (account, identity),
        ).fetchone()
        if found is not None:
            return found[0]
    found = cache.execute(
        "SELECT s.thread FROM server_messages s JOIN folders g ON g.id = s.folder_id "
        "WHERE g.account = ? AND g.name = ? AND s.uidvalidity = ? AND s.uid = ? "
        "AND s.thread IS NOT NULL",
        (account, folder, uidvalidity, uid),
    ).fetchone()
    if found is not None:
        return found[0]
    key = BodyKey.of(
        identity=identity, folder=folder, uidvalidity=uidvalidity, uid=uid, sha256=sha256
    )
    assert key is not None
    condition, params = key.condition("b")
    found = cache.execute(
        f"SELECT b.thread FROM bodies b WHERE b.account = ? AND {condition}",  # noqa: S608
        (account, *params),
    ).fetchone()
    return None if found is None else found[0]


def conversation_of(cache: sqlite3.Connection, edge: Edge) -> int | None:
    """A row's thread, the slow way."""
    if edge.kind == SERVER:
        (thread,) = cache.execute(
            "SELECT thread FROM server_messages WHERE id = ?", (edge.id,)
        ).fetchone()
        return thread
    return vault_thread(cache, edge.id)


def grouped(cache: sqlite3.Connection, source: Source, scope: Scope) -> list[Edge]:
    """Work out a folder's conversations the slow way: its rows in the list's order, the vault
    copies of a conversation with mail on the folder's server side left out in the All scope,
    then each conversation's first row."""
    rows = reference(cache, source, scope)
    threads = {edge: conversation_of(cache, edge) for edge in rows}
    on_server = {threads[edge] for edge in rows if edge.kind == SERVER}
    shown: list[Edge] = []
    seen: set[int] = set()
    for edge in rows:
        thread = threads[edge]
        if thread is None:
            shown.append(edge)
        elif scope is Scope.ALL and edge.kind == VAULT and thread in on_server:
            continue
        elif thread not in seen:
            seen.add(thread)
            shown.append(edge)
    return shown


def forward(cache: sqlite3.Connection, source: Source, scope: Scope, limit: int) -> list[Row]:
    """Page through a folder's conversations from the start."""
    found: list[Row] = []
    after = None
    while True:
        rows = page(cache, source, scope, after=after, limit=limit, conversations=True)
        found += rows
        if len(rows) < limit:
            return found
        after = rows[-1].edge


def backward(cache: sqlite3.Connection, source: Source, scope: Scope, limit: int) -> list[Row]:
    """Page through a folder's conversations from the end."""
    rows = last_page(cache, source, scope, limit=limit, conversations=True)
    found = list(rows)
    while len(rows) == limit:
        rows = page(cache, source, scope, before=found[0].edge, limit=limit, conversations=True)
        found = rows + found
    return found


def members_of(cache: sqlite3.Connection, thread: int) -> set[tuple[str, object]]:
    """A conversation's messages, the slow way: its present server rows, a message once, and the
    vault copies of its messages that state says the server has no present copy of."""
    found: set[tuple[str, object]] = set()
    rows = cache.execute(
        "SELECT id, identity, present FROM server_messages WHERE thread = ?", (thread,)
    ).fetchall()
    for row_id, identity, present in rows:
        if present:
            found.add(("message", identity if identity is not None else ("server", row_id)))
    copies = [
        vault_id
        for (vault_id,) in cache.execute(
            "SELECT id FROM vault.messages WHERE missing_since IS NULL"
        )
        if vault_thread(cache, vault_id) == thread
    ]
    states = vault_row_states(cache, copies)
    for vault_id in copies:
        state = states[vault_id]
        if state.place is Place.ONLY_COPY or state.detail is Detail.SERVER_COPY_UNKNOWN:
            (identity,) = cache.execute(
                "SELECT identity FROM vault.messages WHERE id = ?", (vault_id,)
            ).fetchone()
            found.add(("message", identity if identity is not None else ("vault", vault_id)))
    return found


def keys_of(cache: sqlite3.Connection, rows: list[Row]) -> set[tuple[str, object]]:
    """The messages some rows stand for, as :func:`members_of` names them."""
    found: set[tuple[str, object]] = set()
    for row in rows:
        if row.kind == SERVER:
            statement = "SELECT identity FROM server_messages WHERE id = ?"
        else:
            statement = "SELECT identity FROM vault.messages WHERE id = ?"
        (identity,) = cache.execute(statement, (row.id,)).fetchone()
        kind = "server" if row.kind == SERVER else "vault"
        found.add(("message", identity if identity is not None else (kind, row.id)))
    return found


@pytest.mark.parametrize("scope", list(Scope))
@pytest.mark.parametrize("limit", [1, 9, 50])
def test_a_folder_lists_each_conversation_once_at_its_newest_row(
    cache: sqlite3.Connection, sources: list[Source], scope: Scope, limit: int
) -> None:
    """Paging forward from the start, or back from the end, reads each folder's conversations
    once, each at its newest row there, in the list's order, for every folder and Gmail view,
    in every scope."""
    for source in sources:
        wanted = grouped(cache, source, scope)
        assert [row.edge for row in forward(cache, source, scope, limit)] == wanted, source
        assert [row.edge for row in backward(cache, source, scope, limit)] == wanted, source


@pytest.mark.parametrize("scope", list(Scope))
def test_a_page_of_conversations_at_an_offset_is_the_same_as_paging_there(
    cache: sqlite3.Connection, sources: list[Source], scope: Scope
) -> None:
    """A jump reads the conversations paging there would, and the size counts them."""
    for source in sources:
        wanted = grouped(cache, source, scope)
        known = size(cache, source, scope, conversations=True)
        assert known == Size(len(wanted), sum(edge.date is not None for edge in wanted))
        for offset in range(0, len(wanted) + 3, 6):
            rows = page(
                cache, source, scope, offset=offset, size=known, limit=7, conversations=True
            )
            assert [row.edge for row in rows] == wanted[offset : offset + 7], (source, offset)


def test_a_conversations_row_holds_every_message_of_it_and_the_thread_view_shows_them(
    cache: sqlite3.Connection, sources: list[Source]
) -> None:
    """A conversation's row counts its messages across the account's folders, Sent included,
    and its vault copies the server no longer has, each message once, whatever the scope; and
    the rows that the thread view and the expanded list show are exactly those messages."""
    spread = vaulted = 0
    for source in sources:
        for scope in Scope:
            for row in forward(cache, source, scope, 50):
                if row.thread is None:
                    assert row.messages == 1
                    continue
                shown = conversation_rows(cache, row.members)
                assert len(shown) == row.messages == len(members_of(cache, row.thread)), row
                assert keys_of(cache, shown) == members_of(cache, row.thread)
                assert [each.edge for each in shown] == list(row.members)
                assert all(each.place for each in shown)
                if row.messages > 1:  # Its row stands for every message of it.
                    assert set(row.keys) == {(each.kind, each.id) for each in shown}
                else:
                    assert row.keys == ((row.kind, row.id),)
                spread += len({each.place for each in shown}) > 1
                vaulted += any(each.kind == VAULT for each in shown)
    assert spread and vaulted  # Conversations across folders, and with mail only in the vault.


def test_a_rows_senders_are_its_conversations_each_once_oldest_first(
    cache: sqlite3.Connection, sources: list[Source]
) -> None:
    """The senders a conversation's row names are those of its messages, each once."""
    for source in sources:
        for row in forward(cache, source, Scope.ALL, 50):
            if row.messages < 2:
                continue
            shown = conversation_rows(cache, row.members)
            addresses = [each.from_address for each in shown if each.from_address]
            assert [address for _, address in row.senders if address] == list(
                dict.fromkeys(addresses)
            )


#: In a plan, a level that reads the vault rows ``v`` themselves; and one of the three lookups
#: by which VAULT_THREAD finds a copy's thread by its own file (own_thread()'s ``ob``), which
#: it makes each time it is worked out.
ROWS_READ = re.compile(r"(SEARCH|SCAN) v ")
OWN_FILE_LOOKUP = re.compile(r"(SEARCH|SCAN) ob ")


def plans(
    cache: sqlite3.Connection, read: Callable[[], object]
) -> list[tuple[str, dict[int, tuple[int, str]]]]:
    """Run a read of the list, and read the plan of each statement it ran.

    Returns:
        Each SELECT, with its plan: each node's parent and detail, by the node's id, which
        follows the order SQLite works the statement's parts out in.
    """
    statements: list[str] = []
    cache.set_trace_callback(statements.append)
    try:
        read()
    finally:
        cache.set_trace_callback(None)
    return [
        (
            statement,
            {
                node: (parent, detail)
                for node, parent, _, detail in cache.execute(f"EXPLAIN QUERY PLAN {statement}")
            },
        )
        for statement in statements
        if statement.lstrip().startswith("SELECT")  # Not BEGIN and COMMIT.
    ]


def thread_lookups(cache: sqlite3.Connection, read: Callable[[], object]) -> list[int]:
    """Run a read of the list, and find in each statement's plan where it works a vault row's
    thread out: each lookup by a copy's own file must be in a subquery of a level that reads the
    rows themselves, so that it runs once for each of them, not within a subquery that runs for
    a row as well (#160).

    Returns:
        How many such lookups each level makes, three each time it works the thread out.
    """
    found: list[int] = []
    for statement, plan in plans(cache, read):
        rows = {parent for parent, detail in plan.values() if ROWS_READ.match(detail)}
        levels: Counter[int] = Counter()
        for parent, detail in plan.values():
            if OWN_FILE_LOOKUP.match(detail):
                level = plan[parent][0]  # Where the subquery that holds the lookup runs.
                assert level in rows, (detail, statement)
                levels[level] += 1
        found += levels.values()
    return found


def test_the_lists_statements_work_a_vault_rows_thread_out_once_for_each_row(
    cache: sqlite3.Connection, sources: list[Source]
) -> None:
    """Every statement the list runs for a folder's conversations works a vault row's thread out
    once for each row it reads, however many places read it: the row's test that it leads its
    conversation, the test that its conversation has no row on the folder's server side, and
    its key, which the size counts (#160). A page, the last page, a jump and the size, in the
    scopes with a vault side, for every folder and Gmail view the vault has mail from."""
    for source in sources:
        if not source.vault_folders:
            continue
        for scope in (Scope.ALL, Scope.VAULT):
            known = size(cache, source, scope, conversations=True)
            reads = (
                partial(page, cache, source, scope, conversations=True),
                partial(last_page, cache, source, scope, conversations=True),
                partial(page, cache, source, scope, offset=1, size=known, conversations=True),
                partial(size, cache, source, scope, conversations=True),
            )
            for read in reads:
                found = thread_lookups(cache, read)
                assert found and set(found) == {3}, (source, scope, read)


#: In a plan, where a vault row's thread is worked out (VAULT_THREAD_TABLE's ``vt``); a scan of a
#: JSON list of labels, as a Gmail view tests a row's (_labeled()); and a subquery that runs for
#: each row of the level that holds it.
THREAD_WORKED_OUT = re.compile(r"SCAN vt ")
LABELS_READ = re.compile(r"SCAN json_each ")
FOR_EACH_ROW = re.compile(r"CORRELATED SCALAR SUBQUERY ")


def label_tests(cache: sqlite3.Connection, read: Callable[[], object]) -> list[bool]:
    """Run a read of the list, and find in each statement's plan how each level that works a
    vault row's thread out tests the row's label: with the row's own conditions, in a subquery
    of the level that reads the labels alone, listed before the thread; or as a join, which
    SQLite reads after the thread, so that a copy without the label has its thread worked out
    all the same, and the test that it leads its conversation (#230).

    Returns:
        For each such level that tests a label, whether it tests it before the thread, and
        never as a join.
    """
    found: list[bool] = []
    for _, plan in plans(cache, read):
        for node, (level, detail) in plan.items():
            if not THREAD_WORKED_OUT.match(detail):
                continue
            parts = [part for part, (parent, _) in plan.items() if parent == level]
            joined = [part for part in parts if LABELS_READ.match(plan[part][1])]
            alone = []
            for part in parts:
                within = [detail for parent, detail in plan.values() if parent == part]
                if FOR_EACH_ROW.match(plan[part][1]) and within:
                    if all(LABELS_READ.match(each) for each in within):
                        alone.append(part)
            if joined or alone:
                found.append(not joined and all(part < node for part in alone))
    return found


def labeled_views(sources: list[Source]) -> list[Source]:
    """The Gmail views of a label that the vault has mail from: INBOX, Sent, Important, the
    user's labels."""
    return [source for source in sources if source.label is not None and source.vault_folders]


def test_the_lists_statements_test_a_vault_rows_label_before_working_its_thread_out(
    cache: sqlite3.Connection, sources: list[Source]
) -> None:
    """On a Gmail view, every statement the list runs for its conversations tests a vault row's
    label with the row's own conditions, before it works the row's thread out, so that a copy
    without the label has neither its thread worked out nor the test that it leads its
    conversation (#230). A page, the last page, a jump and the size, in the scopes with a vault
    side, for every Gmail view of a label the vault has mail from."""
    views = labeled_views(sources)
    assert {source.label for source in views} >= {"\\Inbox", "Family"}
    for source in views:
        for scope in (Scope.ALL, Scope.VAULT):
            known = size(cache, source, scope, conversations=True)
            reads = (
                partial(page, cache, source, scope, conversations=True),
                partial(last_page, cache, source, scope, conversations=True),
                partial(page, cache, source, scope, offset=1, size=known, conversations=True),
                partial(size, cache, source, scope, conversations=True),
            )
            for read in reads:
                found = label_tests(cache, read)
                assert found and all(found), (source, scope, read)


def every_way(
    cache: sqlite3.Connection, source: Source, scope: Scope, *, conversations: bool
) -> list[object]:
    """Read what a folder lists in a scope every way the list reads it: its pages down from the
    first and up from the last, by keyset, its size, and the pages at offsets through it."""
    limit = 40
    found: list[object] = []
    rows = page(cache, source, scope, limit=limit, conversations=conversations)
    found.append(rows)
    while len(rows) == limit:
        edge = rows[-1].edge
        rows = page(cache, source, scope, after=edge, limit=limit, conversations=conversations)
        found.append(rows)
    rows = last_page(cache, source, scope, limit=limit, conversations=conversations)
    found.append(rows)
    while len(rows) == limit:
        edge = rows[0].edge
        rows = page(cache, source, scope, before=edge, limit=limit, conversations=conversations)
        found.append(rows)
    known = size(cache, source, scope, conversations=conversations)
    found.append(known)
    for offset in range(0, known.rows + 3, 31):
        found.append(
            page(
                cache,
                source,
                scope,
                offset=offset,
                size=known,
                limit=limit,
                conversations=conversations,
            )
        )
    return found


def test_a_gmail_view_lists_the_same_rows_with_its_label_tested_first(
    cache: sqlite3.Connection, sources: list[Source], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a vault row's label tested first (#230), every Gmail view of a label lists the same
    rows, in the same order, with the same states and conversations, as with the label tested as
    before, after the row's thread: every page down from the first and up from the last, the
    size, and the pages at offsets through it, in the scopes with a vault side, with
    conversations and without."""
    as_now = listing._labeled

    def as_before(column: str, *, first: bool = False) -> str:
        return as_now(column)  # An EXISTS, which SQLite makes a join of, read after the thread.

    for source in labeled_views(sources):
        for scope in (Scope.ALL, Scope.VAULT):
            for conversations in (True, False):
                now = every_way(cache, source, scope, conversations=conversations)
                with monkeypatch.context() as patched:
                    patched.setattr(listing, "_labeled", as_before)
                    before = every_way(cache, source, scope, conversations=conversations)
                assert now == before, (source, scope, conversations)


def note(name: str, *references: str, subject: str = "Plans for Friday") -> bytes:
    """A short message whose Message-ID is ``<name@example.com>``."""
    lines = [
        "Date: Mon, 21 Sep 2026 08:00:00 +0000",
        f"From: {name.title()} <{name}@example.com>",
        "To: Tobias Klein <tobias@example.org>",
        f"Subject: {subject}",
        f"Message-ID: <{name}@example.com>",
    ]
    if references:
        lines.append("References: " + " ".join(f"<{ref}@example.com>" for ref in references))
    lines += ["MIME-Version: 1.0", "Content-Type: text/plain; charset=utf-8", "", f"{name}.", ""]
    return crlf("\n".join(lines))


def test_a_reply_filed_in_sent_shows_in_its_conversation_in_inbox(tmp_path: Path) -> None:
    """INBOX lists a conversation once, and its row holds the reply filed in Sent, which the
    thread view shows with the folder it is in (#10)."""
    server = FakeImapServer()
    server.add_folder("Sent", special_use="\\Sent")
    when = datetime(2026, 9, 21, 8, 0, tzinfo=UTC)
    server.add_message("INBOX", note("dana"), internal_date=when)
    server.add_message("Sent", note("tobias", "dana"), internal_date=when + timedelta(hours=1))
    server.add_message("INBOX", note("priya", "dana", "tobias"), internal_date=when + timedelta(2))
    server.add_message("INBOX", note("sam", subject="Other"), internal_date=when + timedelta(1))
    with closing(connect(tmp_path / "cache.db", CACHE)) as cache:
        with server.connect() as session:
            assert sync_account(session, cache, "work").swept
        with attach_vault(cache, None):
            (inbox,) = [
                folder.source
                for folder in account_folders(cache, "work")
                if folder.name == "INBOX" and folder.source is not None
            ]
            rows = page(cache, inbox, Scope.ALL, conversations=True)
            assert [row.subject for row in rows] == ["Plans for Friday", "Other"]
            assert [row.messages for row in rows] == [3, 1]
            assert [address for _, address in rows[0].senders] == [
                "dana@example.com",
                "tobias@example.com",
                "priya@example.com",
            ]
            shown = conversation_rows(cache, rows[0].members)
            assert [(row.from_address, row.place) for row in shown] == [
                ("dana@example.com", "INBOX"),
                ("tobias@example.com", "Sent"),
                ("priya@example.com", "INBOX"),
            ]
            assert rows[0].thread is not None
            assert conversation(cache, rows[0].thread) == shown
            assert size(cache, inbox, Scope.ALL, conversations=True) == Size(2, 2)
            assert size(cache, inbox, Scope.ALL) == Size(3, 3)


@pytest.mark.parametrize("index_first", [True, False], ids=["indexed-first", "synced-first"])
def test_with_a_new_cache_db_archived_conversations_show_once_with_every_message(
    tmp_path: Path, index_first: bool
) -> None:
    """Conversations archived, then gone from the server, show once in each folder, with every
    message, once cache.db is new: their copies are threaded by their own files' headers, which
    indexing reads before the sync or after it; and a reply only in the vault is in the
    conversation of the mail still on the server. Every folder and scope agrees with the slow
    way, and the rows the thread view shows are each row's messages (#103)."""
    server = FakeImapServer()
    server.add_folder("Sent", special_use="\\Sent")
    when = datetime(2026, 9, 21, 8, 0, tzinfo=UTC)
    placed = {
        "dana": ("INBOX", note("dana"), when),
        "tobias": ("Sent", note("tobias", "dana"), when + timedelta(hours=1)),
        "priya": ("INBOX", note("priya", "dana", "tobias"), when + timedelta(2)),
        "sam": ("INBOX", note("sam", subject="Other"), when + timedelta(1)),
        "kim": ("INBOX", note("kim", subject="Lunch"), when + timedelta(3)),
        "lee": ("INBOX", note("lee", "kim", subject="Re: Lunch"), when + timedelta(4)),
    }
    uids = {
        name: server.add_message(folder, raw, internal_date=date)
        for name, (folder, raw, date) in placed.items()
    }
    vault = open_vault(tmp_path / "vault", create=True)
    path = tmp_path / CACHE_FILE
    with closing(connect(path, CACHE)) as cache, closing(vault.open_db()) as vault_db:
        with server.connect() as session:
            assert sync_account(session, cache, "work").swept
        done = archive(server, cache, vault, vault_db, "work")
        assert done is not None and done.total == len(placed)
    for name in ("dana", "tobias", "priya", "lee"):
        server.expunge(placed[name][0], [uids[name]])
    for each in tmp_path.glob(f"{CACHE_FILE}*"):
        each.unlink()  # Disposable (D8).

    with closing(connect(path, CACHE)) as cache:

        def index() -> None:
            with attach_vault(cache, vault):
                found = index_vault(cache, vault, source=BodyText.HTML, reader=read_document)
            assert found.indexed == len(placed)
            update_indexed(cache)  # As the TUI does once it has indexed.

        if index_first:
            index()
        with server.connect() as session:
            assert sync_account(session, cache, "work").swept
        if not index_first:
            index()
        with attach_vault(cache, vault):
            inbox, sent = (
                folder.source
                for name in ("INBOX", "Sent")
                for folder in account_folders(cache, "work")
                if folder.name == name and folder.source is not None
            )
            rows = page(cache, inbox, Scope.ALL, conversations=True)
            assert [(row.kind, row.subject, row.messages) for row in rows] == [
                (SERVER, "Lunch", 2),
                (VAULT, "Plans for Friday", 3),
                (SERVER, "Other", 1),
            ]
            lunch, plans = (conversation_rows(cache, row.members) for row in rows[:2])
            assert [(row.kind, row.from_address) for row in lunch] == [
                (SERVER, "kim@example.com"),
                (VAULT, "lee@example.com"),
            ]
            assert [(row.kind, row.from_address, row.place) for row in plans] == [
                (VAULT, "dana@example.com", "INBOX"),
                (VAULT, "tobias@example.com", "Sent"),
                (VAULT, "priya@example.com", "INBOX"),
            ]
            assert rows[1].thread is not None and conversation(cache, rows[1].thread) == plans
            assert size(cache, inbox, Scope.ALL, conversations=True) == Size(3, 3)
            (in_sent,) = page(cache, sent, Scope.ALL, conversations=True)
            assert (in_sent.thread, in_sent.messages) == (rows[1].thread, 3)
            for source in (inbox, sent):
                for scope in Scope:
                    wanted = grouped(cache, source, scope)
                    found = forward(cache, source, scope, 2)
                    assert [row.edge for row in found] == wanted
                    assert [row.edge for row in backward(cache, source, scope, 2)] == wanted
                    known = size(cache, source, scope, conversations=True)
                    assert known == Size(len(wanted), sum(edge.date is not None for edge in wanted))
                    for offset in range(len(wanted) + 1):  # Jumps, which read past the rest.
                        rows = page(
                            cache,
                            source,
                            scope,
                            offset=offset,
                            size=known,
                            limit=2,
                            conversations=True,
                        )
                        assert [row.edge for row in rows] == wanted[offset : offset + 2]
                    for row in found:
                        assert row.thread is not None
                        shown = conversation_rows(cache, row.members)
                        assert len(shown) == row.messages
                        assert keys_of(cache, shown) == members_of(cache, row.thread)


@pytest.mark.parametrize("index_first", [True, False], ids=["indexed-first", "synced-first"])
def test_on_gmail_with_a_new_cache_db_mail_only_in_the_vault_shows_in_gmails_conversations(
    tmp_path: Path, index_first: bool
) -> None:
    """On Gmail, mail archived, then gone from Gmail, shows in its conversation once cache.db is
    new, by the X-GM-THRID the vault kept for it, though no message names another in its
    References: a reply in the conversation of the mail still on Gmail, and a conversation that
    left Gmail whole as one, in INBOX, a view of All Mail. Every scope agrees with the slow way,
    and the rows the thread view shows are each row's messages (#157)."""
    server = FakeImapServer(gmail=True)
    when = datetime(2026, 9, 21, 8, 0, tzinfo=UTC)
    placed = {  # Each message's bytes, INTERNALDATE and X-GM-THRID.
        "dana": (note("dana"), when, 7),
        "tobias": (note("tobias", subject="Re: Plans for Friday"), when + timedelta(hours=1), 7),
        "priya": (note("priya", subject="Re: Plans for Friday"), when + timedelta(2), 7),
        "sam": (note("sam", subject="Other"), when + timedelta(1), 9),
        "kim": (note("kim", subject="Lunch"), when + timedelta(3), 11),
        "lee": (note("lee", subject="Re: Lunch"), when + timedelta(4), 11),
    }
    uids = {
        name: server.add_message(
            "[Gmail]/All Mail", raw, labels={"\\Inbox"}, internal_date=date, gm_thrid=thrid
        )
        for name, (raw, date, thrid) in placed.items()
    }
    vault = open_vault(tmp_path / "vault", create=True)
    path = tmp_path / CACHE_FILE
    with closing(connect(path, CACHE)) as cache, closing(vault.open_db()) as vault_db:
        with server.connect() as session:
            assert sync_account(session, cache, "work").swept
        done = archive(server, cache, vault, vault_db, "work")
        assert done is not None and done.total == len(placed)
    for name in ("dana", "tobias", "priya", "lee"):
        leave_gmail(server, uids[name])
    for each in tmp_path.glob(f"{CACHE_FILE}*"):
        each.unlink()  # Disposable (D8).

    with closing(connect(path, CACHE)) as cache:

        def index() -> None:
            with attach_vault(cache, vault):
                found = index_vault(cache, vault, source=BodyText.HTML, reader=read_document)
            assert found.indexed == len(placed)
            update_indexed(cache)  # As the TUI does once it has indexed.

        if index_first:
            index()
        with server.connect() as session:
            assert sync_account(session, cache, "work").swept
        if not index_first:
            index()
        with attach_vault(cache, vault):
            (inbox,) = [
                folder.source
                for folder in account_folders(cache, "work")
                if folder.name == "INBOX" and folder.source is not None
            ]
            rows = page(cache, inbox, Scope.ALL, conversations=True)
            assert [(row.kind, row.subject, row.messages) for row in rows] == [
                (SERVER, "Lunch", 2),
                (VAULT, "Re: Plans for Friday", 3),
                (SERVER, "Other", 1),
            ]
            lunch, plans = (conversation_rows(cache, row.members) for row in rows[:2])
            assert [(row.kind, row.from_address) for row in lunch] == [
                (SERVER, "kim@example.com"),
                (VAULT, "lee@example.com"),
            ]
            assert [(row.kind, row.from_address) for row in plans] == [
                (VAULT, "dana@example.com"),
                (VAULT, "tobias@example.com"),
                (VAULT, "priya@example.com"),
            ]
            assert rows[1].thread is not None and conversation(cache, rows[1].thread) == plans
            for scope in Scope:
                wanted = grouped(cache, inbox, scope)
                found = forward(cache, inbox, scope, 2)
                assert [row.edge for row in found] == wanted
                assert [row.edge for row in backward(cache, inbox, scope, 2)] == wanted
                for row in found:
                    assert row.thread is not None
                    shown = conversation_rows(cache, row.members)
                    assert len(shown) == row.messages
                    assert keys_of(cache, shown) == members_of(cache, row.thread)


# --- A search's hits gathered into their conversations (#158) ----------------------------------

#: Queries whose hits over the demo fall into conversations, some of several hits, some of whose
#: hits are vault copies the server no longer has: words, states, flags and attachments.
GATHERED = ("re", "the", "-is:read", "state:only", "state:vault", "has:attachment", "is:starred")


def edge_of(hit: Hit) -> Edge:
    """A hit's place, as the list names a row's."""
    return Edge(hit.internal_date, SERVER if hit.kind == "server" else VAULT, hit.id)


def listed(cache: sqlite3.Connection, sources: list[Source]) -> dict[int, Row]:
    """Every conversation the list shows in a folder's All scope, by its thread: a row of it."""
    found: dict[int, Row] = {}
    for source in sources:
        for row in forward(cache, source, Scope.ALL, 50):
            if row.thread is not None:
                found.setdefault(row.thread, row)
    return found


def test_a_searchs_hits_are_gathered_into_the_conversations_the_list_shows(
    cache: sqlite3.Connection, sources: list[Source]
) -> None:
    """Every hit is in the conversation of its thread, a vault copy's worked out the slow way:
    each conversation once, at its newest hit, with every hit of it in the search's order, and
    a hit without a thread on its own. No hit is added or left out. Each conversation counts the
    messages the list's row of it counts, the vault copies the server no longer has included,
    and names its senders as that row does; and its hits are messages the thread view shows
    (#158)."""
    shown = listed(cache, sources)
    many = vaulted = 0
    for query in GATHERED:
        hits = search(cache, query, limit=400).hits
        together = gathered(cache, hits)
        place = {edge_of(hit): number for number, hit in enumerate(hits)}
        flat = [place[edge_of(hit)] for each in together for hit in each.hits]
        assert sorted(flat) == list(range(len(hits))), query  # Each hit once.
        firsts = [place[edge_of(each.hits[0])] for each in together]
        assert firsts == sorted(firsts), query  # At its newest hit, in the search's order.
        threads = [each.thread for each in together if each.thread is not None]
        assert len(threads) == len(set(threads)), query  # Each conversation once.
        for each in together:
            edges = [edge_of(hit) for hit in each.hits]
            assert [place[edge] for edge in edges] == sorted(place[edge] for edge in edges)
            if each.thread is None:
                assert len(edges) == each.messages == 1 and not each.senders, query
                assert conversation_of(cache, edges[0]) is None, query
                continue
            assert {conversation_of(cache, edge) for edge in edges} == {each.thread}, query
            assert each.messages == len(members_of(cache, each.thread)), query
            row = shown[each.thread]
            assert (each.messages, each.senders) == (row.messages, row.senders), query
            assert keys_of(cache, read_rows(cache, edges)) <= members_of(cache, each.thread)
            many += len(edges) > 1
            vaulted += each.messages > 1 and any(edge.kind == VAULT for edge in edges)
    assert many and vaulted  # Conversations of several hits, and with hits only in the vault.


def test_gathering_works_a_vault_hits_thread_out_once_for_each_hit(
    cache: sqlite3.Connection,
) -> None:
    """Gathering reads a vault copy's thread as the list does, once for each hit, whatever
    reads it (#160): one rule for both, which another way of threading a copy changes in one
    place."""
    hits = search(cache, "-state:server", limit=400).hits
    assert any(hit.kind == "vault" for hit in hits)
    found = thread_lookups(cache, partial(gathered, cache, hits))
    assert found and set(found) == {3}


def test_folders_not_grouped_list_every_row_as_before(
    cache: sqlite3.Connection, sources: list[Source]
) -> None:
    """Without conversations, a page is what it was before #10: every row, with no thread."""
    for source in sources[:4]:
        rows = page(cache, source, Scope.ALL, limit=500)
        assert [row.edge for row in rows] == reference(cache, source, Scope.ALL)[:500]
        assert all(row.thread is None and not row.members for row in rows)


def test_the_tuis_search_gathers_its_hits_as_mail_archive_search_does(
    cache: sqlite3.Connection,
) -> None:
    """With conversations, found() shows a search's hits as gathered() gathers them, as the TUI's
    search lists them (#289): a conversation of more than one message with more than one hit is
    one row, at its newest hit, which stands for its hits alone, its keys, and holds the
    conversation's messages for the thread view, that hit among them, each message of it saying
    whether it is a hit; any other hit is its own row, as without. Each hit is one row's, once,
    and the counts are the hits' and the conversations'."""
    many = 0
    for query in GATHERED:
        flat = found(cache, query, limit=400)
        shown = found(cache, query, limit=400, conversations=True)
        together = gathered(cache, search(cache, query, limit=400).hits)
        assert (shown.places, shown.more) == (flat.places, flat.more), query
        assert (shown.matches, shown.conversations) == (len(flat.rows), len(together)), query
        alone = {(row.kind, row.id): row for row in flat.rows}
        rows = iter(shown.rows)
        for each in together:
            edges = tuple(edge_of(hit) for hit in each.hits)
            keys = tuple((edge.kind, edge.id) for edge in edges)
            if len(edges) < 2 or each.messages < 2:
                assert [next(rows) for _ in keys] == [alone[key] for key in keys], query
                continue
            row = next(rows)
            assert row == replace(
                alone[keys[0]],
                thread=each.thread,
                members=each.members,
                senders=each.senders,
                hits=edges,
            ), query
            assert row.keys == keys and row.messages == each.messages > 1, query
            messages = conversation_rows(cache, row.members, row.hits)
            held = [(message.kind, message.id) for message in messages]
            assert keys[0] in held, query  # The thread view opens at it.
            matched = [(message.kind, message.id) for message in messages if message.matches]
            assert set(matched) == set(keys) & set(held) and len(matched) == row.matching >= 1
            for message, key in zip(messages, held, strict=True):  # x and e: the hits alone.
                assert message.keys == ((key,) if message.matches else ()), query
            many += 1
        assert next(rows, None) is None, query
        assert sorted(key for row in shown.rows for key in row.keys) == sorted(alone), query
    assert many


def test_every_row_of_the_demo_is_threaded(cache: sqlite3.Connection) -> None:
    """The demo's sync threads all its mail, into conversations of up to many messages."""
    (unthreaded,) = cache.execute(
        "SELECT count(*) FROM server_messages WHERE thread IS NULL"
    ).fetchone()
    (longest,) = cache.execute(
        "SELECT max(n) FROM (SELECT count(*) AS n FROM server_messages GROUP BY thread)"
    ).fetchone()
    assert unthreaded == 0
    assert longest >= 5


# --- A retired account's conversations are its vault copies alone (#116) -------------------------


def retired_grouped(cache: sqlite3.Connection, source: Source) -> list[Edge]:
    """Work out a retired folder's conversations the slow way: its vault copies in the list's
    order, which All and Vault both list, then each conversation's first copy.

    Returns:
        Their places.
    """
    shown: list[Edge] = []
    seen: set[int] = set()
    for edge in reference(cache, source, Scope.VAULT):
        thread = vault_thread(cache, edge.id)
        if thread is None:
            shown.append(edge)
        elif thread not in seen:
            seen.add(thread)
            shown.append(edge)
    return shown


def retired_members_of(
    cache: sqlite3.Connection, account: str, thread: int
) -> set[tuple[str, object]]:
    """A retired conversation's messages, the slow way: every vault copy of the account whose
    thread is this one, a message once, and no server row at all."""
    found: set[tuple[str, object]] = set()
    for vault_id, identity in cache.execute(
        "SELECT id, identity FROM vault.messages WHERE account = ? AND missing_since IS NULL",
        (account,),
    ).fetchall():
        if vault_thread(cache, vault_id) == thread:
            found.add(("message", identity if identity is not None else ("vault", vault_id)))
    return found


def retired_sources(cache: sqlite3.Connection) -> list[Source]:
    """Every folder the vault holds a retired account's mail from."""
    found = [
        folder.source
        for _, folders in retired_folders(cache)
        for folder in folders
        if folder.source is not None
    ]
    assert found and all(source.retired for source in found)
    return found


@pytest.mark.parametrize("limit", [1, 7, 50])
def test_a_retired_accounts_folders_list_each_conversation_once_from_its_copies(
    demo_mailbox: DemoMailbox, tmp_path: Path, limit: int
) -> None:
    """A retired account's folder lists each conversation once, at its newest copy there, in
    All as in Vault, paging forward or back; its row's count is the conversation's copies
    across the account's folders, and the thread view shows exactly those, never a server row,
    even where the header cache still has a present row of the message (D7)."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    retire_account(demo.vault_root, "work", host="imap.fennick.test", username="robin")
    path = demo.backends.data_dir / CACHE_FILE
    with closing(connect(path, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            spread = many = 0
            for source in retired_sources(cache):
                wanted = retired_grouped(cache, source)
                for scope in (Scope.ALL, Scope.VAULT):
                    rows = forward(cache, source, scope, limit)
                    assert [row.edge for row in rows] == wanted, (source, scope)
                    assert [row.edge for row in backward(cache, source, scope, limit)] == wanted
                    assert size(cache, source, scope, conversations=True).rows == len(wanted)
                for row in forward(cache, source, Scope.ALL, limit):
                    assert row.kind == VAULT
                    if row.thread is None:
                        assert row.messages == 1
                        continue
                    shown = conversation_rows(cache, row.members)
                    assert all(each.kind == VAULT for each in shown), row
                    held = retired_members_of(cache, "work", row.thread)
                    assert len(shown) == row.messages == len(held), row
                    assert keys_of(cache, shown) == held
                    assert [each.edge for each in shown] == list(row.members)
                    spread += len({each.place for each in shown}) > 1
                    many += row.messages > 1
            assert spread and many  # Conversations of several copies, across its folders.


def test_with_a_new_cache_db_a_retired_accounts_copies_thread_by_their_own_files(
    tmp_path: Path,
) -> None:
    """With a new ``cache.db``, which has no row of a retired account's mail at all, its copies
    are threaded by their own files as soon as indexing has read them: no sweep of it will ever
    come, so they wait for none (#103, #116). Its folders then list each conversation once,
    with every copy of it; without the id retired, each copy is a conversation of its own."""
    server = FakeImapServer()
    server.add_folder("Sent", special_use="\\Sent")
    when = datetime(2026, 9, 21, 8, 0, tzinfo=UTC)
    placed = {
        "dana": ("INBOX", note("dana"), when),
        "tobias": ("Sent", note("tobias", "dana"), when + timedelta(hours=1)),
        "priya": ("INBOX", note("priya", "dana", "tobias"), when + timedelta(2)),
        "sam": ("INBOX", note("sam", subject="Other"), when + timedelta(1)),
    }
    for folder, raw, date in placed.values():
        server.add_message(folder, raw, internal_date=date)
    vault = open_vault(tmp_path / "vault", create=True)
    path = tmp_path / CACHE_FILE
    with closing(connect(path, CACHE)) as cache, closing(vault.open_db()) as vault_db:
        with server.connect() as session:
            assert sync_account(session, cache, "work").swept
        done = archive(server, cache, vault, vault_db, "work")
        assert done is not None and done.total == len(placed)
    retire_account(vault.root, "work", host="imap.example", username="tobias")
    for each in tmp_path.glob(f"{CACHE_FILE}*"):
        each.unlink()  # Disposable (D8); nothing syncs a retired account to fill it again.

    with closing(connect(path, CACHE)) as cache:
        with attach_vault(cache, vault):
            found = index_vault(cache, vault, source=BodyText.HTML, reader=read_document)
            assert found.indexed == len(placed)
        # Without the id retired, its copies wait for a complete sweep that never comes.
        assert update_indexed(cache).copies == 0
        with attach_vault(cache, vault):
            alone = page(cache, retired_sources(cache)[0], Scope.ALL, conversations=True)
            assert [row.messages for row in alone] == [1, 1, 1]
        assert update_indexed(cache, retired=["work"]).copies == len(placed)
        with attach_vault(cache, vault):
            sources = retired_sources(cache)
            inbox, sent = (
                next(source for source in sources if source.name == name)
                for name in ("INBOX", "Sent")
            )
            rows = page(cache, inbox, Scope.ALL, conversations=True)
            assert [(row.kind, row.subject, row.messages) for row in rows] == [
                (VAULT, "Plans for Friday", 3),
                (VAULT, "Other", 1),
            ]
            plans = conversation_rows(cache, rows[0].members)
            assert [(row.kind, row.from_address, row.place) for row in plans] == [
                (VAULT, "dana@example.com", "INBOX"),
                (VAULT, "tobias@example.com", "Sent"),
                (VAULT, "priya@example.com", "INBOX"),
            ]
            assert rows[0].thread is not None
            assert conversation(cache, rows[0].thread, retired=True) == plans
            assert size(cache, inbox, Scope.ALL, conversations=True) == Size(2, 2)
            assert size(cache, inbox, Scope.ALL) == Size(3, 3)
            (in_sent,) = page(cache, sent, Scope.ALL, conversations=True)
            assert (in_sent.thread, in_sent.messages) == (rows[0].thread, 3)
            for source in sources:
                wanted = retired_grouped(cache, source)
                for scope in (Scope.ALL, Scope.VAULT):
                    assert [row.edge for row in forward(cache, source, scope, 2)] == wanted


def test_a_retired_accounts_hits_are_gathered_from_its_copies_alone(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """A retired account's hits, its vault copies alone, are gathered into its conversations as
    its folders list them: each counts the conversation's copies across the account's folders,
    never a server row, as the list's row of it does (D7, #116, #158)."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    retire_account(demo.vault_root, "work", host="imap.fennick.test", username="robin")
    path = demo.backends.data_dir / CACHE_FILE
    with closing(connect(path, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            shown = listed(cache, retired_sources(cache))
            many = 0
            for query in GATHERED:
                hits = search(cache, query, retired=["work"], limit=400).hits
                for each in gathered(cache, hits, retired=["work"]):
                    if each.hits[0].account != "work" or each.thread is None:
                        continue
                    assert all(hit.kind == "vault" for hit in each.hits), query
                    held = retired_members_of(cache, "work", each.thread)
                    assert each.messages == len(held) == shown[each.thread].messages, query
                    assert each.senders == shown[each.thread].senders, query
                    many += each.messages > 1
            assert many


# --- A message archived from two folders shows the folder's own copy (#224) --------------------


def archived_twice(tmp_path: Path) -> tuple[FakeImapServer, Vault, dict[str, int], tuple[int, int]]:
    """Archive a conversation, Dana's message in INBOX, Tobias's reply in Sent and Priya's reply
    to both in INBOX; then give Dana's copy a twin in Sent, as a vault from before #90 may hold a
    message archived from two folders. The twin's row id is the higher.

    Returns:
        The server; the vault; each message's UID, by its sender's name; and Dana's two copies,
        INBOX's then Sent's.
    """
    server = FakeImapServer()
    server.add_folder("Sent", special_use="\\Sent")
    when = datetime(2026, 9, 21, 8, 0, tzinfo=UTC)
    placed = {
        "dana": ("INBOX", note("dana"), when),
        "tobias": ("Sent", note("tobias", "dana"), when + timedelta(hours=1)),
        "priya": ("INBOX", note("priya", "dana", "tobias"), when + timedelta(2)),
    }
    uids = {
        name: server.add_message(folder, raw, internal_date=date)
        for name, (folder, raw, date) in placed.items()
    }
    vault = open_vault(tmp_path / "vault", create=True)
    with closing(connect(tmp_path / CACHE_FILE, CACHE)) as cache, closing(vault.open_db()) as db:
        with server.connect() as session:
            assert sync_account(session, cache, "work").swept
        done = archive(server, cache, vault, db, "work")
        assert done is not None and done.total == len(placed)
        (dana,) = db.execute(
            "SELECT id FROM messages WHERE message_id = '<dana@example.com>'"
        ).fetchone()
    twin, _ = twin_of(vault, dana, "Sent")
    assert twin > dana
    return server, vault, uids, (dana, twin)


def test_a_retired_folder_shows_its_own_copy_of_a_message_archived_from_two_folders(
    tmp_path: Path,
) -> None:
    """Where a retired account's vault holds a message twice, archived from two folders, a
    conversation in either folder shows that folder's copy of it, in the row's messages and so
    in the thread view, with its folder, as a server row in the list's own folder stands for
    its message; not the copy with the lower row id. Each message is still there once (#224).
    With a new cache.db, whose threads come from the copies' own files (#116)."""
    _, vault, _, (dana, twin) = archived_twice(tmp_path)
    retire_account(vault.root, "work", host="imap.example", username="tobias")
    for each in tmp_path.glob(f"{CACHE_FILE}*"):
        each.unlink()  # Disposable (D8); nothing syncs a retired account to fill it again.

    with closing(connect(tmp_path / CACHE_FILE, CACHE)) as cache:
        with attach_vault(cache, vault):
            index_vault(cache, vault, source=BodyText.HTML, reader=read_document)
        assert update_indexed(cache, retired=["work"]).copies == 3
        with attach_vault(cache, vault):
            for source in retired_sources(cache):
                copy = {"INBOX": dana, "Sent": twin}[source.name]
                for scope in (Scope.ALL, Scope.VAULT):
                    (row,) = page(cache, source, scope, conversations=True)
                    shown = conversation_rows(cache, row.members)
                    assert [(each.kind, each.from_address, each.place) for each in shown] == [
                        (VAULT, "dana@example.com", source.name),
                        (VAULT, "tobias@example.com", "Sent"),
                        (VAULT, "priya@example.com", "INBOX"),
                    ], (source.name, scope)
                    assert shown[0].id == copy and row.messages == 3
                    assert row.thread is not None
                    folders = source.vault_folders
                    found = conversation(cache, row.thread, vault_folders=folders, retired=True)
                    assert found == shown


def test_a_listed_folders_vault_scope_shows_its_own_copy_of_a_message_archived_twice(
    tmp_path: Path,
) -> None:
    """The same in a listed account's folders, where a message the server no longer has is in
    its conversations by a vault copy: in the Vault scope, and in All, each folder's copy of it
    stands for it there, beside the server's rows of the others (#224). The vault is indexed,
    as the TUI does as it starts, so that the twin, which no row of its folder holds, has a
    sender to show."""
    server, vault, uids, (dana, twin) = archived_twice(tmp_path)
    server.expunge("INBOX", [uids["dana"]])  # Now only in the vault.

    with closing(connect(tmp_path / CACHE_FILE, CACHE)) as cache:
        with server.connect() as session:
            assert sync_account(session, cache, "work").swept
        with attach_vault(cache, vault):
            index_vault(cache, vault, source=BodyText.HTML, reader=read_document)
            sources = {
                folder.name: folder.source
                for folder in account_folders(cache, "work")
                if folder.source is not None
            }
            for name, copy in (("INBOX", dana), ("Sent", twin)):
                for scope in (Scope.VAULT, Scope.ALL):
                    (row,) = page(cache, sources[name], scope, conversations=True)
                    shown = conversation_rows(cache, row.members)
                    assert [(each.kind, each.from_address, each.place) for each in shown] == [
                        (VAULT, "dana@example.com", name),
                        (SERVER, "tobias@example.com", "Sent"),
                        (SERVER, "priya@example.com", "INBOX"),
                    ], (name, scope)
                    assert shown[0].id == copy and row.messages == 3


def test_a_searchs_conversation_shows_the_copy_of_a_message_it_found(tmp_path: Path) -> None:
    """Where the vault holds Dana's message twice, archived from INBOX and from Sent, and the
    server no longer has it, a search of Sent finds the copy archived from there and Tobias's
    reply: one row, at the reply, standing for those two hits alone, whose conversation holds
    Sent's copy of Dana's message, not the copy with the lower row id, so that the thread view
    shows both hits as matches, and Priya's reply as not one (#289). INBOX's conversation keeps
    INBOX's own copy (#224)."""
    server, vault, uids, (dana, twin) = archived_twice(tmp_path)
    server.expunge("INBOX", [uids["dana"]])  # Now only in the vault.

    with closing(connect(tmp_path / CACHE_FILE, CACHE)) as cache:
        with server.connect() as session:
            assert sync_account(session, cache, "work").swept
        with attach_vault(cache, vault):
            index_vault(cache, vault, source=BodyText.HTML, reader=read_document)
            (reply,) = cache.execute(
                "SELECT id FROM server_messages WHERE message_id = '<tobias@example.com>'"
            ).fetchone()
            shown = found(cache, "in:sent", conversations=True)
            assert (shown.matches, shown.conversations) == (2, 1)
            (row,) = shown.rows
            assert (row.kind, row.id, row.messages, row.matching) == (SERVER, reply, 3, 2)
            assert row.keys == ((SERVER, reply), (VAULT, twin))
            messages = conversation_rows(cache, row.members, row.hits)
            assert [
                (each.kind, each.id, each.from_address, each.place, each.matches)
                for each in messages
            ] == [
                (VAULT, twin, "dana@example.com", "Sent", True),
                (SERVER, reply, "tobias@example.com", "Sent", True),
                (SERVER, messages[2].id, "priya@example.com", "INBOX", False),
            ]
            assert [each.keys for each in messages] == [((VAULT, twin),), ((SERVER, reply),), ()]
            inbox = next(
                folder.source
                for folder in account_folders(cache, "work")
                if folder.name == "INBOX" and folder.source is not None
            )
            (listed,) = page(cache, inbox, Scope.ALL, conversations=True)
            assert listed.members[0] == Edge(listed.members[0].date, VAULT, dana)
            assert not listed.hits and listed.keys == tuple(
                (edge.kind, edge.id) for edge in listed.members
            )
