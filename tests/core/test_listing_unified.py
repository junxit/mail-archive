"""Unified lists (#12): All Inboxes, each demo account's INBOX listed as one, newest first.

Every page is checked against the folders' own lists, merged in the list's order: a unified list
is a query across the folders, so each row is the row its folder lists, with its own state, and
says its account.
"""

import heapq
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from mail_archive.core.db import CACHE, CACHE_FILE
from mail_archive.core.db import connect as connect_database
from mail_archive.core.listing import (
    VAULT,
    Row,
    Scope,
    Size,
    Source,
    Unified,
    account_folders,
    header,
    last_page,
    page,
    retired_folders,
    size,
)
from mail_archive.core.state import attach_vault
from mail_archive.core.vault import open_vault, retire_account
from mail_archive.demo.mailbox import DemoMailbox
from tests.conftest import copy_demo

#: More rows than any demo folder lists.
EVERY = 10_000


@pytest.fixture(scope="module")
def cache(demo_mailbox: DemoMailbox) -> Iterator[sqlite3.Connection]:
    """The demo's header cache, with its vault.db attached.

    Yields:
        The connection.
    """
    path = demo_mailbox.backends.data_dir / CACHE_FILE
    with closing(connect_database(path, CACHE)) as connection:
        with attach_vault(connection, open_vault(demo_mailbox.vault_root)):
            yield connection


def inbox(cache: sqlite3.Connection, account: str) -> Source:
    """An account's INBOX, as the sidebar lists it."""
    found = [
        folder.source
        for folder in account_folders(cache, account)
        if folder.is_inbox and folder.source is not None
    ]
    assert len(found) == 1
    return found[0]


@pytest.fixture(scope="module")
def inboxes(cache: sqlite3.Connection) -> Unified:
    """All Inboxes: the Gmail-style account's INBOX, a view of All Mail, and the IMAP one's."""
    return Unified((inbox(cache, "personal"), inbox(cache, "work")))


def merged(cache: sqlite3.Connection, unified: Unified, scope: Scope, **options: bool) -> list[Row]:
    """The folders' own rows, each folder read whole, merged in the list's order."""
    lists = [page(cache, source, scope, limit=EVERY, **options) for source in unified.sources]
    return list(heapq.merge(*lists, key=lambda row: row.edge.key))


def forward(cache: sqlite3.Connection, unified: Unified, scope: Scope, limit: int) -> list[Row]:
    """Page through a unified list from its start, each page after the last one's end."""
    found: list[Row] = []
    edge = None
    while True:
        rows = page(cache, unified, scope, after=edge, limit=limit, conversations=True)
        found += rows
        if len(rows) < limit:
            return found
        edge = rows[-1].edge


def backward(cache: sqlite3.Connection, unified: Unified, scope: Scope, limit: int) -> list[Row]:
    """Page through a unified list from its end, each page before the last one's start."""
    rows = last_page(cache, unified, scope, limit=limit, conversations=True)
    found = list(rows)
    while len(rows) == limit:
        rows = page(cache, unified, scope, before=found[0].edge, limit=limit, conversations=True)
        found = rows + found
    return found


@pytest.mark.parametrize("scope", list(Scope))
@pytest.mark.parametrize("limit", [1, 7, 50])
def test_all_inboxes_merges_the_inboxes_in_date_order_with_each_rows_state(
    cache: sqlite3.Connection, inboxes: Unified, scope: Scope, limit: int
) -> None:
    """Paging forward or back reads every inbox's rows once, newest first across accounts, each
    row as its own folder lists it: its state, its conversation (#10) and its account."""
    wanted = merged(cache, inboxes, scope, conversations=True)
    assert {row.account for row in wanted} == {"personal", "work"}
    assert forward(cache, inboxes, scope, limit) == wanted
    assert backward(cache, inboxes, scope, limit) == wanted
    dates = [row.internal_date for row in wanted if row.internal_date is not None]
    assert dates == sorted(dates, reverse=True)


@pytest.mark.parametrize("scope", list(Scope))
@pytest.mark.parametrize("conversations", [False, True])
def test_a_jump_reads_what_paging_there_would(
    cache: sqlite3.Connection, inboxes: Unified, scope: Scope, conversations: bool
) -> None:
    """A page at an offset, which reads every folder's sides in one statement, reads the rows
    paging there would, and the size counts them."""
    wanted = merged(cache, inboxes, scope, conversations=conversations)
    known = size(cache, inboxes, scope, conversations=conversations)
    assert known == Size(len(wanted), sum(row.internal_date is not None for row in wanted))
    for offset in range(0, len(wanted) + 3, 9):
        rows = page(
            cache, inboxes, scope, offset=offset, size=known, limit=7, conversations=conversations
        )
        assert rows == wanted[offset : offset + 7], offset


def test_the_header_adds_up_the_inboxes(cache: sqlite3.Connection, inboxes: Unified) -> None:
    """All Inboxes' header counts the inboxes' mail together, as stale as the stalest."""
    each = [header(cache, source) for source in inboxes.sources]
    together = header(cache, inboxes)
    for name in ("messages", "in_vault", "backed_up", "only_copy", "unconfirmed"):
        assert getattr(together.counts, name) == sum(getattr(h.counts, name) for h in each)
    assert together.stale == any(h.stale for h in each)
    dates = [h.counts.as_of for h in each if h.counts.as_of is not None]
    assert together.counts.as_of == (min(dates) if dates else None)
    assert header(cache, Unified(())).counts.messages == 0


def test_a_retired_accounts_inbox_lists_its_copies_alone(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """With an account retired (D7), All Inboxes takes its INBOX as the vault holds it: its
    vault copies in All and Vault, its conversations once each, from those copies alone
    (#116), and nothing in Server; the other account's rows keep their conversations."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    retire_account(demo.vault_root, "work", host="imap.fennick.test", username="robin")
    path = demo.backends.data_dir / CACHE_FILE
    with closing(connect_database(path, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            ((_, folders),) = retired_folders(cache)
            retired = next(f.source for f in folders if f.is_inbox and f.source is not None)
            assert retired is not None and retired.retired
            unified = Unified((inbox(cache, "personal"), retired))
            for scope in Scope:
                rows = page(cache, unified, scope, limit=EVERY, conversations=True)
                assert rows == merged(cache, unified, scope, conversations=True)
                work = [row for row in rows if row.account == "work"]
                assert all(row.kind == VAULT for row in work)
                assert all(all(edge.kind == VAULT for edge in row.members) for row in work)
                if scope is Scope.SERVER:
                    assert work == []
                else:
                    assert len(work) == len(
                        page(cache, retired, Scope.VAULT, limit=EVERY, conversations=True)
                    )
            personal = page(cache, unified, Scope.ALL, limit=EVERY, conversations=True)
            assert any(row.members for row in personal if row.account == "personal")
            assert any(row.members for row in personal if row.account == "work")
