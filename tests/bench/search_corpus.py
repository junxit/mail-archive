"""The search benchmark's corpus: 50,000 generated messages, synced, partly archived and indexed.

The demo generator's work account (#27) is synced from the fake server into a header cache, so
its headers are indexed as sync indexes them. Six in ten messages are archived, with their bodies
indexed, and one in fifty of those then leaves the server, so the next complete sweep makes it
an only copy.

The archived messages' vault rows are written straight into ``vault.db``, as the archive job
would record them, without their files: fsyncing 30,000 files would take most of the bench
job, and search never reads a file. Their bodies go through
:func:`~mail_archive.core.search.index_body`, as :func:`~mail_archive.core.search.index_vault`
would send them.
"""

import hashlib
from pathlib import Path

from mail_archive.core.db import CACHE, connect, transaction
from mail_archive.core.models import SPECIAL_USE
from mail_archive.core.search import BodyKey, index_body, read_document
from mail_archive.core.state import attach_vault
from mail_archive.core.sync import sync_account
from mail_archive.core.vault import (
    Vault,
    message_file_name,
    open_vault,
    vault_folder,
    vault_identity,
)
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.generator import AccountShape, account_spec, generate

#: The corpus's account id.
ACCOUNT = "work"

#: How many messages it holds.
SIZE = 50_000


def build_corpus(root: Path, *, size: int = SIZE, seed: int = 2026) -> Vault:
    """Build the corpus in a directory: ``cache.db`` and a vault at ``vault/``.

    Args:
        root: The directory, which must exist and be empty.
        size: How many messages to generate.
        seed: The generator's seed.

    Returns:
        The vault. The cache is ``root / "cache.db"``.
    """
    server = FakeImapServer(delimiter=".")
    for folder in account_spec(AccountShape.IMAP).folders:
        if folder.name != "INBOX":
            use = next((flag for flag in folder.flags if flag in SPECIAL_USE), None)
            server.add_folder(folder.name, special_use=use)
    placed = []
    for message in generate(AccountShape.IMAP, seed=seed, size=size):
        uid = server.add_message(
            message.folder,
            message.raw,
            flags=message.flags,
            internal_date=message.internal_date,
        )
        placed.append((message.folder, uid, message.raw))
    cache = connect(root / "cache.db", CACHE)
    try:
        with server.connect() as session:
            if not sync_account(session, cache, ACCOUNT).swept:
                raise AssertionError("the corpus's first sync didn't complete a sweep")
        rows = {
            (name, uid): (uidvalidity, identity, message_id, rfc822_size, internal_date)
            for name, uid, uidvalidity, identity, message_id, rfc822_size, internal_date in (
                cache.execute(
                    "SELECT f.name, s.uid, s.uidvalidity, s.identity, s.message_id, s.size, "
                    "s.internal_date FROM server_messages s JOIN folders f ON f.id = s.folder_id"
                )
            )
        }
        vault = open_vault(root / "vault", create=True)
        archived = [entry for number, entry in enumerate(placed) if number % 10 < 6]
        vault_db = vault.open_db()
        try:
            folders = {
                name: vault_folder(vault_db, vault, ACCOUNT, name, ".").id
                for name in {name for name, _, _ in placed}
            }
            with transaction(vault_db):
                for name, uid, raw in archived:
                    uidvalidity, _, message_id, rfc822_size, internal_date = rows[(name, uid)]
                    vault_db.execute(
                        "INSERT INTO messages (account, folder_id, uidvalidity, uid, message_id, "
                        "identity, rfc822_size, size, sha256, file_name, internal_date, "
                        "archived_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            ACCOUNT,
                            folders[name],
                            uidvalidity,
                            uid,
                            message_id,
                            vault_identity(None, message_id, rfc822_size),
                            rfc822_size,
                            len(raw),
                            hashlib.sha256(raw).hexdigest(),
                            message_file_name(uidvalidity, uid, ()),
                            internal_date,
                            internal_date,
                        ),
                    )
        finally:
            vault_db.close()
        with attach_vault(cache, vault):
            with transaction(cache):
                for name, uid, raw in archived:
                    uidvalidity, identity, *_ = rows[(name, uid)]
                    key = BodyKey.of(
                        identity=identity, folder=name, uidvalidity=uidvalidity, uid=uid
                    )
                    if key is None:
                        raise AssertionError(f"UID {uid} of {name} has no body key")
                    index_body(cache, ACCOUNT, key, read_document(raw))
        for name, uid, _ in archived[::50]:
            server.expunge(name, [uid])
        with server.connect() as session:
            if not sync_account(session, cache, ACCOUNT).swept:
                raise AssertionError("the corpus's second sync didn't complete a sweep")
    finally:
        cache.close()
    return vault
