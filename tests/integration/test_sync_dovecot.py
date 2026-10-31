"""Sync against a real server: Dovecot, in CI's integration job.

The fake server's suite (``tests/core/test_sync.py``) covers every path. This shows the same
sync working over the read-only adapter on a real server: a generated mailbox of 2,000 messages,
in nested folders with non-ASCII names, then a flag change and an expunge by another client.
"""

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from mail_archive.core.db import CACHE, connect
from mail_archive.core.sync import sync_account
from mail_archive.demo.generator import AccountShape, account_spec, generate
from tests.integration.harness import DovecotContractServer

pytestmark = pytest.mark.integration

SIZE = 2_000
ACCOUNT = "dovecot"
# The folders a fresh test user already has (tests/integration/dovecot/mail.conf).
STANDARD = {"INBOX", "Drafts", "Junk", "Sent", "Trash"}


@pytest.fixture
def dovecot() -> Iterator[DovecotContractServer]:
    """A fresh user's mailbox on Dovecot.

    Yields:
        The server.
    """
    server = DovecotContractServer()
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def cache(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """An empty header cache.

    Yields:
        Its connection.
    """
    connection = connect(tmp_path / "cache.db", CACHE)
    yield connection
    connection.close()


def present(cache: sqlite3.Connection) -> dict[str, list[int]]:
    """List the UIDs present in each folder, by the cache.

    Args:
        cache: The cache.

    Returns:
        Each folder's UIDs, ascending.
    """
    found: dict[str, list[int]] = {}
    for name, uid in cache.execute(
        "SELECT f.name, m.uid FROM server_messages m JOIN folders f ON f.id = m.folder_id "
        "WHERE m.present = 1 ORDER BY f.name, m.uid"
    ):
        found.setdefault(name, []).append(uid)
    return found


def test_a_seeded_mailbox_syncs_and_follows_another_clients_changes(
    dovecot: DovecotContractServer, cache: sqlite3.Connection
) -> None:
    """2,000 messages sync; then a flag change and an expunge by another client both appear."""
    for folder in account_spec(AccountShape.IMAP).folders:
        name = folder.name.replace(".", "/")  # The generator's server uses ".", Dovecot "/".
        if name not in STANDARD:
            dovecot.create_folder(name)
    placed: dict[str, list[int]] = {}
    for message in generate(AccountShape.IMAP, seed=11, size=SIZE):
        name = message.folder.replace(".", "/")
        uid = dovecot.append(
            name, message.raw, flags=message.flags, internal_date=message.internal_date
        )
        placed.setdefault(name, []).append(uid)

    with dovecot.connect() as session:
        first = sync_account(session, cache, ACCOUNT)

    assert first.error is None
    assert not first.failed
    assert first.swept
    assert present(cache) == {name: sorted(uids) for name, uids in placed.items()}
    assert sum(len(uids) for uids in present(cache).values()) == SIZE
    assert "Clients/Café Rosière" in placed

    flagged, expunged = placed["INBOX"][:2]
    dovecot.set_flags("INBOX", flagged, ["\\Seen", "\\Flagged"])
    dovecot.expunge("INBOX", expunged)

    with dovecot.connect() as session:
        second = sync_account(session, cache, ACCOUNT)

    assert second.error is None
    assert second.swept
    (inbox,) = [folder for folder in second.folders if folder.folder == "INBOX"]
    assert (inbox.new, inbox.changed, inbox.removed) == (0, 1, 1)
    rows = dict(
        cache.execute(
            "SELECT m.uid, m.flags FROM server_messages m JOIN folders f ON f.id = m.folder_id "
            "WHERE f.name = 'INBOX' AND m.present = 1"
        ).fetchall()
    )
    assert json.loads(rows[flagged]) == ["\\Flagged", "\\Seen"]
    assert expunged not in rows
    assert len(rows) == len(placed["INBOX"]) - 1
    others = [folder for folder in second.folders if folder.folder != "INBOX"]
    assert all((folder.new, folder.changed, folder.removed) == (0, 0, 0) for folder in others)
