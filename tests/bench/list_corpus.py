"""The list benchmarks' corpora: one folder of 100,000 generated messages (#7), and a Gmail
account's All Mail, with the header cache sync kept and with a new one (#230). Each is synced,
partly archived, and partly only in the vault.

**The folder** (:func:`build_corpus`). The demo's generator (#27) makes the mail, as for the
demo mailbox, but every message goes into one INBOX on a plain IMAP fake server, since
``--demo-size`` sets the whole demo's size and no demo folder holds 100,000 (orchestrator's call
of 2026-11-08 on #7's criterion). It is synced into a header cache as sync does. Three messages
in ten are archived: their vault rows are written straight into ``vault.db``, as the archive job
would record them, with the journal's item for each (#166), but without their files, as the
search benchmark's corpus does, since the list never reads a file. Their bodies are indexed
through :func:`~mail_archive.core.search.index_body`, as the TUI's start indexes them (#94), so a
start finds nothing to index, as with any warm cache. One in six of those then
leaves the server, so the next complete sweep makes it only copy, which ``vault.db`` records as
the CLI's sync does. The folder then lists 100,000 rows in the All scope: about 95,000 server
rows, a third of them in the vault, and 5,000 only copies.

**Gmail's All Mail** (:func:`build_gmail_corpora`, #230). The generator's Gmail-shaped mail goes
into All Mail, every message with its labels and X-GM-* ids, so that INBOX and the labels are
views of it (D2), and is synced, archived, indexed and partly deleted from Gmail as the folder's
mail is. Each copy's row records its labels and X-GM-THRID, as the archive job records them
(#157), and so does its body, as indexing keeps it. The second corpus is the same mail and vault
with a new ``cache.db`` (D8), made once two in three archived messages have left Gmail: the
header cache has no row of those, so their copies are threaded through their own rows of
``bodies`` (#103), by the X-GM-THRID ``vault.db`` records (#157), once indexing has read them.
Their bodies are the documents the first corpus's indexing read, as indexing the same files
again would read them. Both are 20,000 messages (:data:`GMAIL_SIZE`), a fifth of the folder's,
which keeps CI's bench job within its limit (#230).

Each is a run's whole world, like the demo's: a config file naming the vault and the account, an
app data dir with the cache, and the vault, in one directory.
"""

import hashlib
import shutil
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from mail_archive.backends import Backends
from mail_archive.core.conversations import update_indexed
from mail_archive.core.db import CACHE, CACHE_FILE, connect, transaction
from mail_archive.core.imap import ImapConnectionError
from mail_archive.core.mime import read_document
from mail_archive.core.search import BodyKey, BodyText, Document, index_body
from mail_archive.core.state import attach_vault, record_server_gone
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
from mail_archive.demo.mailbox import MemoryPasswords
from tests.archiving import journal

#: The corpus's account id, and its one folder.
ACCOUNT = "work"
FOLDER = "INBOX"

#: How many messages the folder holds, in the All scope.
SIZE = 100_000

#: The Gmail corpora's account id, as the demo's Gmail account has it, and the folder that holds
#: their mail, whose views INBOX and the labels are (D2).
GMAIL_ACCOUNT = "personal"
ALL_MAIL = "[Gmail]/All Mail"

#: How many messages All Mail holds in the Gmail corpora, in the All scope: a fifth of the
#: folder's, rather than #230's 50,000, which would have run CI's bench job past what was then
#: its limit on the slowest runners it had met. The owner chose a 30-minute limit over a bigger
#: corpus, so that the job isn't cancelled on those runners as main's benches grow (#371). A
#: page walks an index by date, so it costs about the same at any size; a jump and a count read
#: past every row before them, a fifth as many as there.
GMAIL_SIZE = 20_000

#: Of every six archived messages, how many have left Gmail: in the Gmail corpus, one, as in the
#: folder; by the time ``cache.db`` is new, four.
GONE = 1
GONE_BY_NEW_CACHE = 4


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
    return _corpus(root, ACCOUNT, "Work", "robin.ashdown@fennick.test", "imap.fennick.test")


def _corpus(root: Path, account: str, name: str, email: str, host: str) -> Corpus:
    """Write a corpus's config file, which names its vault and its account, and make a run on it.

    Args:
        root: The corpus's directory, which holds its vault and its data dir.
        account: The account's id.
        name: Its name.
        email: Its address.
        host: Its server, which nothing connects to.

    Returns:
        The corpus.
    """
    config = root / "config.toml"
    config.write_text(
        f'vault = "{root / "vault"}"\n\n'
        "[[accounts]]\n"
        f'id = "{account}"\n'
        f'name = "{name}"\n'
        f'email = "{email}"\n'
        f'host = "{host}"\n'
    )
    config.chmod(0o600)
    backends = Backends(
        config_path=config,
        default_vault=root / "vault",
        config_required=True,
        data_dir=root / "data",
        open_session=_no_session,  # type: ignore[arg-type]
        open_writable_session=_no_session,  # type: ignore[arg-type]
        read_password=_no_session,  # type: ignore[arg-type]
        describe_server=str,  # type: ignore[arg-type]
        passwords=MemoryPasswords(),
    )
    return Corpus(root, backends)


@dataclass(frozen=True)
class _Copy:
    """An archived message of the Gmail corpora, as their builder keeps it for both.

    Attributes:
        uid: Its UID in All Mail.
        key: Its body's key.
        document: What indexing read of its bytes.
        thrid: Its X-GM-THRID, which ``vault.db`` records with its copy.
    """

    uid: int
    key: BodyKey
    document: Document
    thrid: int


def _sync(server: FakeImapServer, cache: sqlite3.Connection) -> None:
    """Sync the Gmail account, in a session of its own, as the CLI's sync does.

    Raises:
        AssertionError: If the sync didn't complete a sweep.
    """
    with server.connect() as session:
        if not sync_account(session, cache, GMAIL_ACCOUNT).swept:
            raise AssertionError("a Gmail corpus's sync didn't complete a sweep")


def _leave_gmail(server: FakeImapServer, copies: Sequence[_Copy]) -> None:
    """Delete messages from Gmail for good, as a delete and emptying Trash do: to Trash, then out
    of it. The corpora put every message in All Mail, so Trash holds nothing else."""
    trash = server.special_folder("\\Trash")
    server.expunge(ALL_MAIL, [copy.uid for copy in copies])
    with server.connect() as session:
        session.examine(trash)
        in_trash = session.search_all_uids()
    server.expunge(trash, in_trash)


def _index(cache: sqlite3.Connection, copies: Sequence[_Copy]) -> None:
    """Index the copies' bodies as the TUI's start does (#94), each with the X-GM-THRID that
    ``vault.db`` records for it, as indexing keeps it (#157), so that a start finds nothing to
    index."""
    with transaction(cache):
        for copy in copies:
            index_body(cache, GMAIL_ACCOUNT, copy.key, copy.document, source=BodyText.HTML)
            condition, params = copy.key.condition("bodies")
            cache.execute(
                f"UPDATE bodies SET gm_thrid = ? WHERE account = ? AND {condition}",  # noqa: S608
                (copy.thrid, GMAIL_ACCOUNT, *params),
            )


def _record_gone(cache: sqlite3.Connection, vault: Vault) -> None:
    """Record which copies Gmail no longer has, as the CLI's sync does after a complete sweep."""
    with closing(vault.open_db()) as vault_db, attach_vault(cache, vault):
        record_server_gone(cache, vault_db, GMAIL_ACCOUNT)


def build_gmail_corpora(
    root: Path, *, size: int = GMAIL_SIZE, seed: int = 2026
) -> tuple[Corpus, Corpus]:
    """Build the Gmail corpus, and the one with a new ``cache.db`` from the same mail and vault.

    Args:
        root: A directory, which must exist and be empty: the corpora are made in its ``gmail``
            and ``new-cache`` directories.
        size: How many messages All Mail holds, in the All scope.
        seed: The generator's seed.

    Returns:
        The Gmail corpus, and the one with a new ``cache.db``.
    """
    server = FakeImapServer(gmail=True)
    placed = []
    for message in generate(AccountShape.GMAIL, seed=seed, size=size):
        uid = server.add_message(
            ALL_MAIL,
            message.raw,
            flags=message.flags,
            internal_date=message.internal_date,
            labels=message.gm_labels,
            gm_msgid=message.gm_msgid,
            gm_thrid=message.gm_thrid,
        )
        placed.append((uid, message.raw))
    gmail = root / "gmail"
    (gmail / "data").mkdir(mode=0o700, parents=True)
    vault = open_vault(gmail / "vault", create=True)
    copies: list[_Copy] = []
    with closing(connect(gmail / "data" / CACHE_FILE, CACHE)) as cache:
        _sync(server, cache)
        rows = {
            uid: rest
            for uid, *rest in cache.execute(
                "SELECT s.uid, s.uidvalidity, s.message_id, s.size, s.internal_date, s.labels, "
                "s.gm_msgid, s.gm_thrid FROM server_messages s JOIN folders f "
                "ON f.id = s.folder_id WHERE f.name = ?",
                (ALL_MAIL,),
            )
        }
        archived = [entry for number, entry in enumerate(placed) if number % 10 < 3]
        with closing(vault.open_db()) as vault_db:
            folder_id = vault_folder(vault_db, vault, GMAIL_ACCOUNT, ALL_MAIL, "/").id
            with transaction(vault_db):
                for uid, raw in archived:
                    uidvalidity, message_id, rfc822_size, internal_date, labels, msgid, thrid = (
                        rows[uid]
                    )
                    identity = vault_identity(msgid, message_id, rfc822_size)
                    vault_db.execute(
                        "INSERT INTO messages (account, folder_id, uidvalidity, uid, gm_msgid, "
                        "message_id, identity, rfc822_size, size, sha256, file_name, "
                        "internal_date, labels, gm_thrid, archived_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            GMAIL_ACCOUNT,
                            folder_id,
                            uidvalidity,
                            uid,
                            msgid,
                            message_id,
                            identity,
                            rfc822_size,
                            len(raw),
                            hashlib.sha256(raw).hexdigest(),
                            message_file_name(uidvalidity, uid, ()),
                            internal_date,
                            labels,
                            thrid,
                            internal_date,
                        ),
                    )
                    key = BodyKey.of(
                        identity=identity, folder=ALL_MAIL, uidvalidity=uidvalidity, uid=uid
                    )
                    if key is None:
                        raise AssertionError(f"UID {uid} has no body key")
                    copies.append(_Copy(uid, key, read_document(raw), thrid))
            journal(vault_db, GMAIL_ACCOUNT, delimiter="/")
        _index(cache, copies)
        _leave_gmail(server, [copy for n, copy in enumerate(copies) if n % 6 < GONE])
        _sync(server, cache)
        _record_gone(cache, vault)
    new = root / "new-cache"
    (new / "data").mkdir(mode=0o700, parents=True)
    shutil.copytree(gmail / "vault", new / "vault")
    _leave_gmail(
        server, [copy for n, copy in enumerate(copies) if GONE <= n % 6 < GONE_BY_NEW_CACHE]
    )
    with closing(connect(new / "data" / CACHE_FILE, CACHE)) as cache:
        _sync(server, cache)
        _index(cache, copies)
        update_indexed(cache)  # As the TUI does once it has indexed.
        _record_gone(cache, open_vault(new / "vault"))
    email = account_spec(AccountShape.GMAIL).owner_address
    return (
        _corpus(gmail, GMAIL_ACCOUNT, "Personal", email, "imap.example.com"),
        _corpus(new, GMAIL_ACCOUNT, "Personal", email, "imap.example.com"),
    )
