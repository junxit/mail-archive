"""Linking archived mail by its bytes on a real server: Dovecot, in CI's integration job (#78).

The fake server's suite (``tests/core/test_state.py``) covers every path. This shows the link
after a sweep working over the read-only adapter, whose wire guard refuses any command that
could change the server: another client moves archived mail without a Message-ID to another
folder, and to Trash, and the sweep after it finds each by its bytes, without a flag changing.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mail_archive.core.db import CACHE, connect
from mail_archive.core.jobs import JobState, run_archive, start_archive
from mail_archive.core.links import link_by_bytes
from mail_archive.core.state import (
    Detail,
    MessageState,
    Place,
    attach_vault,
    record_server_gone,
    vault_row_states,
)
from mail_archive.core.sync import sync_account
from mail_archive.core.vault import Vault, open_vault
from tests.integration.harness import DovecotContractServer
from tests.messages import with_message_ids

pytestmark = pytest.mark.integration

ACCOUNT = "dovecot"
WHEN = datetime(2026, 11, 8, 9, 30, tzinfo=UTC)
FOLDERS = ("INBOX", "Archive", "Trash")


@pytest.fixture
def dovecot() -> Iterator[DovecotContractServer]:
    """A fresh user's mailbox on Dovecot, with an Archive folder.

    Yields:
        The server.
    """
    server = DovecotContractServer()
    try:
        server.create_folder("Archive")
        yield server
    finally:
        server.close()


@pytest.fixture
def cache(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """An empty header cache.

    Yields:
        Its connection.
    """
    with closing(connect(tmp_path / "cache.db", CACHE)) as connection:
        yield connection


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    """A new, empty vault.

    Returns:
        The vault.
    """
    return open_vault(tmp_path / "vault", create=True)


def peek_all(dovecot: DovecotContractServer) -> dict[tuple[str, int], tuple[bytes, frozenset[str]]]:
    """Fetch every message through a new read-only session, with BODY.PEEK[].

    Args:
        dovecot: The server.

    Returns:
        Each message's bytes and flags, by folder and UID.
    """
    found = {}
    with dovecot.connect() as session:
        for folder in FOLDERS:
            session.examine(folder)
            for raw in session.fetch_messages(session.search_all_uids()):
                found[(folder, raw.uid)] = (raw.data, raw.flags)
    return found


def test_mail_another_client_moved_is_linked_by_its_bytes_on_dovecot(
    dovecot: DovecotContractServer, cache: sqlite3.Connection, vault: Vault
) -> None:
    """Three archived messages without a Message-ID, of one size: another client moves one to
    Archive and one to Trash. The sweep after it fetches the three, since each could be either
    copy, and links each moved copy to the message that holds its bytes, through the read-only
    session: each shows in your vault, the one in Trash with "server copy in Trash". No flag
    changes, \\Seen included, and the next sweep fetches nothing."""
    raws = [with_message_ids(f"Without an id {number}") for number in range(3)]
    uids = [dovecot.append("INBOX", raw, internal_date=WHEN) for raw in raws]
    with closing(vault.open_db()) as vault_db:
        with dovecot.connect() as session:
            assert sync_account(session, cache, ACCOUNT).swept
        plan = start_archive(vault, vault_db, cache, ACCOUNT)
        with dovecot.connect() as session:
            assert run_archive(session, vault, vault_db, plan).state is JobState.DONE
        for raw, uid, target in zip(raws[:2], uids[:2], ("Archive", "Trash"), strict=True):
            dovecot.append(target, raw, internal_date=WHEN)  # Another client's MOVE.
            dovecot.expunge("INBOX", uid)
        before = peek_all(dovecot)

        with dovecot.connect() as session:
            assert sync_account(session, cache, ACCOUNT).swept
            with attach_vault(cache, vault):
                linked = link_by_bytes(session, cache, vault_db, ACCOUNT)
                assert record_server_gone(cache, vault_db, ACCOUNT).gone == 0
                rows = [row for (row,) in vault_db.execute("SELECT id FROM messages ORDER BY id")]
                states = vault_row_states(cache, rows)

        assert (linked.copies, linked.fetched, linked.skipped) == (2, 3, [])
        assert [states[row] for row in rows] == [
            MessageState(Place.IN_VAULT),
            MessageState(Place.IN_VAULT, Detail.SERVER_COPY_IN_TRASH),
            MessageState(Place.IN_VAULT),
        ]
        assert peek_all(dovecot) == before  # Not even \Seen changed.
        with dovecot.connect() as session:
            assert sync_account(session, cache, ACCOUNT).swept
            with attach_vault(cache, vault):
                assert link_by_bytes(session, cache, vault_db, ACCOUNT).fetched == 0
