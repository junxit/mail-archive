"""Changing mail on a real server: Dovecot, in CI's integration job (#9).

The fake server's suites cover every path (``tests/core/test_writes.py``), and the contract
suite (``tests/contract/test_writes.py``) runs the session's own writes against Dovecot too.
This is #9's first acceptance criterion end to end on a real server: a flag change, a move and
a plain delete each round-trip through :mod:`mail_archive.core.writes`, with the header cache
and a real vault, ``u`` puts each one back, and ``APPEND`` reports the new UID. Another
client's changes made during a flag change reach the next sync too (#306).
"""

import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mail_archive.core.db import CACHE, connect
from mail_archive.core.imap import WritableSession
from mail_archive.core.jobs import run_archive, start_archive
from mail_archive.core.listing import SERVER
from mail_archive.core.models import StoreResult
from mail_archive.core.state import attach_vault
from mail_archive.core.sync import sync_account
from mail_archive.core.vault import MAILDIR, Vault, doctor, open_vault, parse_file_name, sha256_file
from mail_archive.core.writes import (
    MoveFolder,
    ServerCopy,
    append_message,
    change_flags,
    flags_for_vault,
    move_messages,
    plain_delete,
    server_copy,
    undo,
)
from tests.integration.harness import DovecotContractServer, open_writable_session
from tests.messages import PLAIN, note

pytestmark = pytest.mark.integration

ACCOUNT = "dovecot"
WHEN = datetime(2026, 9, 24, 7, 30, tzinfo=UTC)

TRASH = MoveFolder("Trash", special_use="\\Trash")
SENT = MoveFolder("Sent", special_use="\\Sent")


@pytest.fixture
def dovecot() -> Iterator[DovecotContractServer]:
    """A fresh user's mailbox on Dovecot, with three notes in INBOX."""
    server = DovecotContractServer()
    try:
        for number in range(1, 4):
            server.append("INBOX", note(number), internal_date=WHEN)
        yield server
    finally:
        server.close()


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    """A new, empty vault."""
    return open_vault(tmp_path / "vault", create=True)


@pytest.fixture
def vault_db(vault: Vault) -> Iterator[sqlite3.Connection]:
    """The vault's ``vault.db``."""
    with closing(vault.open_db()) as connection:
        yield connection


@pytest.fixture
def cache(
    tmp_path: Path, dovecot: DovecotContractServer, vault: Vault
) -> Iterator[sqlite3.Connection]:
    """The header cache, synced from Dovecot, with ``vault.db`` attached."""
    with closing(connect(tmp_path / "cache.db", CACHE)) as connection:
        with dovecot.connect() as session:
            assert sync_account(session, connection, ACCOUNT).swept
        with attach_vault(connection, vault):
            yield connection


def first(cache: sqlite3.Connection, folder: str = "INBOX") -> ServerCopy:
    """The oldest message of a folder, as a write names it."""
    (row,) = cache.execute(
        "SELECT s.id FROM server_messages s JOIN folders f ON f.id = s.folder_id "
        "WHERE f.name = ? AND s.present = 1 ORDER BY s.uid LIMIT 1",
        (folder,),
    ).fetchone()
    copy = server_copy(cache, SERVER, row)
    assert copy is not None
    return copy


def flags_on_the_server(dovecot: DovecotContractServer, folder: str, uid: int) -> frozenset[str]:
    """One message's flags, read back through a new read-only session."""
    with dovecot.connect() as session:
        session.examine(folder)
        rows = session.fetch_flags([uid])
    return rows[0].flags if rows else frozenset()


def uids(dovecot: DovecotContractServer, folder: str) -> list[int]:
    """Every UID in a folder, read back through a new read-only session."""
    with dovecot.connect() as session:
        session.examine(folder)
        return session.search_all_uids()


def names(vault: Vault) -> dict[str, str]:
    """Every vault file's sha256, by its name."""
    return {
        path.name: sha256_file(path)
        for path in sorted((vault.root / MAILDIR).rglob("*"))
        if path.is_file() and path.parent.name == "cur"
    }


class Overlapped:
    """A writable session whose first store waits for another client's change, as when webmail
    changes mail while a write's store is on its way (#306). Everything else passes through.

    Attributes:
        session: The session it stands in front of.
        change: What the other client does, or None once it has.
    """

    def __init__(self, session: WritableSession, change: Callable[[], None]) -> None:
        self.session = session
        self.change: Callable[[], None] | None = change

    def __getattr__(self, name: str) -> object:
        return getattr(self.session, name)

    def store_flags(self, uids: Iterable[int], flags: Iterable[str], *, add: bool) -> StoreResult:
        """Let the other client change the mail, the first time, then store as asked."""
        if self.change is not None:
            change, self.change = self.change, None
            change()
        return self.session.store_flags(uids, flags, add=add)


def inbox_state(
    cache: sqlite3.Connection, vault_db: sqlite3.Connection
) -> dict[int, tuple[frozenset[str], str]]:
    """Each INBOX message's flags in the header cache, and the flag letters of its vault file's
    name, by UID (D2)."""
    rows = cache.execute(
        "SELECT s.uid, s.flags FROM server_messages s JOIN folders f ON f.id = s.folder_id "
        "WHERE f.name = 'INBOX' AND s.present = 1"
    ).fetchall()
    files = dict(
        vault_db.execute(
            "SELECT m.uid, m.file_name FROM messages m JOIN folders f ON f.id = m.folder_id "
            "WHERE f.name = 'INBOX'"
        ).fetchall()
    )
    return {
        uid: (frozenset(json.loads(flags)), parse_file_name(files[uid]).letters)  # type: ignore[union-attr]
        for uid, flags in rows
    }


def test_another_clients_changes_during_a_flag_change_reach_the_next_sync(
    dovecot: DovecotContractServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """The race #306 closes, on a server whose store's reply names what it changed with a
    MODSEQ: after U's SELECT and before its store, another client stars the message U marks
    read, and answers the one after it. U leaves the folder's cached HIGHESTMODSEQ as the last
    sync left it, so the next sync reads both changes, and U's own back: the rows and the vault
    files' names hold every flag Dovecot does (D2), and the sync after that stops at STATUS."""
    plan = start_archive(vault, vault_db, cache, ACCOUNT, folder="INBOX")
    assert plan.job is not None
    with dovecot.connect() as session:
        run_archive(session, vault, vault_db, plan)
    copy = first(cache)
    other = sorted(inbox_state(cache, vault_db))[1]
    (before,) = cache.execute("SELECT highest_modseq FROM folders WHERE name = 'INBOX'").fetchone()

    def another_client() -> None:
        dovecot.set_flags("INBOX", copy.uid, {"\\Flagged"})
        dovecot.set_flags("INBOX", other, {"\\Answered"})

    with open_writable_session(dovecot.user) as writer:
        overlapped = Overlapped(writer, another_client)
        done = change_flags(
            overlapped, cache, [copy], add={"\\Seen"}, vault=vault, vault_db=vault_db
        )
    assert set(done.modseqs) == {copy.uid}  # Dovecot's reply named it, so nothing was fetched.
    assert inbox_state(cache, vault_db)[copy.uid] == ({"\\Seen"}, "S")
    (after,) = cache.execute("SELECT highest_modseq FROM folders WHERE name = 'INBOX'").fetchone()
    assert after == before
    changes: list[tuple[str, int, int, frozenset[str]]] = []
    with dovecot.connect() as session:
        synced = sync_account(
            session,
            cache,
            ACCOUNT,
            flags_changed=lambda *change: changes.append(change),
        )
    flags_for_vault(vault, vault_db, cache, ACCOUNT, changes)
    state = inbox_state(cache, vault_db)
    assert state[copy.uid] == ({"\\Flagged", "\\Seen"}, "FS")
    assert state[other] == ({"\\Answered"}, "R")
    (inbox,) = [folder for folder in synced.folders if folder.folder == "INBOX"]
    assert inbox.changed == 2
    with dovecot.connect() as session:
        quiet = sync_account(session, cache, ACCOUNT)
    (inbox,) = [folder for folder in quiet.folders if folder.folder == "INBOX"]
    assert inbox.unchanged


def test_a_flag_change_round_trips_and_renames_the_vault_file(
    dovecot: DovecotContractServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """\\Seen reaches Dovecot, the vault file's name follows it, and ``u`` puts both back. The
    bytes are the same bytes throughout: only the name changes (D2)."""
    plan = start_archive(vault, vault_db, cache, ACCOUNT, folder="INBOX")
    assert plan.job is not None
    with dovecot.connect() as session:
        run_archive(session, vault, vault_db, plan)
    before = names(vault)
    copy = first(cache)
    with open_writable_session(dovecot.user) as writer:
        done = change_flags(writer, cache, [copy], add={"\\Seen"}, vault=vault, vault_db=vault_db)
        assert "\\Seen" in flags_on_the_server(dovecot, "INBOX", copy.uid)
        after = names(vault)
        renamed = done.renamed[0]
        assert parse_file_name(renamed.now).letters == "S"  # type: ignore[union-attr]
        assert set(after) == (set(before) - {renamed.was}) | {renamed.now}
        assert sorted(after.values()) == sorted(before.values())
        undo(writer, cache, done.undo, vault=vault, vault_db=vault_db)
    assert "\\Seen" not in flags_on_the_server(dovecot, "INBOX", copy.uid)
    assert names(vault) == before
    assert doctor(vault, vault_db).problems == 0


def test_a_move_round_trips_and_undo_puts_it_back(
    dovecot: DovecotContractServer, cache: sqlite3.Connection
) -> None:
    """The mail reaches the other folder with its bytes, and ``u`` moves it back by COPYUID."""
    copy = first(cache)
    with open_writable_session(dovecot.user) as writer:
        done = move_messages(writer, cache, [copy], SENT)
        assert done.how == "move"
        assert copy.uid not in uids(dovecot, "INBOX")
        moved = done.new_uids[copy.uid]
        assert moved in uids(dovecot, "Sent")
        with dovecot.connect() as reader:
            reader.examine("Sent")
            assert reader.fetch_messages([moved])[0].data == note(1)
        undo(writer, cache, done.undo)
    assert uids(dovecot, "Sent") == []
    assert len(uids(dovecot, "INBOX")) == 3


def test_a_plain_delete_round_trips_and_undo_brings_it_back(
    dovecot: DovecotContractServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A delete moves the mail to Dovecot's Trash, writes it down with the UID it got there,
    and ``u`` brings it back from Trash by that UID (D9, invariant 1)."""
    copy = first(cache)
    with open_writable_session(dovecot.user) as writer:
        done = plain_delete(writer, cache, vault, vault_db, [copy], TRASH)
        assert copy.uid not in uids(dovecot, "INBOX")
        ((folder, uid, trash, trash_uid, in_vault, flags),) = vault_db.execute(
            "SELECT folder, uid, trash_folder, trash_uid, in_vault, flags FROM deleted_mail"
        ).fetchall()
        assert (folder, uid, trash, in_vault) == ("INBOX", copy.uid, "Trash", 0)
        assert trash_uid in uids(dovecot, "Trash")
        assert json.loads(flags) == sorted(copy.flags)
        undo(writer, cache, done.undo, vault=vault, vault_db=vault_db)
    assert uids(dovecot, "Trash") == []
    assert len(uids(dovecot, "INBOX")) == 3
    ((undone,),) = vault_db.execute("SELECT undone_at FROM deleted_mail").fetchall()
    assert undone is not None


def test_append_reports_the_new_uid(dovecot: DovecotContractServer) -> None:
    """APPEND adds the message with its flags and date, and Dovecot's UIDPLUS names its UID."""
    with open_writable_session(dovecot.user) as writer:
        result = append_message(writer, "Sent", PLAIN, flags=["\\Seen"], internal_date=WHEN)
        assert result.uid is not None
        # Dovecot can report a UIDVALIDITY here other than the one the next SELECT gives for a
        # folder its APPEND created, so the UID is what counts; a caller checks the validity.
        assert result.uidvalidity is not None and result.uidvalidity > 0
    with dovecot.connect() as reader:
        reader.examine("Sent")
        assert reader.search_all_uids() == [result.uid]
        assert reader.fetch_messages([result.uid])[0].data == PLAIN
        assert reader.fetch_flags([result.uid])[0].flags == frozenset({"\\Seen"})
        assert reader.fetch_headers([result.uid])[0].internal_date == WHEN


def test_a_plain_expunge_is_refused_on_dovecot(dovecot: DovecotContractServer) -> None:
    """Dovecot has MOVE, so a move is one UID MOVE; the wire guard refuses a plain EXPUNGE
    either way, with a folder open read-write, where imaplib would have sent one (D9,
    invariant 2)."""
    from mail_archive.core.imap_guard import ReadOnlyViolation

    # Not in a `with` block: once the guard has refused a command it sends nothing more, so
    # the LOGOUT a `with` block makes would raise on the way out. The session is dropped
    # instead, as a session whose code was refused is never trusted again.
    writer = open_writable_session(dovecot.user)
    try:
        assert "MOVE" in writer.capabilities()
        assert writer.why_no_move() is None
        writer.select("INBOX")
        with pytest.raises(ReadOnlyViolation, match="UID EXPUNGE"):
            writer._client.expunge()
    finally:
        writer.abort()
