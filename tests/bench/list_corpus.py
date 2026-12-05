"""The list benchmark's corpus: one folder of 100,000 generated messages, synced, partly
archived, and partly only in the vault (#7).

The demo's generator (#27) makes the mail, as for the demo mailbox, but every message goes into
one INBOX on a plain IMAP fake server, since ``--demo-size`` sets the whole demo's size and no
demo folder holds 100,000 (orchestrator's call of 2026-11-08 on #7's criterion). It is synced
into a header cache as sync does. Three messages in ten are archived: their vault rows are
written straight into ``vault.db``, as the archive job would record them, with the journal's
item for each (#166), but without their files, as the search benchmark's corpus does, since the
list never reads a file. Their bodies are indexed through
:func:`~mail_archive.core.search.index_body`, as the TUI's start indexes them (#94), so a start
finds nothing to index, as with any warm cache. One in six of those then
leaves the server, so the next complete sweep makes it only copy, which ``vault.db`` records as
the CLI's sync does. The folder then lists 100,000 rows in the All scope: about 95,000 server
rows, a third of them in the vault, and 5,000 only copies.

It is a run's whole world, like the demo's: a config file naming the vault and the account, an
app data dir with the cache, and the vault, in one directory.
"""

import hashlib
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from mail_archive.backends import Backends
from mail_archive.core.db import CACHE, CACHE_FILE, connect, transaction
from mail_archive.core.imap import ImapConnectionError
from mail_archive.core.mime import read_document
from mail_archive.core.search import BodyKey, BodyText, index_body
from mail_archive.core.state import attach_vault, record_server_gone
from mail_archive.core.sync import sync_account
from mail_archive.core.vault import message_file_name, open_vault, vault_folder, vault_identity
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.generator import AccountShape, generate
from mail_archive.demo.mailbox import MemoryPasswords
from tests.archiving import journal

#: The corpus's account id, and its one folder.
ACCOUNT = "work"
FOLDER = "INBOX"

#: How many messages the folder holds, in the All scope.
SIZE = 100_000


@dataclass(frozen=True)
class Corpus:
    """A built corpus.

    Attributes:
        root: Its directory.
        backends: A run on it, as the command line would make one: its config file, data dir
            and vault, and no servers: the list never needs one, and the reader finds none, as
            with the network off.
    """

    root: Path
    backends: Backends


def _no_session(account: object, **_: object) -> object:
    raise ImapConnectionError("the list benchmark has no server")


def build_corpus(root: Path, *, size: int = SIZE, seed: int = 2026) -> Corpus:
    """Build the corpus in a directory.

    Args:
        root: The directory, which must exist and be empty.
        size: How many messages the folder lists in the All scope.
        seed: The generator's seed.

    Returns:
        The corpus.
    """
    server = FakeImapServer(delimiter=".")
    placed = []
    for message in generate(AccountShape.IMAP, seed=seed, size=size):
        uid = server.add_message(
            FOLDER, message.raw, flags=message.flags, internal_date=message.internal_date
        )
        placed.append((uid, message.raw))
    data_dir = root / "data"
    data_dir.mkdir(mode=0o700)
    vault = open_vault(root / "vault", create=True)
    with closing(connect(data_dir / CACHE_FILE, CACHE)) as cache:
        with server.connect() as session:
            if not sync_account(session, cache, ACCOUNT).swept:
                raise AssertionError("the corpus's first sync didn't complete a sweep")
        rows = {
            uid: (uidvalidity, message_id, rfc822_size, internal_date)
            for uid, uidvalidity, message_id, rfc822_size, internal_date in cache.execute(
                "SELECT uid, uidvalidity, message_id, size, internal_date FROM server_messages"
            )
        }
        archived = [entry for number, entry in enumerate(placed) if number % 10 < 3]
        with closing(vault.open_db()) as vault_db:
            folder_id = vault_folder(vault_db, vault, ACCOUNT, FOLDER, ".").id
            with transaction(vault_db):
                for uid, raw in archived:
                    uidvalidity, message_id, rfc822_size, internal_date = rows[uid]
                    vault_db.execute(
                        "INSERT INTO messages (account, folder_id, uidvalidity, uid, message_id, "
                        "identity, rfc822_size, size, sha256, file_name, internal_date, "
                        "archived_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            ACCOUNT,
                            folder_id,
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
            journal(vault_db, ACCOUNT, delimiter=".")
            with transaction(cache):
                for uid, raw in archived:
                    uidvalidity, message_id, rfc822_size, _ = rows[uid]
                    key = BodyKey.of(
                        identity=vault_identity(None, message_id, rfc822_size),
                        folder=FOLDER,
                        uidvalidity=uidvalidity,
                        uid=uid,
                    )
                    if key is None:
                        raise AssertionError(f"UID {uid} has no body key")
                    index_body(cache, ACCOUNT, key, read_document(raw), source=BodyText.HTML)
            leaving = [uid for number, (uid, _) in enumerate(archived) if number % 6 == 0]
            server.expunge(FOLDER, leaving)
            with server.connect() as session:
                if not sync_account(session, cache, ACCOUNT).swept:
                    raise AssertionError("the corpus's second sync didn't complete a sweep")
            with attach_vault(cache, vault):
                record_server_gone(cache, vault_db, ACCOUNT)
    config = root / "config.toml"
    config.write_text(
        f'vault = "{root / "vault"}"\n\n'
        "[[accounts]]\n"
        f'id = "{ACCOUNT}"\n'
        'name = "Work"\n'
        'email = "robin.ashdown@fennick.test"\n'
        'host = "imap.fennick.test"\n'
    )
    config.chmod(0o600)
    backends = Backends(
        config_path=config,
        default_vault=root / "vault",
        config_required=True,
        data_dir=data_dir,
        open_session=_no_session,  # type: ignore[arg-type]
        open_writable_session=_no_session,  # type: ignore[arg-type]
        read_password=_no_session,  # type: ignore[arg-type]
        describe_server=str,  # type: ignore[arg-type]
        passwords=MemoryPasswords(),
    )
    return Corpus(root, backends)
