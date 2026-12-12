"""Archive & delete on Dovecot (#14; PLAN §7, Phase 3's second exit criterion).

10,000 messages are archived, verified and moved to Trash through the real adapter, then
``doctor`` passes; a smaller run expunges instead. Every line the writable session sends is
intercepted on its way to the socket, so a plain ``EXPUNGE`` would show (D9, invariant 2).
"""

import hashlib
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mail_archive.core.clearing import Remover, trash_folder
from mail_archive.core.db import CACHE, connect
from mail_archive.core.imap_adapter import WritableImapSession
from mail_archive.core.jobs import (
    EXPUNGE,
    TRASH,
    DeleteResult,
    JobState,
    run_archive_delete,
    start_archive_delete,
)
from mail_archive.core.sync import sync_account
from mail_archive.core.vault import MAILDIR, Vault, doctor, open_vault
from tests.integration.harness import HOST, IMAPS_PORT, DovecotContractServer
from tests.messages import note

pytestmark = pytest.mark.integration

ACCOUNT = "dovecot"
WHEN = datetime(2025, 5, 4, 3, 2, tzinfo=UTC)

#: Phase 3's exit criterion: archive & delete 10,000 messages on Dovecot.
SIZE = 10_000

#: A command line that is a plain EXPUNGE: a tag, then EXPUNGE and nothing else.
PLAIN_EXPUNGE = re.compile(rb"^[^ ]+ EXPUNGE\r\n", re.MULTILINE)


@pytest.fixture
def dovecot() -> Iterator[DovecotContractServer]:
    """A fresh user's mailbox on Dovecot."""
    server = DovecotContractServer()
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def cache(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """An empty header cache."""
    with closing(connect(tmp_path / "cache.db", CACHE)) as connection:
        yield connection


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    """A new, empty vault."""
    return open_vault(tmp_path / "vault", create=True)


def deliver(dovecot: DovecotContractServer, count: int) -> dict[int, bytes]:
    """Put notes in INBOX.

    Returns:
        Each one's bytes, by UID.
    """
    delivered: dict[int, bytes] = {}
    for start in range(0, count, 500):  # A MULTIAPPEND each, not 10,000 round trips.
        raws = [note(number) for number in range(start, min(start + 500, count))]
        uids = dovecot.append_many("INBOX", raws, internal_date=WHEN)
        delivered.update(zip(uids, raws, strict=True))
    return delivered


def intercepted(writer: WritableImapSession) -> list[bytes]:
    """Record every line the session sends, on its way to the guard and the socket.

    Returns:
        The list the lines go into.
    """
    sent: list[bytes] = []
    connection = writer._client._imap
    send = connection.send

    def recording(data: bytes) -> None:
        sent.append(bytes(data))
        send(data)

    connection.send = recording  # type: ignore[method-assign]
    return sent


def contents(dovecot: DovecotContractServer, folder: str) -> list[bytes]:
    """Every message of a folder."""
    with dovecot.connect() as session:
        session.examine(folder)
        uids = session.search_all_uids()
        found: list[bytes] = []
        for start in range(0, len(uids), 500):
            found += [raw.data for raw in session.fetch_messages(uids[start : start + 500])]
        return found


def run(
    dovecot: DovecotContractServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    mode: str,
) -> tuple[DeleteResult, list[bytes]]:
    """Sync, plan and run an archive & delete of INBOX, intercepting the writable session.

    Returns:
        What the run did, and every line its writable session sent.
    """
    with dovecot.connect() as session:
        assert sync_account(session, cache, ACCOUNT).swept
    trash = trash_folder(cache, ACCOUNT) if mode == TRASH else None
    plan = start_archive_delete(
        vault,
        vault_db,
        cache,
        ACCOUNT,
        host=HOST,
        port=IMAPS_PORT,
        username=dovecot.user,
        folder="INBOX",
        server_delete=mode,
        trash=trash,
    )
    assert plan.job is not None
    with dovecot.connect() as session, dovecot.connect_writable() as writer:
        sent = intercepted(writer)
        remover = Remover(writer, cache, ACCOUNT, server_delete=mode, trash=trash)
        result = run_archive_delete(session, vault, vault_db, plan, remover)
    return result, sent


def test_ten_thousand_messages_archived_and_deleted_then_doctor_passes(
    dovecot: DovecotContractServer, cache: sqlite3.Connection, vault: Vault
) -> None:
    """Every message is archived, verified and moved to Trash, each vault file holds the bytes
    Dovecot held, Trash holds every message once, no plain EXPUNGE is sent, and doctor passes."""
    delivered = deliver(dovecot, SIZE)

    with closing(vault.open_db()) as vault_db:
        result, sent = run(dovecot, cache, vault, vault_db, TRASH)
        report = doctor(vault, vault_db)

    assert (result.state, result.deleted, result.failed) == (JobState.DONE, SIZE, 0)
    assert (report.files, report.problems) == (SIZE, 0)
    on_disk = sorted(
        path.read_bytes() for path in (vault.root / MAILDIR).rglob("*") if path.parent.name == "cur"
    )
    assert on_disk == sorted(delivered.values())
    assert contents(dovecot, "INBOX") == []
    assert sorted(contents(dovecot, "Trash")) == sorted(delivered.values())
    wire = b"".join(sent)
    assert b" UID MOVE " in wire
    assert not PLAIN_EXPUNGE.search(wire)


def test_expunge_mode_on_dovecot_sends_uid_expunge_alone(
    dovecot: DovecotContractServer, cache: sqlite3.Connection, vault: Vault
) -> None:
    """Expunged by UID STORE and UID EXPUNGE: gone from the server, not in Trash, each copy in
    the vault, and never a plain EXPUNGE on the wire."""
    delivered = deliver(dovecot, 50)

    with closing(vault.open_db()) as vault_db:
        result, sent = run(dovecot, cache, vault, vault_db, EXPUNGE)
        report = doctor(vault, vault_db)

    assert (result.deleted, result.failed) == (50, 0)
    assert report.problems == 0
    digests = {
        hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (vault.root / MAILDIR).rglob("*")
        if path.parent.name == "cur"
    }
    assert digests == {hashlib.sha256(raw).hexdigest() for raw in delivered.values()}
    assert contents(dovecot, "INBOX") == contents(dovecot, "Trash") == []
    wire = b"".join(sent)
    assert b" UID STORE " in wire and b" +FLAGS.SILENT (\\Deleted)" in wire
    assert b" UID EXPUNGE " in wire
    assert not PLAIN_EXPUNGE.search(wire)
