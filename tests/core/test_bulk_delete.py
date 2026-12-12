"""Bulk Delete's step against the fake server (#15): a plain delete by UID, in the account's
mode, written down in the deleted-mail bin (D9, invariant 1); and its dry run, which counts what
it takes."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mail_archive.core import bin as vault_bin
from mail_archive.core.body_cache import BodyCache
from mail_archive.core.clearing import Remover, delete_plainly, trash_folder
from mail_archive.core.db import CACHE, connect
from mail_archive.core.jobs import EXPUNGE, TRASH, plan_plain_delete, selected_ids
from mail_archive.core.listing import SERVER
from mail_archive.core.state import Place, attach_vault
from mail_archive.core.vault import Vault, open_vault
from mail_archive.core.writes import ServerCopy, server_copy
from mail_archive.demo.fake_server import FakeImapServer
from tests.archiving import ACCOUNT, archive, sync
from tests.core.test_archive_delete import contents, vault_states, written_by_writers
from tests.messages import note

WHEN = datetime(2026, 9, 24, 7, 30, tzinfo=UTC)
NOW = datetime(2026, 10, 1, 12, tzinfo=UTC)


@pytest.fixture
def cache(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """An empty header cache."""
    with closing(connect(tmp_path / "cache.db", CACHE)) as connection:
        yield connection


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    """A new, empty vault."""
    return open_vault(tmp_path / "vault", create=True)


@pytest.fixture
def vault_db(vault: Vault) -> Iterator[sqlite3.Connection]:
    """The vault's vault.db."""
    with closing(vault.open_db()) as connection:
        yield connection


def server_with(messages: int) -> FakeImapServer:
    """A plain server: notes in INBOX, a day apart, and a Trash folder."""
    server = FakeImapServer()
    server.add_folder("Trash", special_use="\\Trash")
    for number in range(messages):
        server.add_message("INBOX", note(number), internal_date=WHEN + timedelta(days=number))
    return server


def copies(cache: sqlite3.Connection, vault: Vault, **select: object) -> list[ServerCopy]:
    """The server copies Bulk Delete takes for a selection, as its job reads them."""
    with attach_vault(cache, vault):
        found = [
            server_copy(cache, SERVER, row)
            for row in selected_ids(cache, ACCOUNT, folder="INBOX", **select)  # type: ignore[arg-type]
        ]
    return [copy for copy in found if copy is not None]


def deleted_rows(vault_db: sqlite3.Connection) -> list[tuple[object, ...]]:
    """Each deleted-mail row: its folder, UID, Trash folder and UID, and whether in the vault."""
    return vault_db.execute(
        "SELECT folder, uid, trash_folder, trash_uid IS NOT NULL, in_vault FROM deleted_mail "
        "ORDER BY uid"
    ).fetchall()


def test_trash_mode_moves_the_batch_to_trash_and_writes_each_down(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """With one of three messages archived, all three go to Trash by one UID MOVE, confirmed by
    UID SEARCH, each with a deleted-mail row naming its Trash UID; no job is journaled, and the
    archived one reads "server copy in Trash"."""
    server = server_with(3)
    sync(server, cache)
    archive(server, cache, vault, vault_db, select={"ids": [1]})
    server.calls.clear()
    batch = copies(cache, vault)
    with server.connect_writable() as writer, attach_vault(cache, vault):
        remover = Remover(writer, cache, ACCOUNT, server_delete=TRASH, trash="Trash")
        done = delete_plainly(remover, cache, vault, vault_db, batch, bodies=None, now=NOW)
    assert (done.deleted, done.in_vault, done.left, done.absent) == (3, 1, {}, 0)
    assert contents(server, "INBOX") == {}
    assert len(contents(server, "Trash")) == 3
    assert written_by_writers(server) == [
        "SELECT",
        "UID SEARCH",
        "UID MOVE",
        "UID SEARCH",
        "LOGOUT",
    ]
    assert deleted_rows(vault_db) == [
        ("INBOX", 1, "Trash", 1, 1),
        ("INBOX", 2, "Trash", 1, 0),
        ("INBOX", 3, "Trash", 1, 0),
    ]
    assert vault_db.execute("SELECT kind FROM jobs").fetchall() == [("archive",)]
    (state,) = vault_states(cache, vault)
    assert state.place is Place.IN_VAULT and state.detail.value == "server copy in Trash"
    present = cache.execute("SELECT count(*) FROM server_messages WHERE present = 1 AND uid < 9")
    assert present.fetchone() == (3,)  # Trash's three rows, which the header cache now lists.


def test_expunge_mode_takes_only_the_batch_off_and_its_vault_copy_reads_only_copy(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """UID STORE \\Deleted then UID EXPUNGE of the batch's UIDs alone: another client's message
    flagged \\Deleted stays, nothing goes to Trash, the rows name no Trash, and the archived
    message reads only copy at once (D9, invariant 3)."""
    server = server_with(2)
    other = server.add_message(
        "INBOX", note(9), flags={"\\Deleted"}, internal_date=WHEN + timedelta(days=30)
    )
    sync(server, cache)
    archive(server, cache, vault, vault_db, select={"ids": [1]})
    server.calls.clear()
    batch = copies(cache, vault, before=WHEN + timedelta(days=5))
    assert [copy.uid for copy in batch] == [1, 2]
    with server.connect_writable() as writer, attach_vault(cache, vault):
        remover = Remover(writer, cache, ACCOUNT, server_delete=EXPUNGE, trash=None)
        done = delete_plainly(remover, cache, vault, vault_db, batch, bodies=None, now=NOW)
    assert (done.deleted, done.in_vault) == (2, 1)
    assert list(contents(server, "INBOX")) == [other]
    assert contents(server, "Trash") == {}
    assert written_by_writers(server) == [
        "SELECT",
        "UID SEARCH",
        "UID STORE",
        "UID EXPUNGE",
        "UID SEARCH",
        "LOGOUT",
    ]
    assert deleted_rows(vault_db) == [("INBOX", 1, None, 0, 1), ("INBOX", 2, None, 0, 0)]
    (state,) = vault_states(cache, vault)
    assert state.place is Place.ONLY_COPY


def test_a_folder_renumbered_since_the_rows_were_read_has_nothing_deleted(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A batch read under another UIDVALIDITY than the folder's now sends no delete, and
    nothing is written down: its UIDs may name other mail."""
    server = server_with(2)
    sync(server, cache)
    batch = copies(cache, vault)
    server.reset_uidvalidity("INBOX")
    server.calls.clear()
    with server.connect_writable() as writer, attach_vault(cache, vault):
        remover = Remover(writer, cache, ACCOUNT, server_delete=TRASH, trash="Trash")
        done = delete_plainly(remover, cache, vault, vault_db, batch, bodies=None, now=NOW)
    assert done.deleted == 0 and set(done.left) == {1, 2}
    assert "renumbered" in done.left[1]
    assert written_by_writers(server) == ["SELECT", "LOGOUT"]
    assert deleted_rows(vault_db) == []


def test_a_batch_of_two_folders_is_refused(cache: sqlite3.Connection, vault: Vault) -> None:
    """A batch is of one folder under one UIDVALIDITY, as each command names one."""
    server = server_with(1)
    server.add_message("Trash", note(5), internal_date=WHEN)
    sync(server, cache)
    with attach_vault(cache, vault):
        rows = [server_copy(cache, SERVER, row) for row in selected_ids(cache, ACCOUNT)]
    mixed = [copy for copy in rows if copy is not None]
    assert {copy.folder for copy in mixed} == {"INBOX", "Trash"}
    with server.connect_writable() as writer, closing(vault.open_db()) as vault_db:
        remover = Remover(writer, cache, ACCOUNT, server_delete=TRASH, trash="Trash")
        with pytest.raises(ValueError, match="one folder"):
            delete_plainly(remover, cache, vault, vault_db, mixed, bodies=None, now=NOW)


def test_cached_mail_never_archived_leaves_its_bytes_in_the_vault_bin(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection, tmp_path: Path
) -> None:
    """A message the On Demand cache holds, which was never archived, keeps a copy of its bytes
    in the vault bin, linked from its deleted-mail row, as ``#``'s plain delete keeps it."""
    server = server_with(1)
    sync(server, cache)
    (copy,) = copies(cache, vault)
    bodies = BodyCache(tmp_path / "bodies", limit=2**20)
    bodies.put(ACCOUNT, "INBOX", copy.uidvalidity, copy.uid, note(0))
    with server.connect_writable() as writer, attach_vault(cache, vault):
        remover = Remover(writer, cache, ACCOUNT, server_delete=TRASH, trash="Trash")
        done = delete_plainly(remover, cache, vault, vault_db, [copy], bodies=bodies, now=NOW)
    assert (done.deleted, done.kept) == (1, 1)
    (entry,) = vault_db.execute("SELECT bin_entry FROM deleted_mail").fetchone()
    assert entry is not None
    assert [each.id for each in vault_bin.entries(vault_db)] == [entry]


def test_the_dry_run_counts_what_the_delete_takes(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The dry run counts every message the selection matches, mail removed from the vault
    among them, which a plain delete takes too, with its size on the server, and how many the
    vault holds, by the List's own test; it changes nothing."""
    server = server_with(4)
    sync(server, cache)
    archive(server, cache, vault, vault_db, select={"ids": [1, 2]})
    (copy,) = [each for each in copies(cache, vault) if each.uid == 2]
    assert copy.vault_row is not None
    vault_bin.remove(vault, vault_db, copy.vault_row, now=NOW)
    sizes = cache.execute("SELECT sum(size) FROM server_messages").fetchone()[0]
    with attach_vault(cache, vault):
        plan = plan_plain_delete(cache, ACCOUNT, folder="INBOX")
        later = plan_plain_delete(cache, ACCOUNT, folder="INBOX", after=WHEN + timedelta(days=2))
    assert (plan.messages, plan.size, plan.in_vault, plan.not_in_vault) == (4, sizes, 1, 3)
    assert (later.messages, later.in_vault) == (2, 0)
    assert plan_plain_delete(cache, ACCOUNT, folder="INBOX").in_vault == 0  # No vault attached.
    assert trash_folder(cache, ACCOUNT) == "Trash"
    assert contents(server, "INBOX") and deleted_rows(vault_db) == []
