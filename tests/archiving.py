"""Helpers for the tests that archive mail: a fake server, synced into a cache, archived to a vault.

Every message comes from ``tests.messages`` or the demo generator; none is real mail.
"""

import sqlite3
from pathlib import Path

from mail_archive.core.db import transaction
from mail_archive.core.jobs import (
    ARCHIVE,
    ArchiveResult,
    ItemState,
    JobState,
    run_archive,
    start_archive,
)
from mail_archive.core.models import SPECIAL_USE
from mail_archive.core.sync import AccountResult, sync_account
from mail_archive.core.vault import MAILDIR, Vault, parse_file_name
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.generator import (
    MIN_SIZE,
    AccountShape,
    GeneratedMessage,
    account_spec,
    generate,
)

ACCOUNT = "work"


def sync(
    server: FakeImapServer, cache: sqlite3.Connection, account: str = ACCOUNT
) -> AccountResult:
    """Sync an account into the cache, in a session of its own.

    Args:
        server: The server.
        cache: The cache.
        account: The account id.

    Returns:
        What the sync did.
    """
    with server.connect() as session:
        return sync_account(session, cache, account)


def archive(
    server: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    account: str = ACCOUNT,
    *,
    select: dict[str, object] | None = None,
    **options: object,
) -> ArchiveResult | None:
    """Plan an archive from the cache, and run it in a session of its own.

    Args:
        server: The server.
        cache: The cache.
        vault: The vault.
        vault_db: Its ``vault.db``.
        account: The account id.
        select: Passed to :func:`start_archive`, such as ``{"folder": "INBOX"}``.
        **options: Passed to :func:`run_archive`.

    Returns:
        What the run did, or None when there was nothing to archive.
    """
    plan = start_archive(vault, vault_db, cache, account, **(select or {}))
    if plan.job is None:
        return None
    with server.connect() as session:
        return run_archive(session, vault, vault_db, plan, **options)


def journal(vault_db: sqlite3.Connection, account: str = ACCOUNT, *, delimiter: str | None) -> int:
    """Record an account's vault rows in the archive journal, as the archive job records what it
    archives: one finished job, with an item for each row, done, from the place the row says it
    was archived from, and linked to the row.

    For the benchmarks' corpora, which write their vault rows straight into ``vault.db``: with
    no journal, every lookup of it finds nothing at once, which understates what it costs (#166).

    Args:
        vault_db: ``vault.db``.
        account: The account id.
        delimiter: The server's hierarchy delimiter, which each item records.

    Returns:
        How many items it recorded.
    """
    with transaction(vault_db):
        (when,) = vault_db.execute(
            "SELECT coalesce(max(archived_at), 0) FROM messages WHERE account = ?", (account,)
        ).fetchone()
        job = vault_db.execute(
            "INSERT INTO jobs (kind, account, params, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (ARCHIVE, account, '{"after":null,"before":null,"folder":null}', when, when),
        ).lastrowid
        items = vault_db.execute(
            "INSERT INTO job_items (job_id, folder, delimiter, uidvalidity, uid, gm_msgid, size, "
            "internal_date, labels, gm_thrid, state, message) "
            "SELECT ?, f.name, ?, m.uidvalidity, m.uid, m.gm_msgid, "
            "coalesce(m.rfc822_size, m.size), m.internal_date, m.labels, m.gm_thrid, ?, m.id "
            "FROM messages m JOIN folders f ON f.id = m.folder_id "
            "WHERE m.account = ? AND m.uid IS NOT NULL ORDER BY m.id",
            (job, delimiter, ItemState.DONE, account),
        ).rowcount
        vault_db.execute(
            "UPDATE jobs SET state = ?, updated_at = ?, finished_at = ? WHERE id = ?",
            (JobState.DONE, when, when, job),
        )
    return items


def vault_files(vault: Vault) -> dict[str, bytes]:
    """Read every message file in the vault's folders.

    Args:
        vault: The vault.

    Returns:
        Each file's bytes, by its path under ``Maildir/``.
    """
    root = vault.root / MAILDIR
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and path.parent.name == "cur" and not path.name.startswith(".")
    }


def bases(vault: Vault) -> list[str]:
    """List the message files in the vault, by folder and ``<uidvalidity>-<uid>``.

    Args:
        vault: The vault.

    Returns:
        ``<folder directory>/<base>`` for each file, sorted: a message archived twice under
        different flags shows twice.
    """
    found = []
    for relative in vault_files(vault):
        folder, _, name = relative.rpartition("/cur/")
        parsed = parse_file_name(name)
        assert parsed is not None, f"not a vault file name: {name}"
        found.append(f"{folder}/{parsed.base}")
    return sorted(found)


def temporary_files(vault: Vault) -> list[Path]:
    """List what is in every folder's ``tmp/``.

    Args:
        vault: The vault.

    Returns:
        The files.
    """
    return sorted(
        path
        for path in (vault.root / MAILDIR).rglob("*")
        if path.is_file() and path.parent.name == "tmp"
    )


def generated_server(
    shape: AccountShape, *, seed: int, size: int = MIN_SIZE
) -> tuple[FakeImapServer, list[GeneratedMessage]]:
    """Fill a fake server with the demo generator's mail, laid out as the shape says.

    Args:
        shape: The account shape: Gmail-style, or plain IMAP with ``.`` as the delimiter.
        seed: The generator's seed.
        size: How many messages.

    Returns:
        The server, and the messages it was given.
    """
    messages = list(generate(shape, seed=seed, size=size))
    if shape is AccountShape.GMAIL:
        server = FakeImapServer(gmail=True)
    else:
        server = FakeImapServer(delimiter=".")
        for folder in account_spec(shape).folders:
            if folder.name != "INBOX":
                use = next((flag for flag in folder.flags if flag in SPECIAL_USE), None)
                server.add_folder(folder.name, special_use=use)
    for message in messages:
        server.add_message(
            message.folder,
            message.raw,
            flags=message.flags,
            internal_date=message.internal_date,
            labels=message.gm_labels,
            gm_msgid=message.gm_msgid,
            gm_thrid=message.gm_thrid,
        )
    return server, messages
