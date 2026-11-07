"""Archiving from a real server: Dovecot, in CI's integration job.

The fake server's suite (``tests/core/test_jobs.py``) covers every path. This shows the archive
job working over the read-only adapter, whose wire guard refuses any command that could change
the server, on a real one: generated mail, edge cases and a 10 MiB message included, in nested
folders with non-ASCII names, archived byte for byte, without a flag changing.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mail_archive.core.db import CACHE, connect
from mail_archive.core.jobs import JobState, run_archive, start_archive
from mail_archive.core.sync import sync_account
from mail_archive.core.vault import (
    MAILDIR,
    MAILDIR_FLAGS,
    Vault,
    doctor,
    open_vault,
    parse_file_name,
)
from mail_archive.demo.generator import AccountShape, account_spec, generate
from tests.integration.harness import DovecotContractServer
from tests.messages import MESSAGE_ID_CASES

pytestmark = pytest.mark.integration

SIZE = 400
ACCOUNT = "dovecot"
# The folders a fresh test user already has (tests/integration/dovecot/mail.conf).
STANDARD = {"INBOX", "Drafts", "Junk", "Sent", "Trash"}
# The flags a vault file's name can carry (D2).
NAMED = frozenset(flag for _, flag in MAILDIR_FLAGS)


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
    with closing(connect(tmp_path / "cache.db", CACHE)) as connection:
        yield connection


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    """A new, empty vault.

    Returns:
        The vault.
    """
    return open_vault(tmp_path / "vault", create=True)


def peek_all(
    dovecot: DovecotContractServer, folders: set[str]
) -> dict[tuple[str, int], tuple[bytes, frozenset[str]]]:
    """Fetch every message in some folders through a new read-only session, with BODY.PEEK[].

    Args:
        dovecot: The server.
        folders: The folders.

    Returns:
        Each message's bytes and flags, by folder and UID.
    """
    found = {}
    with dovecot.connect() as session:
        for folder in sorted(folders):
            session.examine(folder)
            for raw in session.fetch_messages(session.search_all_uids()):
                found[(folder, raw.uid)] = (raw.data, raw.flags)
    return found


def test_archived_files_are_byte_identical_to_body_peek_on_dovecot(
    dovecot: DovecotContractServer, cache: sqlite3.Connection, vault: Vault
) -> None:
    """Each file holds what BODY.PEEK[] returns, named with its flags; doctor passes after.

    The job runs through the read-only adapter, so any command that could change the server
    would have raised; and every message's flags are as they were, \\Seen included.
    """
    for folder in account_spec(AccountShape.IMAP).folders:
        name = folder.name.replace(".", "/")  # The generator's server uses ".", Dovecot "/".
        if name not in STANDARD:
            dovecot.create_folder(name)
    delivered: dict[tuple[str, int], bytes] = {}
    for message in generate(AccountShape.IMAP, seed=29, size=SIZE):
        name = message.folder.replace(".", "/")
        uid = dovecot.append(
            name, message.raw, flags=message.flags, internal_date=message.internal_date
        )
        delivered[(name, uid)] = message.raw
    folders = {name for name, _ in delivered}
    assert "Clients/Café Rosière" in folders
    before = peek_all(dovecot, folders)

    with dovecot.connect() as session:
        assert sync_account(session, cache, ACCOUNT).swept
    with closing(vault.open_db()) as vault_db:
        plan = start_archive(vault, vault_db, cache, ACCOUNT)
        assert plan.job is not None and plan.pending == SIZE
        with dovecot.connect() as session:
            result = run_archive(session, vault, vault_db, plan)
        assert (result.state, result.archived, result.failed) == (JobState.DONE, SIZE, 0)
        assert result.size_mismatches == 0  # Dovecot's RFC822.SIZE is the bytes' length.
        report = doctor(vault, vault_db)
        assert (report.files, report.problems) == (SIZE, 0)
        files = vault_db.execute(
            "SELECT f.name, f.path, m.uid, m.file_name FROM messages m "
            "JOIN folders f ON f.id = m.folder_id"
        ).fetchall()

    assert len(files) == SIZE
    for folder, path, uid, file_name in files:
        data, flags = before[(folder, uid)]
        on_disk = (vault.maildir / ACCOUNT / path / "cur" / file_name).read_bytes()
        assert on_disk == data == delivered[(folder, uid)]
        parsed = parse_file_name(file_name)
        assert parsed is not None and parsed.uid == uid
        assert parsed.flags == flags & NAMED
    assert peek_all(dovecot, folders) == before  # Not even \Seen changed.
    assert (vault.root / MAILDIR / ACCOUNT / "Clients" / "Café Rosière" / "cur").is_dir()


def test_each_message_has_one_identity_in_the_cache_and_the_vault_on_dovecot(
    dovecot: DovecotContractServer, cache: sqlite3.Connection, vault: Vault
) -> None:
    """Dovecot's ENVELOPE reports the last of two Message-ID fields; the cache takes the first.

    So does the vault, from the bytes it archives, so each message's vault row holds the
    Message-ID and the identity of its cache row, however its Message-ID fields are written,
    and "only copy" (#6) can match each copy to its server copy (#68). The back door can't
    append a bare CR, so that case is left out (``DovecotContractServer.carries()``).
    """
    when = datetime(2026, 9, 25, 8, 0, tzinfo=UTC)
    cases = {name: case for name, case in MESSAGE_ID_CASES.items() if dovecot.carries(case[0])}
    uids = {
        name: dovecot.append("INBOX", raw, internal_date=when) for name, (raw, _) in cases.items()
    }
    expected = {uids[name]: message_id for name, (_, message_id) in cases.items()}
    with dovecot.connect() as session:
        assert sync_account(session, cache, ACCOUNT).swept
        session.examine("INBOX")
        (two,) = session.fetch_headers([uids["two"]])
    # What this test is about: were ENVELOPE to report the first, it would show nothing here.
    assert (two.envelope.message_id, two.message_id) == (
        "<second-of-two@example.com>",
        "<first-of-two@example.com>",
    )
    cached = cache.execute(
        "SELECT uid, message_id, identity FROM server_messages ORDER BY uid"
    ).fetchall()
    assert {uid: message_id for uid, message_id, _ in cached} == expected
    with closing(vault.open_db()) as vault_db:
        plan = start_archive(vault, vault_db, cache, ACCOUNT)
        with dovecot.connect() as session:
            result = run_archive(session, vault, vault_db, plan)
        assert (result.state, result.archived, result.failed) == (JobState.DONE, len(expected), 0)
        stored = vault_db.execute(
            "SELECT uid, message_id, identity FROM messages ORDER BY uid"
        ).fetchall()
    assert stored == cached
