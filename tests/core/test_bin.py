"""The vault bin (#33): removing vault files to it, restoring them, purging them, and settling
the moves a crash cut short. Every message comes from ``tests.messages``; none is real mail."""

import contextlib
import dataclasses
import errno
import hashlib
import itertools
import json
import os
import shutil
import sqlite3
import stat
import threading
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mail_archive.core import bin as vault_bin
from mail_archive.core import vault as vault_module
from mail_archive.core.bin import HELD, MOVING, PURGING, RESTORING, BinError, Reason, Step
from mail_archive.core.db import CACHE, connect, transaction
from mail_archive.core.vault import (
    BIN,
    LOCAL,
    MAILDIR,
    MARKER,
    Vault,
    doctor,
    open_vault,
    rebuild_index,
)
from mail_archive.demo.fake_server import FakeImapServer
from tests.archiving import archive, sync
from tests.conftest import at_once
from tests.messages import note

WHEN = datetime(2026, 9, 24, 7, 30, tzinfo=UTC)

#: The time the tests' purges run at.
NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)

RETENTION = timedelta(days=30)


class Crash(BaseException):
    """The process dying at a point a test picks: nothing after it runs, no handler included."""


def crash(*args: object, **options: object) -> None:
    """Die here."""
    raise Crash


def records_only(unlink: Callable[..., None]) -> Callable[..., None]:
    """A tripwire on the bin's delete calls that lets through only the delete of an entry's
    record beside its file, or of one left part-written (#130), which aren't vault files: any
    other delete dies.

    Args:
        unlink: The real delete call, taken before it is patched.
    """

    def deleting(path: str, *, dir_fd: int | None = None) -> None:
        if path not in (vault_bin.RECORD, vault_bin._RECORD_TEMPORARY):
            raise Crash
        unlink(path, dir_fd=dir_fd)

    return deleting


@pytest.fixture
def cache(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """An empty header cache.

    Yields:
        Its connection.
    """
    connection = connect(tmp_path / "cache.db", CACHE)
    yield connection
    connection.close()


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    """A new, empty vault.

    Returns:
        The vault.
    """
    return open_vault(tmp_path / "vault", create=True)


@pytest.fixture
def vault_db(vault: Vault) -> Iterator[sqlite3.Connection]:
    """The vault's vault.db.

    Yields:
        Its connection.
    """
    connection = vault.open_db()
    yield connection
    connection.close()


@pytest.fixture
def server() -> FakeImapServer:
    """A plain IMAP server with three notes in INBOX, and an Archive folder.

    Returns:
        The server.
    """
    server = FakeImapServer()
    server.add_folder("Archive")
    server.add_folder("Trash", special_use="\\Trash")
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    return server


@pytest.fixture
def archived(
    server: FakeImapServer, cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> FakeImapServer:
    """The server, synced and archived: three vault files, one per note.

    Returns:
        The server.
    """
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    return server


def rows(vault_db: sqlite3.Connection, sql: str, *args: object) -> list[tuple]:
    """Read rows of vault.db."""
    return vault_db.execute(sql, args).fetchall()


def message_rows(vault_db: sqlite3.Connection) -> list[int]:
    """Every messages row's id, in order."""
    return [row for (row,) in rows(vault_db, "SELECT id FROM messages ORDER BY id")]


def file_of(vault: Vault, vault_db: sqlite3.Connection, message_row: int) -> Path:
    """The vault file a messages row records."""
    ((account, path, name),) = rows(
        vault_db,
        "SELECT m.account, f.path, m.file_name FROM messages m "
        "JOIN folders f ON f.id = m.folder_id WHERE m.id = ?",
        message_row,
    )
    return vault.root / MAILDIR / account / path / "cur" / name


def links(vault_db: sqlite3.Connection) -> list[tuple]:
    """Each journal item, with the vault copy it links."""
    return rows(vault_db, "SELECT id, folder, uid, message FROM job_items ORDER BY id")


def records(vault_db: sqlite3.Connection) -> list[tuple]:
    """Each record of mail removed from the vault (#124): its entry, folder, UID and X-GM-MSGID."""
    return rows(
        vault_db,
        "SELECT entry, segments, uidvalidity, uid, gm_msgid FROM removed_mail ORDER BY id",
    )


def record_of(vault: Vault, entry: vault_bin.Entry) -> dict[str, object]:
    """What the record beside an entry's file says (#130)."""
    return json.loads((vault.root / BIN / str(entry.id) / vault_bin.RECORD).read_bytes())


def cached_id(cache: sqlite3.Connection, entry: vault_bin.Entry) -> int:
    """The header cache's row of the server copy a bin entry's file stood for, as the TUI names
    a message to archive it by hand (#124). Only for a folder at the top level."""
    assert entry.message is not None
    folder = entry.path.split("/")[2]  # Maildir/<account>/<folder>/cur/<file name>
    ((row,),) = rows(
        cache,
        "SELECT m.id FROM server_messages m JOIN folders f ON f.id = m.folder_id "
        "WHERE f.account = ? AND f.name = ? AND m.uidvalidity = ? AND m.uid = ?",
        entry.account,
        folder,
        entry.message["uidvalidity"],
        entry.message["uid"],
    )
    return row


# --- Removing and restoring -------------------------------------------------------------------


def test_removing_then_restoring_gives_back_the_same_bytes_and_row(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A removed file waits in the bin under its path in the vault, and its row leaves
    messages with it; restoring it puts back the same bytes, the same row under its id, and
    the journal's link to it (acceptance criterion 1)."""
    row = message_rows(vault_db)[0]
    path = file_of(vault, vault_db, row)
    data = path.read_bytes()
    before = rows(vault_db, "SELECT * FROM messages WHERE id = ?", row)
    journal = links(vault_db)

    entry = vault_bin.remove(vault, vault_db, row, now=NOW)

    assert not path.exists()
    assert entry.state == HELD and entry.reason is Reason.REMOVED
    assert entry.path == path.relative_to(vault.root).as_posix()
    assert entry.location == f"{BIN}/{entry.id}/{entry.path}"
    assert (vault.root / entry.location).read_bytes() == data
    assert (entry.size, entry.removed_at) == (len(data), int(NOW.timestamp()))
    assert rows(vault_db, "SELECT * FROM messages WHERE id = ?", row) == []
    assert all(message != row for *_, message in links(vault_db))
    assert entry.message is not None and entry.message["id"] == row
    assert entry.links == tuple(item for item, *_, message in journal if message == row)
    assert doctor(vault, vault_db).problems == 0

    restored = vault_bin.restore(vault, vault_db, entry.id)

    assert restored.message_row == row
    assert path.read_bytes() == data
    assert rows(vault_db, "SELECT * FROM messages WHERE id = ?", row) == before
    assert links(vault_db) == journal
    assert vault_bin.entries(vault_db) == []
    assert not (vault.root / BIN / str(entry.id)).exists()
    assert doctor(vault, vault_db).problems == 0


def test_a_gmail_copy_comes_back_from_the_bin_with_its_conversation(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A Gmail copy's row keeps its X-GM-THRID in the bin, as it keeps every column, so a
    restored copy threads into its conversation once Gmail has dropped the message (#157)."""
    server = FakeImapServer(gmail=True)
    server.add_message("INBOX", note(0), gm_msgid=101, gm_thrid=7, internal_date=WHEN)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    ((row, thrid),) = rows(vault_db, "SELECT id, gm_thrid FROM messages")
    assert thrid == 7

    entry = vault_bin.remove(vault, vault_db, row, now=NOW)

    assert entry.message is not None and entry.message["gm_thrid"] == 7
    vault_bin.restore(vault, vault_db, entry.id)
    assert rows(vault_db, "SELECT id, gm_msgid, gm_thrid FROM messages") == [(row, 101, 7)]


def test_a_file_that_holds_several_copies_is_removed_and_restored_for_all_of_them(
    server: FakeImapServer, cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A file that holds the same bytes for a copy in another folder (D2) leaves the vault for
    both: the journal's items link nothing while it is in the bin, and link it again once it
    is restored."""
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    server.add_message("Archive", note(0), internal_date=WHEN + timedelta(days=1))
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    ((row,),) = rows(
        vault_db, "SELECT message FROM job_items WHERE folder = 'Archive' AND state = 'done'"
    )
    linked = [item for item, folder, _, message in links(vault_db) if message == row]
    assert len(linked) == 2

    entry = vault_bin.remove(vault, vault_db, row, now=NOW)

    assert entry.links == tuple(linked)
    assert rows(vault_db, "SELECT count(*) FROM job_items WHERE message = ?", row) == [(0,)]

    vault_bin.restore(vault, vault_db, entry.id)

    assert [item for item, *_, message in links(vault_db) if message == row] == linked


def test_removing_records_every_server_copy_the_file_stood_for(
    server: FakeImapServer, cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A removal records each server copy its file stood for (#124), under the entry it made,
    so that no archive of their folders saves them again; restoring drops every record."""
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    server.add_message("Archive", note(0), internal_date=WHEN + timedelta(days=1))
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    ((row,),) = rows(
        vault_db, "SELECT message FROM job_items WHERE folder = 'Archive' AND state = 'done'"
    )
    assert records(vault_db) == []

    entry = vault_bin.remove(vault, vault_db, row, now=NOW)

    # Each copy under its own folder's UIDVALIDITY, which the fake server gives per folder.
    folders = dict(rows(cache, "SELECT name, uidvalidity FROM folders WHERE account = 'work'"))
    assert {found[:4] for found in records(vault_db)} == {
        (entry.id, '["INBOX"]', folders["INBOX"], 1),
        (entry.id, '["Archive"]', folders["Archive"], 1),
    }
    assert all(gm_msgid is None for *_, gm_msgid in records(vault_db))

    vault_bin.restore(vault, vault_db, entry.id)

    assert records(vault_db) == []


def test_purging_an_entry_keeps_the_record_of_its_removal(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The record outlives the bin's purge of the entry, so mail removed long ago still isn't
    archived again (#124)."""
    entry = vault_bin.remove(vault, vault_db, message_rows(vault_db)[0], now=NOW)
    before = records(vault_db)
    assert len(before) == 1

    report = vault_bin.purge(vault, vault_db, older_than=timedelta(0), now=NOW)

    assert [each.id for each in report.purged] == [entry.id]
    assert vault_bin.entries(vault_db) == []
    assert records(vault_db) == before


def test_a_row_whose_id_was_taken_meanwhile_comes_back_under_a_new_one(
    archived: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A message archived while the newest row was in the bin may take its id; restoring then
    gives the row a new one, every other column as it was, and links the journal to it."""
    row = message_rows(vault_db)[-1]
    before = rows(vault_db, "SELECT * FROM messages WHERE id = ?", row)
    entry = vault_bin.remove(vault, vault_db, row, now=NOW)
    archived.expunge("INBOX", [3])  # Else the next archive takes it again.
    archived.add_message("INBOX", note(7), internal_date=WHEN)
    sync(archived, cache)
    archive(archived, cache, vault, vault_db)
    assert message_rows(vault_db)[-1] == row  # Taken by the new message.

    restored = vault_bin.restore(vault, vault_db, entry.id)

    assert restored.message_row is not None and restored.message_row != row
    (after,) = rows(vault_db, "SELECT * FROM messages WHERE id = ?", restored.message_row)
    assert after[1:] == before[0][1:]
    assert [item for item, *_, message in links(vault_db) if message == restored.message_row] == [
        *entry.links
    ]


def test_restoring_is_refused_while_the_vault_holds_the_message_again(
    archived: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """Mail archived by hand after it was removed is in the vault again: restoring refuses, and
    changes nothing, the entry still in the bin and the new file as it was."""
    row = message_rows(vault_db)[0]
    path = file_of(vault, vault_db, row)
    entry = vault_bin.remove(vault, vault_db, row, now=NOW)
    sync(archived, cache)
    archive(archived, cache, vault, vault_db, select={"ids": [cached_id(cache, entry)]})
    assert path.exists()
    before = rows(vault_db, "SELECT * FROM messages")

    with pytest.raises(BinError, match="again"):
        vault_bin.restore(vault, vault_db, entry.id)

    assert vault_bin.entries(vault_db) == [entry]
    assert (vault.root / entry.location).is_file()
    assert rows(vault_db, "SELECT * FROM messages") == before


def test_restoring_is_refused_while_another_file_holds_the_same_bytes(
    archived: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """The vault holds one file for the same bytes (D2): once another folder's copy has been
    archived to a file of its own, the removed file can't come back beside it."""
    row = message_rows(vault_db)[0]
    data = file_of(vault, vault_db, row).read_bytes()
    entry = vault_bin.remove(vault, vault_db, row, now=NOW)
    archived.add_message("Archive", data, internal_date=WHEN)
    archived.expunge("INBOX", [1])
    sync(archived, cache)
    archive(archived, cache, vault, vault_db)

    with pytest.raises(BinError, match="same bytes"):
        vault_bin.restore(vault, vault_db, entry.id)

    assert vault_bin.entries(vault_db) == [entry]


def test_restoring_an_entry_that_isnt_there_is_refused(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """An id the bin doesn't have is named."""
    with pytest.raises(BinError, match="no entry 7"):
        vault_bin.restore(vault, vault_db, 7)


def test_put_finds_the_record_of_a_folder_a_disk_spells_decomposed(
    server: FakeImapServer, cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """HFS+, exFAT and FAT32 list a composed name decomposed: put() given that spelling still
    takes the file's row along, and restoring puts both back."""
    server.add_folder("Café")
    server.add_message("Café", note(5), internal_date=WHEN)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    ((row,),) = rows(
        vault_db,
        "SELECT m.id FROM messages m JOIN folders f ON f.id = m.folder_id WHERE f.name = 'Café'",
    )
    path = file_of(vault, vault_db, row)
    before = rows(vault_db, "SELECT * FROM messages WHERE id = ?", row)
    decomposed = unicodedata.normalize("NFD", path.relative_to(vault.root).as_posix())
    assert decomposed != path.relative_to(vault.root).as_posix()
    if not (vault.root / decomposed).exists():  # A disk that tells the two apart, as Linux's.
        os.rename(path.parents[1], vault.root / Path(decomposed).parents[1])

    entry = vault_bin.put(vault, vault_db, decomposed, Reason.REMOVED, now=NOW)

    assert entry.message_row == row
    assert rows(vault_db, "SELECT * FROM messages WHERE id = ?", row) == []
    # The record keeps the folder's levels composed, as an archive's selection keys them (#124).
    assert [segments for _, segments, *_ in records(vault_db)] == [
        unicodedata.normalize("NFC", '["Café"]')
    ]
    vault_bin.restore(vault, vault_db, entry.id)
    assert rows(vault_db, "SELECT * FROM messages WHERE id = ?", row) == before
    assert (vault.root / decomposed).read_bytes() == note(5)


def test_a_draft_revision_moves_in_and_out_with_no_record(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """put() takes any message file of the vault, such as a superseded draft revision (#20),
    by its absolute path, with no row in messages."""
    draft = vault.root / LOCAL / "work" / "Drafts" / "cur" / "L0123456789abcdef:2,D.eml"
    draft.parent.mkdir(parents=True)
    draft.write_bytes(note(5))

    entry = vault_bin.put(vault, vault_db, draft, Reason.DRAFT, note={"draft": "x1", "rev": 2})

    assert not draft.exists()
    assert (entry.reason, entry.account, entry.message_row) == (Reason.DRAFT, "work", None)
    assert entry.note == {"draft": "x1", "rev": 2}
    assert records(vault_db) == []  # No server copy to keep an archive from saving (#124).

    assert vault_bin.restore(vault, vault_db, entry.id).message_row is None
    assert draft.read_bytes() == note(5)


def test_put_bytes_keeps_a_copy_that_restoring_puts_at_its_path(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A deleted message's bytes (#9) are written into the bin, read back, and kept as an entry
    of their own, which restoring puts at the path it was given."""
    path = "Maildir/work/INBOX/cur/1700000001-9:2,S.eml"

    entry = vault_bin.put_bytes(
        vault, vault_db, note(9), path=path, note={"folder": "INBOX", "uid": 9}, now=NOW
    )

    assert entry.written and entry.reason is Reason.DELETED and entry.state == HELD
    assert entry.note == {"folder": "INBOX", "uid": 9}
    assert (vault.root / entry.location).read_bytes() == note(9)

    vault_bin.restore(vault, vault_db, entry.id)

    assert (vault.root / path).read_bytes() == note(9)


@pytest.mark.parametrize(
    "path",
    [
        "vault.db",
        MARKER,
        "Maildir/work/INBOX/cur",
        "Maildir/work/INBOX/new/1-1:2,.eml",
        "Maildir/../vault.db/cur/x",
        "Maildir/work/./INBOX/cur/1-1:2,.eml",
        f"{BIN}/1/Maildir/work/INBOX/cur/1-1:2,.eml",
        "Maildir//work/cur/1-1:2,.eml",
    ],
)
def test_only_a_message_file_of_the_vault_goes_into_the_bin(
    path: str, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """vault.db, the marker, a directory, a file outside a folder's cur/, a path that climbs
    out of the vault or names the bin are all refused, and nothing moves."""
    with pytest.raises(BinError, match="isn't the path of a message file"):
        vault_bin.put(vault, vault_db, path, Reason.REMOVED)
    with pytest.raises(BinError, match="isn't the path of a message file"):
        vault_bin.put_bytes(vault, vault_db, b"x", path=path)
    assert vault_bin.entries(vault_db) == []
    assert (vault.root / "vault.db").is_file() and (vault.root / MARKER).is_file()


def test_nothing_moves_through_a_symbolic_link(
    tmp_path: Path, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A folder directory, or a file, that is a symbolic link isn't the vault's: nothing is
    moved through it, or out of the place it points to, and a path outside the vault is
    refused."""
    outside = tmp_path / "outside" / "cur"
    outside.mkdir(parents=True)
    (outside / "1-1:2,.eml").write_bytes(note(1))
    account = vault.root / MAILDIR / "work"
    account.mkdir(parents=True)
    (account / "Linked").symlink_to(outside.parent)
    (account / "INBOX" / "cur").mkdir(parents=True)
    (account / "INBOX" / "cur" / "2-2:2,.eml").symlink_to(outside / "1-1:2,.eml")

    for path in ("Maildir/work/Linked/cur/1-1:2,.eml", "Maildir/work/INBOX/cur/2-2:2,.eml"):
        with pytest.raises(BinError, match="symbolic link|isn't a regular file"):
            vault_bin.put(vault, vault_db, path, Reason.REMOVED)
    with pytest.raises(BinError, match="isn't in the vault"):
        vault_bin.put(vault, vault_db, outside / "1-1:2,.eml", Reason.REMOVED)
    assert (outside / "1-1:2,.eml").read_bytes() == note(1)
    assert vault_bin.entries(vault_db) == []


def test_an_id_whose_directory_a_lost_vault_db_left_is_passed_over(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A vault.db made again starts its ids at 1, while .bin/ may hold the old one's: an id
    whose directory is there is never given, and that directory is left as it is."""
    stale = vault.root / BIN / "1" / "kept.txt"
    stale.parent.mkdir(parents=True)
    stale.write_text("left by an earlier vault.db")

    entry = vault_bin.remove(vault, vault_db, message_rows(vault_db)[0], now=NOW)

    assert entry.id == 2
    assert stale.read_text() == "left by an earlier vault.db"


# --- Purging ----------------------------------------------------------------------------------


def test_a_purge_deletes_only_the_entries_that_have_waited_the_retention_period(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """An entry removed 30 days ago to the second is due under a 30-day retention, an older
    one too, oldest first, and one removed a second later isn't (acceptance criterion 2)."""
    young, due, old = (
        vault_bin.remove(vault, vault_db, row, now=NOW - age)
        for row, age in zip(
            message_rows(vault_db),
            (RETENTION - timedelta(seconds=1), RETENTION, RETENTION + timedelta(days=15)),
            strict=True,
        )
    )
    assert vault_bin.due(vault_db, older_than=RETENTION, now=NOW) == 2

    report = vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW)

    assert [entry.id for entry in report.purged] == [old.id, due.id]
    assert report.bytes == old.size + due.size and not report.failed and report.left == 0
    assert vault_bin.entries(vault_db) == [young]
    assert (vault.root / young.location).is_file()
    assert sorted(path.name for path in (vault.root / BIN).iterdir()) == [str(young.id)]
    assert vault_bin.due(vault_db, older_than=RETENTION, now=NOW) == 0


def test_a_purge_stops_at_its_deadline_and_leaves_the_rest(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A deadline already passed, or a stop asked for, starts no entry: they wait for the next
    purge, counted as left."""
    for row in message_rows(vault_db):
        vault_bin.remove(vault, vault_db, row, now=NOW - RETENTION)
    stop = threading.Event()
    stop.set()

    late = vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW, deadline=0.0)
    stopped = vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW, stop=stop)

    assert (late.purged, late.left) == ([], 3)
    assert (stopped.purged, stopped.left) == ([], 3)
    assert len(vault_bin.entries(vault_db)) == 3


def test_a_negative_retention_is_refused(vault: Vault, vault_db: sqlite3.Connection) -> None:
    """A purge never reaches into the future."""
    with pytest.raises(ValueError, match="negative"):
        vault_bin.purge(vault, vault_db, older_than=timedelta(days=-1))


def test_a_purge_never_deletes_anything_outside_the_bin(
    tmp_path: Path, archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Tripwires: an entry whose file is a symbolic link to a file outside the vault, one whose
    directory in the bin is a link to a directory outside it, and one whose recorded path climbs
    out, are each left as they are, and reported; every tripwire keeps its bytes, and the vault's
    own files theirs (acceptance criterion 2)."""
    files = message_rows(vault_db)
    kept = file_of(vault, vault_db, files[0])
    linked, through = (
        vault_bin.remove(vault, vault_db, row, now=NOW - RETENTION) for row in files[1:]
    )
    climbing = vault_bin.put_bytes(
        vault, vault_db, note(6), path="Maildir/work/INBOX/cur/9-9:2,.eml", now=NOW - RETENTION
    )
    outside = tmp_path / "outside"
    tripwires = {}
    for entry in (linked, through):
        wire = outside / str(entry.id) / entry.path
        wire.parent.mkdir(parents=True)
        wire.write_bytes(b"tripwire " + str(entry.id).encode())
        tripwires[wire] = wire.read_bytes()
    in_bin = vault.root / linked.location
    in_bin.unlink()
    in_bin.symlink_to(outside / str(linked.id) / linked.path)
    top = vault.root / BIN / str(through.id) / MAILDIR
    os.rename(top, tmp_path / "moved-aside")
    top.symlink_to(outside / str(through.id) / MAILDIR)
    with transaction(vault_db):
        vault_db.execute(
            "UPDATE bin SET path = ? WHERE id = ?",
            (f"Maildir/../../../outside/{linked.id}/{linked.path}", climbing.id),
        )
    unharmed = {path: path.read_bytes() for path in (kept, vault.root / MARKER, *tripwires)}

    report = vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW)

    assert report.purged == []
    assert sorted(entry.id for entry, _ in report.failed) == sorted(
        entry.id for entry in (linked, through, climbing)
    )
    for path, data in unharmed.items():
        assert path.read_bytes() == data, f"{path} changed"
    assert (vault.root / linked.location).is_symlink()
    assert (vault.root / BIN / str(climbing.id) / climbing.path).read_bytes() == note(6)
    assert {entry.state for entry in vault_bin.entries(vault_db)} == {HELD}


def test_a_purge_never_follows_a_bin_that_is_a_link(
    tmp_path: Path, archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """.bin/ itself a symbolic link to a directory elsewhere: nothing there is deleted."""
    entry = vault_bin.remove(vault, vault_db, message_rows(vault_db)[0], now=NOW - RETENTION)
    elsewhere = tmp_path / "elsewhere"
    os.rename(vault.root / BIN, elsewhere)
    (vault.root / BIN).symlink_to(elsewhere)

    report = vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW)

    assert [failed.id for failed, _ in report.failed] == [entry.id]
    assert (elsewhere / str(entry.id) / entry.path).is_file()


# --- Settling what a crash cut short ----------------------------------------------------------


@pytest.mark.parametrize("where", ["before-the-rename", "after-the-rename"])
def test_a_removal_a_crash_cut_short_is_undone_or_finished(
    where: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """Between its two transactions, a removal is marked moving: the next bin operation undoes
    it while the file is still in the vault, and finishes it once the file is in the bin."""
    row = message_rows(vault_db)[0]
    path = file_of(vault, vault_db, row)
    data, before = path.read_bytes(), rows(vault_db, "SELECT * FROM messages")
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "_settle_now", lambda *args: None)  # Dead: nothing settles.
        point = "_make_directories" if where == "before-the-rename" else "fsync_directory"
        patch.setattr(vault_bin, point, crash)
        with pytest.raises(Crash):
            vault_bin.remove(vault, vault_db, row, now=NOW)
    (cut,) = vault_bin.entries(vault_db)
    assert cut.state == MOVING

    assert vault_bin.recover(vault, vault_db) == [cut]

    if where == "before-the-rename":
        assert vault_bin.entries(vault_db) == []
        assert path.read_bytes() == data
        assert rows(vault_db, "SELECT * FROM messages") == before
    else:
        (held,) = vault_bin.entries(vault_db)
        assert held.state == HELD and held.message is not None and held.message["id"] == row
        assert (vault.root / held.location).read_bytes() == data
        assert rows(vault_db, "SELECT * FROM messages WHERE id = ?", row) == []
    assert doctor(vault, vault_db).problems == 0


@pytest.mark.parametrize("where", ["before-the-rename", "after-the-rename"])
def test_a_restore_a_crash_cut_short_is_undone_or_finished(
    where: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """Between its two transactions, a restore is marked restoring: the next bin operation
    holds the entry again while its file is in the bin, and finishes once it is back."""
    row = message_rows(vault_db)[0]
    path = file_of(vault, vault_db, row)
    data, before = path.read_bytes(), rows(vault_db, "SELECT * FROM messages")
    entry = vault_bin.remove(vault, vault_db, row, now=NOW)
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "_settle_now", lambda *args: None)
        point = "_make_directories" if where == "before-the-rename" else "_put_back"
        patch.setattr(vault_bin, point, crash)
        with pytest.raises(Crash):
            vault_bin.restore(vault, vault_db, entry.id)
    assert vault_bin.entries(vault_db)[0].state == RESTORING

    vault_bin.recover(vault, vault_db)

    if where == "before-the-rename":
        assert vault_bin.entries(vault_db) == [entry]
        assert (vault.root / entry.location).read_bytes() == data
    else:
        assert vault_bin.entries(vault_db) == []
        assert path.read_bytes() == data
        assert rows(vault_db, "SELECT * FROM messages") == before
    assert doctor(vault, vault_db).problems == 0


def cut_short_purge(
    monkeypatch: pytest.MonkeyPatch,
    vault: Vault,
    vault_db: sqlite3.Connection,
    message_row: int,
    *,
    age: timedelta = RETENTION,
) -> vault_bin.Entry:
    """Remove a row's file and leave a purge of it between its two transactions.

    Returns:
        Its entry, as the purge marked it.
    """
    entry = vault_bin.remove(vault, vault_db, message_row, now=NOW - age)
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "_delete", crash)
        with pytest.raises(Crash):  # Of the whole bin, so that any entry is due.
            vault_bin.purge(vault, vault_db, older_than=timedelta(0), now=NOW)
    cut = vault_bin.entry(vault_db, entry.id)
    assert cut is not None and cut.state == PURGING
    return cut


@pytest.mark.parametrize("where", ["before-the-delete", "after-the-delete"])
def test_a_purge_a_crash_cut_short_is_held_back_or_ended(
    where: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """Between its two transactions, a purge is marked purging: the next bin operation holds
    the entry back while its file is whole in the bin, as a cut-short move with a whole file is
    held, rather than deleting it; once the file has gone, it ends the purge (#147)."""
    row = message_rows(vault_db)[0]
    cut = cut_short_purge(monkeypatch, vault, vault_db, row)
    data = (vault.root / cut.location).read_bytes()
    if where == "after-the-delete":
        (vault.root / cut.location).unlink()

    assert vault_bin.recover(vault, vault_db) == [cut]

    if where == "before-the-delete":
        (held,) = vault_bin.entries(vault_db)
        assert held.state == HELD and held.message_row == cut.message_row
        assert (vault.root / held.location).read_bytes() == data
    else:
        assert vault_bin.entries(vault_db) == []
        assert not (vault.root / BIN / str(cut.id)).exists()
    assert doctor(vault, vault_db).problems == 0


def test_the_next_purge_names_a_held_back_entry_and_not_an_unstarted_one(
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """The purge that reads a cut-short purge next holds its entry back, and names it so, apart
    from the entries it is starting on; both are deleted, as both are due (acceptance
    criterion 1)."""
    older, newer = message_rows(vault_db)[:2]
    # The unstarted entry goes in first: every bin operation settles, so a removal after the
    # purge was cut short would hold its entry back before this purge could name it.
    unstarted = vault_bin.remove(vault, vault_db, newer, now=NOW - RETENTION)
    cut = cut_short_purge(monkeypatch, vault, vault_db, older, age=RETENTION + timedelta(days=5))
    assert [each.state for each in vault_bin.entries(vault_db)] == [PURGING, HELD]

    report = vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW)

    assert [each.id for each in report.held_back] == [cut.id]
    assert [each.id for each in report.purged] == [cut.id, unstarted.id]
    assert (report.failed, report.unflushed, report.finished, report.left) == ([], [], [], 0)
    assert vault_bin.entries(vault_db) == []
    assert not (vault.root / BIN / str(cut.id)).exists()


def test_a_purge_held_back_before_it_is_due_waits_and_is_still_named(
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A purge of the whole bin that was cut short on an entry younger than the retention: the
    next purge under the retention holds it back, names it, and leaves it waiting, whole."""
    cut = cut_short_purge(
        monkeypatch, vault, vault_db, message_rows(vault_db)[0], age=timedelta(days=1)
    )
    data = (vault.root / cut.location).read_bytes()

    report = vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW)

    assert [each.id for each in report.held_back] == [cut.id]
    assert report.purged == []
    (held,) = vault_bin.entries(vault_db)
    assert held.state == HELD and (vault.root / held.location).read_bytes() == data


def test_restoring_an_entry_whose_purge_had_deleted_its_file_says_so(
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A purge cut short after its delete has nothing to put back: the restore ends that purge
    and says what became of the entry, rather than that the bin never had it (#147)."""
    cut = cut_short_purge(monkeypatch, vault, vault_db, message_rows(vault_db)[0])
    (vault.root / cut.location).unlink()

    with pytest.raises(BinError, match="there is nothing to put back"):
        vault_bin.restore(vault, vault_db, cut.id)

    assert vault_bin.entries(vault_db) == []
    assert not (vault.root / BIN / str(cut.id)).exists()
    assert not (vault.root / cut.path).exists()


def test_a_cut_short_purge_whose_file_cant_be_looked_at_is_left_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """Only a name found missing counts as nothing there: while the entry's place in the bin
    can't be looked at, its purge is neither held back nor ended, and nothing is deleted."""
    cut = cut_short_purge(monkeypatch, vault, vault_db, message_rows(vault_db)[0])
    data = (vault.root / cut.location).read_bytes()

    with monkeypatch.context() as patch:
        unreadable(patch, vault.root / BIN / str(cut.id), errno.EACCES)
        assert vault_bin.recover(vault, vault_db) == []
        report = vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW)

    assert (report.purged, report.held_back) == ([], [])
    assert [each.state for each in vault_bin.entries(vault_db)] == [PURGING]
    assert (vault.root / cut.location).read_bytes() == data

    assert vault_bin.recover(vault, vault_db) == [cut]
    assert [each.state for each in vault_bin.entries(vault_db)] == [HELD]


def unreadable(monkeypatch: pytest.MonkeyPatch, directory: Path, code: int) -> None:
    """Make nothing in a directory possible to look at, as a folder this user may not search
    (EACCES) or a failing disk (EIO) does: lstat() of anything in it fails so."""
    lstat = os.lstat

    def failing(path: str | Path, *args: object, **options: object) -> os.stat_result:
        if Path(os.fsdecode(path)).is_relative_to(directory):
            raise OSError(code, os.strerror(code), os.fsdecode(path))
        return lstat(path, *args, **options)

    monkeypatch.setattr(vault_bin.os, "lstat", failing)


@pytest.mark.parametrize("code", [errno.EACCES, errno.EIO], ids=["EACCES", "EIO"])
@pytest.mark.parametrize("move", ["removal", "restore"])
def test_a_move_whose_file_cant_be_looked_at_is_left_as_it_is(
    move: str,
    code: int,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """Only a name found missing is taken as nothing there. While the place a crash left a
    move's file can't be looked at, the move is neither finished nor undone, and the purge leaves
    its entry alone; once it can be, the next bin operation settles it by where the file is."""
    row = message_rows(vault_db)[0]
    path = file_of(vault, vault_db, row)
    data, before = path.read_bytes(), rows(vault_db, "SELECT * FROM messages")
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "_settle_now", lambda *args: None)  # Dead: nothing settles.
        if move == "removal":
            patch.setattr(vault_bin, "fsync_directory", crash)  # After the rename.
            with pytest.raises(Crash):
                vault_bin.remove(vault, vault_db, row, now=NOW - RETENTION)
        else:
            entry = vault_bin.remove(vault, vault_db, row, now=NOW - RETENTION)
            patch.setattr(vault_bin, "_put_back", crash)  # After the rename.
            with pytest.raises(Crash):
                vault_bin.restore(vault, vault_db, entry.id)
    (cut,) = vault_bin.entries(vault_db)
    where = vault.root / BIN / str(cut.id) if move == "removal" else path.parent
    with monkeypatch.context() as patch:
        unreadable(patch, where, code)
        assert vault_bin.recover(vault, vault_db) == []
        report = vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW)
        found = vault_bin.check(vault, vault_db)  # Counted as a problem, as it is left (#149).
    assert report.purged == [] and vault_bin.entries(vault_db) == [cut]
    assert (found.unsettled, [each for each, _ in found.unreachable]) == ([], [cut])
    finish = Step.FINISH_MOVE if move == "removal" else Step.FINISH_RESTORE
    assert vault_bin.check(vault, vault_db).unsettled == [(cut, finish)]

    assert vault_bin.recover(vault, vault_db) == [cut]

    if move == "removal":
        (held,) = vault_bin.entries(vault_db)
        assert held.state == HELD and (vault.root / held.location).read_bytes() == data
        assert rows(vault_db, "SELECT * FROM messages WHERE id = ?", row) == []
    else:
        assert vault_bin.entries(vault_db) == []
        assert path.read_bytes() == data
        assert rows(vault_db, "SELECT * FROM messages") == before
    assert doctor(vault, vault_db).problems == 0


@pytest.mark.parametrize("move", ["purge", "copy"])
def test_a_move_settled_by_the_bin_alone_needs_nothing_of_the_vaults_folder(
    move: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A purge, and a copy put_bytes was writing, are settled by what is in the bin alone: one a
    crash cut short is settled while the folder its path names in the vault can't be looked
    at."""
    row = message_rows(vault_db)[0]
    folder = file_of(vault, vault_db, row).parent
    with monkeypatch.context() as patch:
        if move == "purge":
            entry = vault_bin.remove(vault, vault_db, row, now=NOW - RETENTION)
            patch.setattr(vault_bin, "_delete", crash)
            with pytest.raises(Crash):
                vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW)
        else:
            patch.setattr(vault_bin, "_discard", lambda *args: None)
            patch.setattr(vault_bin, "fsync_directory", crash)
            with pytest.raises(Crash):
                vault_bin.put_bytes(
                    vault, vault_db, note(4), path=f"{folder.relative_to(vault.root)}/1-4:2,.eml"
                )
    (cut,) = vault_bin.entries(vault_db)

    with monkeypatch.context() as patch:
        unreadable(patch, folder, errno.EACCES)
        assert vault_bin.recover(vault, vault_db) == [cut]

    if move == "purge":  # Held back, with its file whole in the bin (#147).
        assert [each.state for each in vault_bin.entries(vault_db)] == [HELD]
        assert (vault.root / entry.location).is_file()
    else:
        assert [each.state for each in vault_bin.entries(vault_db)] == [HELD]
        assert (vault.root / cut.location).read_bytes() == note(4)


@pytest.mark.parametrize("whole", [True, False], ids=["whole", "cut-short"])
def test_a_copy_a_crash_cut_short_is_kept_only_when_whole(
    whole: bool,
    monkeypatch: pytest.MonkeyPatch,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A copy put_bytes was writing becomes an entry if it reads back whole, and is cleared
    if not: the bytes it was given are gone with the process that had them."""
    data = note(4)
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "_discard", lambda *args: None)
        patch.setattr(vault_bin, "fsync_directory", crash)
        with pytest.raises(Crash):
            vault_bin.put_bytes(vault, vault_db, data, path="Maildir/work/INBOX/cur/1-4:2,.eml")
    (cut,) = vault_bin.entries(vault_db)
    if not whole:
        (vault.root / cut.location).write_bytes(data[:10])

    vault_bin.recover(vault, vault_db)

    if whole:
        assert [entry.state for entry in vault_bin.entries(vault_db)] == [HELD]
        assert (vault.root / cut.location).read_bytes() == data
    else:
        assert vault_bin.entries(vault_db) == []
        assert not (vault.root / BIN / str(cut.id)).exists()


def mail_files(vault: Vault) -> Counter[tuple[str, bytes]]:
    """Count the vault's message files, in the bin or not, by name and bytes.

    A file that moved counts the same, as going into the bin or coming back is a move; one
    deleted doesn't count at all.

    Args:
        vault: The vault.

    Returns:
        How many files of each name and content there are.
    """
    return Counter(
        (path.name, path.read_bytes())
        for path in vault.root.rglob("*.eml")
        if path.is_file() and not path.is_symlink()
    )


#: Where the tests' copy of deleted mail that holds a cut-short purge back would be in the vault.
DELETED_PATH = "Maildir/work/INBOX/cur/1-7:2,.eml"


@pytest.mark.parametrize("settles", ["restore", "restore-another", "removal", "copy"])
def test_settling_what_a_crash_cut_short_deletes_nothing_in_the_vault(
    settles: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """No path of #147 deletes a file: a restore that settles a cut-short purge first, a restore
    of another entry and a copy of deleted mail that hold it back as they start, and a removal
    that settles a cut-short move first, leave every message file in the vault, the bin's and a
    tripwire no row records included, the copy the one file added. Each that holds the entry
    back marks its row so (acceptance criterion 4, D9 invariant 5; #180's criterion 5)."""
    first, second, third = message_rows(vault_db)
    tripwire = file_of(vault, vault_db, second).parent / "1700000001-99:2,S.eml"
    tripwire.write_bytes(note(9))  # No row records it: nothing here may touch it.
    other = vault_bin.remove(vault, vault_db, third, now=NOW)  # Held, and not due.
    cut = cut_short_purge(monkeypatch, vault, vault_db, first)
    before = mail_files(vault)

    if settles == "restore":
        assert vault_bin.restore(vault, vault_db, cut.id).held_back
    elif settles == "restore-another":
        assert not vault_bin.restore(vault, vault_db, other.id).held_back
    elif settles == "copy":
        vault_bin.put_bytes(vault, vault_db, note(7), path=DELETED_PATH, now=NOW)
        before[(DELETED_PATH.rsplit("/", 1)[1], note(7))] += 1  # The copy, kept in the bin.
    else:
        with monkeypatch.context() as patch:
            # The removal settles the cut-short purge as it starts, then is itself cut short.
            patch.setattr(vault_bin, "_settle_now", lambda *args: None)  # Dead: nothing settles.
            patch.setattr(vault_bin, "_end_put", crash)
            with pytest.raises(Crash):
                vault_bin.remove(vault, vault_db, second, now=NOW)
        assert [each.state for each in vault_bin.recover(vault, vault_db)] == [MOVING]

    assert mail_files(vault) == before
    assert tripwire.read_bytes() == note(9)
    if settles != "restore":  # Held back whole, and marked so in its row (#180).
        held = vault_bin.entry(vault_db, cut.id)
        assert held is not None and (held.state, held.purge_cut_short) == (HELD, True)
        assert (vault.root / held.location).is_file()
    assert doctor(vault, vault_db).problems == 1  # The tripwire alone: no row records it.


# --- Writing down a purge a crash cut short (#180) --------------------------------------------


@pytest.mark.parametrize("holds", ["restore", "removal", "draft", "copy"])
def test_a_cut_short_purge_another_bin_operation_held_back_is_named_by_the_next_purge(
    holds: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A purge a crash cut short, held back by a bin operation that isn't a purge as it starts:
    a restore of another entry, a removal (``R``), a draft revision moving in (#20), or a copy
    of deleted mail (``#``, #9). Its row says so from then on, so the next purge names it as
    held back, and deletes it as the due entry it is, rather than taking it for unstarted
    (acceptance criterion 1)."""
    first, second = message_rows(vault_db)[:2]
    other = vault_bin.remove(vault, vault_db, second, now=NOW) if holds == "restore" else None
    cut = cut_short_purge(monkeypatch, vault, vault_db, first)
    data = (vault.root / cut.location).read_bytes()

    if other is not None:
        assert not vault_bin.restore(vault, vault_db, other.id).held_back
    elif holds == "removal":
        vault_bin.remove(vault, vault_db, second, now=NOW)
    elif holds == "draft":
        draft = vault.root / LOCAL / "work" / "Drafts" / "cur" / "L0123456789abcdef:2,D.eml"
        draft.parent.mkdir(parents=True)
        draft.write_bytes(note(5))
        vault_bin.put(vault, vault_db, draft, Reason.DRAFT, now=NOW)
    else:
        vault_bin.put_bytes(vault, vault_db, note(7), path=DELETED_PATH, now=NOW)
    held = vault_bin.entry(vault_db, cut.id)
    assert held is not None and (held.state, held.purge_cut_short) == (HELD, True)
    assert (vault.root / held.location).read_bytes() == data

    report = vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW)

    assert [each.id for each in report.held_back] == [cut.id]
    assert [each.id for each in report.purged] == [cut.id]  # The rest came in at NOW.
    assert report.failed == [] and report.left == 0
    assert not (vault.root / BIN / str(cut.id)).exists()


@pytest.mark.parametrize(
    "crash",
    [None, "before", "after"],
    ids=["no-crash", "crash-before-its-commit", "crash-after-it"],
)
def test_the_mark_is_set_in_the_transaction_that_holds_the_entry_back(
    crash: str | None,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """The recovery that holds a cut-short purge back marks its row in the same transaction:
    after the transaction that holds it, the entry is held and marked, never held unmarked. A
    crash just before that commit leaves it purging and unmarked, as the crash that cut its
    purge short left it, and one just after leaves it held and marked (acceptance criterion
    2). With no crash, the recovery then writes the record beside its file again in one of its
    own, which says the mark too (#130)."""
    cut = cut_short_purge(monkeypatch, vault, vault_db, message_rows(vault_db)[0])
    begin, seen = vault_bin.transaction, []

    @contextlib.contextmanager
    def watched(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        """Run a transaction as ever, then read the entry as its commit left it; or die just
        before the commit, which rolls the transaction back, or just after it."""
        with begin(connection):
            yield connection
            if crash == "before":
                raise Crash
        found = vault_bin.entry(vault_db, cut.id)
        seen.append(None if found is None else (found.state, found.purge_cut_short))
        if crash == "after":
            raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "transaction", watched)
        if crash is None:
            assert vault_bin.recover(vault, vault_db) == [cut]
        else:
            with pytest.raises(Crash):
                vault_bin.recover(vault, vault_db)

    held = dataclasses.replace(cut, state=HELD, purge_cut_short=True)
    holding = [] if crash == "before" else [(HELD, True)]
    assert seen == (holding if crash else [*holding, (HELD, True)])  # Then its record's.
    assert vault_bin.entries(vault_db) == [cut if crash == "before" else held]
    assert (vault.root / cut.location).is_file()
    assert record_of(vault, cut)["purge_cut_short"] is (crash is None)


def refuse_to_delete(*args: object, **options: object) -> None:
    """Fail as a delete on a failing disk does."""
    raise OSError(errno.EIO, os.strerror(errno.EIO))


@pytest.mark.parametrize(
    "meanwhile", ["refused-restore", "failed-purge", "undone-restore", "not-due"]
)
def test_the_mark_stays_with_the_entry_until_it_is_purged_or_restored(
    meanwhile: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A held-back entry's row stays marked through what leaves it in the bin: a restore
    refused while a file is at its path, a purge that can't delete its file, a restore a crash
    cut short before its rename, and two purges it isn't due for, each of which names it.
    Restoring it says its file was held back, and takes the mark with the row: the same file
    removed again is a new entry, unmarked."""
    row = message_rows(vault_db)[0]
    cut = cut_short_purge(monkeypatch, vault, vault_db, row, age=timedelta(days=1))
    assert vault_bin.recover(vault, vault_db) == [cut]
    data = (vault.root / cut.location).read_bytes()

    if meanwhile == "refused-restore":
        home = vault.root / cut.path
        home.write_bytes(note(9))
        with pytest.raises(BinError, match="a file is at its path again"):
            vault_bin.restore(vault, vault_db, cut.id)
        home.unlink()
    elif meanwhile == "failed-purge":
        with monkeypatch.context() as patch:
            patch.setattr(vault_bin.os, "unlink", refuse_to_delete)
            report = vault_bin.purge(vault, vault_db, older_than=timedelta(0), now=NOW)
        assert [each.id for each, _ in report.failed] == [cut.id]
    elif meanwhile == "undone-restore":
        with monkeypatch.context() as patch:
            patch.setattr(vault_bin, "_settle_now", lambda *args: None)  # Dead: nothing settles.
            patch.setattr(vault_bin, "_make_directories", crash)  # Before its rename.
            with pytest.raises(Crash):
                vault_bin.restore(vault, vault_db, cut.id)
        assert [each.state for each in vault_bin.recover(vault, vault_db)] == [RESTORING]
    else:
        for _ in range(2):
            report = vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW)
            assert ([each.id for each in report.held_back], report.purged) == ([cut.id], [])

    (held,) = vault_bin.entries(vault_db)
    assert (held.id, held.state, held.purge_cut_short) == (cut.id, HELD, True)
    assert (vault.root / held.location).read_bytes() == data

    assert vault_bin.restore(vault, vault_db, cut.id).held_back
    assert vault_bin.entries(vault_db) == []
    again = vault_bin.remove(vault, vault_db, row, now=NOW)
    assert again.id != cut.id and not again.purge_cut_short


def test_check_lists_each_entry_held_back_when_its_purge_was_cut_short(
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """check() lists the entries whose rows say their purge was cut short, for doctor, as no
    problem in itself, and whatever else it finds of them: here one whose file later went
    missing, which is a problem of its own (acceptance criterion 3)."""
    first, second = message_rows(vault_db)[:2]
    cut = cut_short_purge(monkeypatch, vault, vault_db, first)
    plain = vault_bin.remove(vault, vault_db, second, now=NOW)  # Holds the first back.
    held = dataclasses.replace(cut, state=HELD, purge_cut_short=True)

    found = vault_bin.check(vault, vault_db)

    assert (found.entries, found.cut_short, found.problems) == ([held, plain], [held], 0)

    (vault.root / held.location).unlink()
    found = vault_bin.check(vault, vault_db)

    assert (found.missing, found.cut_short, found.problems) == ([held], [held], 1)


# --- Flushing what a move changed (#148) ------------------------------------------------------


@dataclass(frozen=True)
class Flush:
    """A flush the bin made, and how its entries stood as it was made.

    Attributes:
        path: What was flushed, relative to the vault, with ``/`` between levels.
        entries: Each entry's state, and where its file was (:func:`place`), so a test can tell
            which rename a flush came after, and which record it came before.
    """

    path: str
    entries: dict[int, tuple[str, str]]


def place(vault: Vault, entry_id: int, path: str) -> str:
    """Say where an entry's file is: in the "bin", in the "vault", "both" or "neither"."""
    in_bin = (vault.root / BIN / str(entry_id) / path).exists()
    at_home = (vault.root / path).exists()
    return {(True, True): "both", (True, False): "bin", (False, True): "vault"}.get(
        (in_bin, at_home), "neither"
    )


def parent(path: str) -> str:
    """The directory a path relative to the vault is in, relative to the vault too."""
    return Path(path).parent.as_posix()


def recording(entry_id: int, entries: dict[int, tuple[str, str]]) -> list[Flush]:
    """The flushes that writing an entry's record beside its file makes (#130): its bytes, under
    their temporary name, then the entry's directory, once it has its name there."""
    directory = f"{BIN}/{entry_id}"
    return [Flush(f"{directory}/{vault_bin._RECORD_TEMPORARY}", entries), Flush(directory, entries)]


@contextlib.contextmanager
def flushes(
    vault: Vault, vault_db: sqlite3.Connection, *, making: bool = False
) -> Iterator[list[Flush]]:
    """Watch the bin's flushes, through the helpers where core/bin.py imports them: each
    directory fsync_directory() flushes by its path, and each file or directory full_fsync()
    flushes by its descriptor. Each flush still happens.

    Args:
        vault: The vault.
        vault_db: Its vault.db.
        making: Whether to watch, too, the flushes _make_directories() makes in core/vault.py,
            of the parent of each directory it makes.

    Yields:
        The flushes, in the order they were made.
    """
    made: list[Flush] = []
    by_path, by_descriptor = vault_bin.fsync_directory, vault_bin.full_fsync

    def note(path: Path) -> None:
        entries = {
            entry_id: (state, place(vault, entry_id, entry_path))
            for entry_id, entry_path, state in vault_db.execute("SELECT id, path, state FROM bin")
        }
        made.append(Flush(path.relative_to(vault.root).as_posix(), entries))

    def directory(path: Path) -> None:
        note(path)
        by_path(path)

    def descriptor(number: int) -> None:
        opened = os.fstat(number)
        (path,) = [
            each
            for each in (vault.root, *vault.root.rglob("*"))
            if os.path.samestat(each.lstat(), opened)
        ]
        note(path)
        by_descriptor(number)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(vault_bin, "fsync_directory", directory)
        patch.setattr(vault_bin, "full_fsync", descriptor)
        if making:
            patch.setattr(vault_module, "fsync_directory", directory)
        yield made


def above(path: str) -> list[str]:
    """The directories each level of a path's own directory is named in, relative to the vault,
    from the vault's directory down: those a move flushes for the levels it finds (#215)."""
    return [each.as_posix() for each in reversed(Path(path).parent.parents)]


def crash_once_moved(gone: Path) -> Callable[[Path], None]:
    """Flush a directory by its path as ever, but die at the first flush once a file has left
    where it was: just after a removal's rename took it from the vault, or a restore's took it
    from the bin, before either flushed what its rename changed. The flushes of the levels a
    move found, before its rename, still happen (#215)."""
    flush = vault_module.fsync_directory  # Not the bin's name, which an earlier one may patch.

    def flushing(path: Path) -> None:
        if not os.path.lexists(gone):
            raise Crash
        flush(path)

    return flushing


def fail(*args: object) -> None:
    """Fail as a flush on a failing disk does."""
    raise OSError(errno.EIO, "the flush failed")


def refuse(*args: object) -> None:
    """Fail as _end_restore() does when vault.db records the message again by then."""
    raise sqlite3.IntegrityError("UNIQUE constraint failed")


def crash_once_back(vault: Vault, entry: vault_bin.Entry) -> Callable[[Path], None]:
    """Flush as ever, but die at the first flush once an entry's file is back in the bin, after
    a restore took it out: just after _put_back() renamed it there. The flushes before the
    restore's own rename, of the levels it found (#215), find it still in the bin."""
    flush = vault_bin.fsync_directory
    left = False

    def flushing(path: Path) -> None:
        nonlocal left
        waiting = (vault.root / entry.location).exists()
        left = left or not waiting
        if left and waiting:
            raise Crash
        flush(path)

    return flushing


def test_a_restore_put_back_in_the_bin_is_flushed_before_its_entry_is_held(
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A restore whose row can't go back moves its file into the bin again, and flushes the
    vault's directory and the bin's after that rename, before it records the entry held: the
    file waits as it did, its entry as it was (acceptance criterion 1)."""
    entry = vault_bin.remove(vault, vault_db, message_rows(vault_db)[0], now=NOW)
    data = (vault.root / entry.location).read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "_end_restore", refuse)
        with (
            flushes(vault, vault_db) as made,
            pytest.raises(BinError, match="vault.db records the message again"),
        ):
            vault_bin.restore(vault, vault_db, entry.id)

    home, waiting = parent(entry.path), parent(entry.location)
    back, in_bin = {entry.id: (RESTORING, "vault")}, {entry.id: (RESTORING, "bin")}
    assert made == [
        *(Flush(level, in_bin) for level in above(entry.path)),  # The levels it found (#215).
        Flush(home, back),  # restore()'s own, after its rename.
        Flush(waiting, back),
        Flush(home, in_bin),  # _put_back()'s, after its rename back.
        Flush(waiting, in_bin),
    ]
    assert vault_bin.entries(vault_db) == [entry]
    assert (vault.root / entry.location).read_bytes() == data
    assert not (vault.root / entry.path).exists()


@pytest.mark.parametrize("move", ["removal", "restore", "put-back", "copy"])
def test_a_recovery_flushes_what_a_cut_short_move_changed_before_settling_it(
    move: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A move cut short just after its rename, before it flushed anything, is recorded settled
    only once the recovery has flushed what it changed: the vault's directory and the bin's for
    a removal, for a restore, and for a restore whose row couldn't go back, whose file was moved
    back; for a copy, its bytes and its directory. While a flush fails, the entry waits as the
    crash left it (acceptance criterion 2). A removal's or a copy's record goes beside its file
    after those, before the entry is recorded held (#130)."""
    row = message_rows(vault_db)[0]
    data = file_of(vault, vault_db, row).read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "_settle_now", lambda *args: None)  # Dead: nothing settles.
        if move == "removal":
            patch.setattr(vault_bin, "fsync_directory", crash)  # Just after the rename.
            with pytest.raises(Crash):
                vault_bin.remove(vault, vault_db, row, now=NOW)
        elif move == "copy":
            data = note(4)
            patch.setattr(vault_bin, "_discard", lambda *args: None)
            patch.setattr(vault_bin, "full_fsync", crash)  # Just after the bytes are written.
            with pytest.raises(Crash):
                vault_bin.put_bytes(vault, vault_db, data, path="Maildir/work/INBOX/cur/1-4:2,.eml")
        else:
            entry = vault_bin.remove(vault, vault_db, row, now=NOW)
            if move == "restore":  # Just after the rename.
                patch.setattr(
                    vault_bin, "fsync_directory", crash_once_moved(vault.root / entry.location)
                )
            else:  # Just after the rename back, which restore()'s own flushes came before.
                patch.setattr(vault_bin, "_end_restore", refuse)
                patch.setattr(vault_bin, "fsync_directory", crash_once_back(vault, entry))
            with pytest.raises(Crash):
                vault_bin.restore(vault, vault_db, entry.id)
    (cut,) = vault_bin.entries(vault_db)
    where = place(vault, cut.id, cut.path)
    assert (cut.state, where) == {
        "removal": (MOVING, "bin"),
        "restore": (RESTORING, "vault"),
        "put-back": (RESTORING, "bin"),
        "copy": (MOVING, "bin"),
    }[move]

    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "fsync_directory", fail)
        patch.setattr(vault_bin, "full_fsync", fail)
        assert vault_bin.recover(vault, vault_db) == []
    assert vault_bin.entries(vault_db) == [cut]
    assert place(vault, cut.id, cut.path) == where

    with flushes(vault, vault_db) as made:
        assert vault_bin.recover(vault, vault_db) == [cut]

    as_cut = {cut.id: (cut.state, where)}
    if move == "copy":
        kept = [Flush(cut.location, as_cut), Flush(parent(cut.location), as_cut)]
        assert made == kept + recording(cut.id, as_cut)
    else:
        renamed = [Flush(parent(cut.path), as_cut), Flush(parent(cut.location), as_cut)]
        recorded = recording(cut.id, as_cut) if move == "removal" else []
        pruned = [Flush(BIN, {})] if move == "restore" else []  # Its emptied directories gone.
        assert made == renamed + recorded + pruned
    if move == "restore":
        assert vault_bin.entries(vault_db) == []
        assert (vault.root / cut.path).read_bytes() == data
    else:
        assert [each.state for each in vault_bin.entries(vault_db)] == [HELD]
        assert (vault.root / cut.location).read_bytes() == data
    assert doctor(vault, vault_db).problems == 0


class Interrupt(BaseException):
    """An error that lands just as a call returns, as an interrupt can: its handlers still run."""


@pytest.mark.parametrize("move", ["removal", "restore"])
def test_a_move_an_error_cut_short_after_its_rename_is_flushed_as_it_is_settled(
    move: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """An error just after a move's rename has the move settled at once, by where its file is
    (_settle_now()), and that too flushes both directories of the rename before it records the
    move: a removal ends held, its record beside its file (#130), a restore ends with its file
    and row back."""
    row = message_rows(vault_db)[0]
    path = file_of(vault, vault_db, row)
    data, before = path.read_bytes(), rows(vault_db, "SELECT * FROM messages")
    entry = vault_bin.remove(vault, vault_db, row, now=NOW) if move == "restore" else None
    rename = os.rename

    def interrupted(source: Path, target: Path) -> None:
        rename(source, target)
        raise Interrupt

    with monkeypatch.context() as patch:
        patch.setattr(vault_bin.os, "rename", interrupted)
        with flushes(vault, vault_db) as made, pytest.raises(Interrupt):
            if entry is None:
                vault_bin.remove(vault, vault_db, row, now=NOW)
            else:
                vault_bin.restore(vault, vault_db, entry.id)

    if entry is None:
        (held,) = vault_bin.entries(vault_db)
        moving = {held.id: (MOVING, "bin")}
        renamed = [Flush(parent(held.path), moving), Flush(parent(held.location), moving)]
        assert made == renamed + recording(held.id, moving)
        assert held.state == HELD and (vault.root / held.location).read_bytes() == data
        assert record_of(vault, held)["sha256"] == held.sha256
    else:
        back, in_bin = {entry.id: (RESTORING, "vault")}, {entry.id: (RESTORING, "bin")}
        home, waiting = parent(entry.path), parent(entry.location)
        found = [Flush(level, in_bin) for level in above(entry.path)]  # Before it (#215).
        assert made == [*found, Flush(home, back), Flush(waiting, back), Flush(BIN, {})]
        assert vault_bin.entries(vault_db) == [] and path.read_bytes() == data
        assert rows(vault_db, "SELECT * FROM messages") == before


def test_a_removal_undone_before_its_rename_flushes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A removal cut short before its rename moved nothing, so the recovery that undoes it has
    nothing to flush: the entry goes, and the file stays where it was."""
    row = message_rows(vault_db)[0]
    path = file_of(vault, vault_db, row)
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "_settle_now", lambda *args: None)  # Dead: nothing settles.
        patch.setattr(vault_bin, "_make_directories", crash)  # Before the rename.
        with pytest.raises(Crash):
            vault_bin.remove(vault, vault_db, row, now=NOW)
    (cut,) = vault_bin.entries(vault_db)

    with flushes(vault, vault_db) as made:
        assert vault_bin.recover(vault, vault_db) == [cut]

    assert made == []
    assert vault_bin.entries(vault_db) == [] and path.is_file()


@pytest.mark.parametrize("move", ["removal", "restore"])
def test_settling_several_moves_in_one_directory_flushes_it_once(
    move: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A recovery that settles several cut-short moves of one folder's files flushes the
    folder's directory once, before the first of them is recorded, and each entry's own
    directory in the bin once (acceptance criterion 3); and a removal's record, as each one's
    move is recorded (#130)."""
    found = message_rows(vault_db)
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "recover", lambda *args: [])  # Dead: the cut-short moves pile up.
        patch.setattr(vault_bin, "_settle_now", lambda *args: None)
        if move == "removal":
            for row in found:  # Just after each rename.
                moved = crash_once_moved(file_of(vault, vault_db, row))
                patch.setattr(vault_bin, "fsync_directory", moved)
                with pytest.raises(Crash):
                    vault_bin.remove(vault, vault_db, row, now=NOW)
        else:
            removed = [vault_bin.remove(vault, vault_db, row, now=NOW) for row in found]
            for each in removed:  # Just after each rename.
                moved = crash_once_moved(vault.root / each.location)
                patch.setattr(vault_bin, "fsync_directory", moved)
                with pytest.raises(Crash):
                    vault_bin.restore(vault, vault_db, each.id)
    cut = vault_bin.entries(vault_db)
    folder = parent(cut[0].path)
    assert len(cut) == 3 and {parent(each.path) for each in cut} == {folder}

    with flushes(vault, vault_db) as made:
        assert vault_bin.recover(vault, vault_db) == cut

    expected = Counter([folder, *(parent(each.location) for each in cut)])
    if move == "restore":
        expected[BIN] = len(cut)  # _prune()'s, as each restored entry's directories go.
    else:
        expected.update(flush.path for each in cut for flush in recording(each.id, {}))
    assert Counter(each.path for each in made) == expected
    (once,) = [each for each in made if each.path == folder]
    where = "bin" if move == "removal" else "vault"
    assert once.entries == {each.id: (each.state, where) for each in cut}  # None recorded yet.
    if move == "removal":
        assert [each.state for each in vault_bin.entries(vault_db)] == [HELD] * len(cut)
    else:
        assert vault_bin.entries(vault_db) == []
    assert doctor(vault, vault_db).problems == 0


def test_a_move_flushes_what_it_changed_before_it_is_recorded(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """remove(), restore(), put_bytes() and purge() keep the flushes they have, each before the
    transaction that records the change: the vault's directory and the bin's after a rename, a
    copy's bytes and its directory once written, and the directory a purged file left; then
    .bin/, once an entry's directories are gone (acceptance criterion 4). Before its rename, a
    move flushes each level it found where it puts the file, as the restore's folder's
    directories and a .bin/ there already (#215); this first removal makes .bin/. A removal and
    a copy have their records beside their files flushed before they are held, too (#130)."""
    row = message_rows(vault_db)[0]

    with flushes(vault, vault_db) as removing:
        entry = vault_bin.remove(vault, vault_db, row, now=NOW)
    home, waiting = parent(entry.path), parent(entry.location)
    moving = {entry.id: (MOVING, "bin")}
    assert removing == [Flush(home, moving), Flush(waiting, moving), *recording(entry.id, moving)]

    with flushes(vault, vault_db) as restoring:
        vault_bin.restore(vault, vault_db, entry.id)
    back, in_bin = {entry.id: (RESTORING, "vault")}, {entry.id: (RESTORING, "bin")}
    found = [Flush(level, in_bin) for level in above(entry.path)]
    assert restoring == [*found, Flush(home, back), Flush(waiting, back), Flush(BIN, {})]

    with flushes(vault, vault_db) as keeping:
        copy = vault_bin.put_bytes(vault, vault_db, note(4), path=f"{home}/1-4:2,.eml", now=NOW)
    written = {copy.id: (MOVING, "bin")}
    assert keeping == [
        Flush(".", {copy.id: (MOVING, "neither")}),  # .bin/, found.
        Flush(copy.location, written),
        Flush(parent(copy.location), written),
        *recording(copy.id, written),
    ]

    with flushes(vault, vault_db) as purging:
        report = vault_bin.purge(vault, vault_db, older_than=timedelta(0), now=NOW)
    assert report.purged == [copy]
    gone = {copy.id: (PURGING, "neither")}
    assert purging == [Flush(parent(copy.location), gone), Flush(BIN, {})]


# --- Flushing what a purge or a clearing deleted (#201) ---------------------------------------


#: Where the tests' copies of deleted mail would be in the vault.
COPY_PATH = "Maildir/work/INBOX/cur/1-4:2,.eml"


def crash_at_a_directorys_flush() -> Callable[[int], None]:
    """Flush a file by its descriptor as ever, but die at the first directory flushed so: just
    after _delete() deleted a file, before it flushed the directory the file was in."""
    flush = vault_bin.full_fsync

    def flushing(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise Crash
        flush(descriptor)

    return flushing


def cut_short_after_the_delete(
    monkeypatch: pytest.MonkeyPatch,
    vault: Vault,
    vault_db: sqlite3.Connection,
    message_row: int,
) -> vault_bin.Entry:
    """Remove a row's file, due, and cut a purge of it short just after its delete, before the
    directory its file was in is flushed.

    Returns:
        Its entry, as the purge marked it.
    """
    vault_bin.remove(vault, vault_db, message_row, now=NOW - RETENTION)
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "full_fsync", crash)  # _delete()'s, just after its delete.
        with pytest.raises(Crash):
            vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW)
    (cut,) = [each for each in vault_bin.entries(vault_db) if each.message_row == message_row]
    assert (cut.state, place(vault, cut.id, cut.path)) == (PURGING, "neither")
    return cut


def cut_short_clearing(
    monkeypatch: pytest.MonkeyPatch, vault: Vault, vault_db: sqlite3.Connection, clearing: str
) -> vault_bin.Entry:
    """Cut the clearing of a copy short just after its delete, before the directory the copy
    was in is flushed: put_bytes() clearing a copy that read back other bytes ("put-bytes"), or
    a recovery clearing one a crash left part-written ("recovery").

    Returns:
        Its entry, as the crash left it.
    """
    data = note(4)
    with monkeypatch.context() as patch:
        if clearing == "put-bytes":
            patch.setattr(vault_bin, "sha256_file", lambda path: "0" * 64)  # Other bytes.
            patch.setattr(vault_bin, "full_fsync", crash_at_a_directorys_flush())
        else:  # Dead once the copy is written, before it is kept or cleared.
            patch.setattr(vault_bin, "_discard", lambda *args: None)
            patch.setattr(vault_bin, "fsync_directory", crash)
        with pytest.raises(Crash):
            vault_bin.put_bytes(vault, vault_db, data, path=COPY_PATH)
    if clearing == "recovery":
        (written,) = [each for each in vault_bin.entries(vault_db) if each.written]
        (vault.root / written.location).write_bytes(data[:10])  # Part-written.
        with monkeypatch.context() as patch:
            patch.setattr(vault_bin, "full_fsync", crash)  # _delete()'s, just after its delete.
            with pytest.raises(Crash):
                vault_bin.recover(vault, vault_db)
    (cut,) = [each for each in vault_bin.entries(vault_db) if each.written]
    assert (cut.state, place(vault, cut.id, cut.path)) == (MOVING, "neither")
    return cut


def test_a_purge_cut_short_after_its_delete_is_ended_once_its_directory_is_flushed(
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A purge cut short just after its delete, before it flushed the directory its file was
    in, is ended by the next recovery only once that directory is flushed: the flush comes
    before the transaction that drops the entry, so that no power cut after that can bring the
    file back with no entry. While the flush fails, the entry waits as the crash left it
    (acceptance criterion 1)."""
    cut = cut_short_after_the_delete(monkeypatch, vault, vault_db, message_rows(vault_db)[0])

    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "fsync_directory", fail)
        assert vault_bin.recover(vault, vault_db) == []
    assert vault_bin.entries(vault_db) == [cut]

    with flushes(vault, vault_db) as made:
        assert vault_bin.recover(vault, vault_db) == [cut]

    ending = {cut.id: (PURGING, "neither")}
    assert made == [Flush(parent(cut.location), ending), Flush(BIN, {})]  # Then _prune()'s.
    assert vault_bin.entries(vault_db) == []
    assert not (vault.root / BIN / str(cut.id)).exists()
    assert vault_bin.check(vault, vault_db).problems == 0


@pytest.mark.parametrize("gone", ["its directory", "its entry's directory"])
def test_a_cut_short_purge_whose_directory_is_gone_flushes_the_nearest_one_there(
    gone: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A purge cut short after its delete, whose file's directory in the bin has been taken
    away as well, as _prune() takes it once a purge has ended: the recovery that ends it flushes
    the nearest directory above that is there, up to .bin/, which the highest one taken away was
    removed from, before it drops the entry; and check() opens that one, as recovery would."""
    cut = cut_short_after_the_delete(monkeypatch, vault, vault_db, message_rows(vault_db)[0])
    if gone == "its directory":
        (vault.root / cut.location).parent.rmdir()
        nearest = parent(parent(cut.location))
    else:
        shutil.rmtree(vault.root / BIN / str(cut.id))
        nearest = BIN
    found = vault_bin.check(vault, vault_db)
    assert (found.unsettled, found.problems) == ([(cut, Step.END_PURGE)], 0)

    with flushes(vault, vault_db) as made:
        assert vault_bin.recover(vault, vault_db) == [cut]

    assert made == [Flush(nearest, {cut.id: (PURGING, "neither")})]
    assert vault_bin.entries(vault_db) == []


@pytest.mark.parametrize("clearing", ["put-bytes", "recovery"])
def test_a_copy_whose_clearing_was_cut_short_after_its_delete_is_forgotten_once_flushed(
    clearing: str,
    monkeypatch: pytest.MonkeyPatch,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A copy whose clearing was cut short just after its delete, before the directory it was
    in was flushed, whether put_bytes() was clearing a copy that read back other bytes or a
    recovery one a crash left part-written: the next recovery forgets its entry only once that
    directory is flushed. While the flush fails, the entry waits as the crash left it
    (acceptance criterion 2)."""
    cut = cut_short_clearing(monkeypatch, vault, vault_db, clearing)

    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "fsync_directory", fail)
        assert vault_bin.recover(vault, vault_db) == []
    assert vault_bin.entries(vault_db) == [cut]

    with flushes(vault, vault_db) as made:
        assert vault_bin.recover(vault, vault_db) == [cut]

    clearing_it = {cut.id: (MOVING, "neither")}
    assert made == [Flush(parent(cut.location), clearing_it), Flush(BIN, {})]
    assert vault_bin.entries(vault_db) == []
    assert not (vault.root / BIN / str(cut.id)).exists()
    assert vault_bin.check(vault, vault_db).problems == 0


@pytest.mark.parametrize("then", ["purge", "removal", "restore"])
def test_a_purge_whose_delete_cant_be_flushed_is_left_for_the_next_bin_operation(
    then: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A purge whose flush fails after its delete doesn't hold the entry again as if its file
    were whole. It names the entry as one whose delete it couldn't flush, with the flush's
    reason, apart from those it couldn't delete (#284), and leaves it purging, as a crash just
    after the delete would: check() lists it for the next bin operation to settle, and counts no
    problem. That operation, whichever it is, ends the purge once the directory flushes, and
    deletes nothing; a purge names it as one it finished (acceptance criterion 3)."""
    first, second = message_rows(vault_db)[:2]
    entry = vault_bin.remove(vault, vault_db, first, now=NOW - RETENTION)
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "full_fsync", fail)  # _delete()'s, after its delete.
        report = vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW)

    assert (report.purged, report.failed) == ([], [])
    assert report.unflushed == [(entry, "the flush failed")]
    (left,) = vault_bin.entries(vault_db)
    assert (left.state, place(vault, left.id, left.path)) == (PURGING, "neither")
    found = vault_bin.check(vault, vault_db)
    assert (found.unsettled, found.missing, found.problems) == ([(left, Step.END_PURGE)], [], 0)
    census = mail_files(vault)

    with flushes(vault, vault_db) as made, monkeypatch.context() as patch:
        patch.setattr(vault_bin.os, "unlink", records_only(os.unlink))  # A tripwire.
        if then == "purge":
            again = vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW)
            assert (again.purged, again.finished) == ([], [left])
        elif then == "removal":
            vault_bin.remove(vault, vault_db, second, now=NOW)
        else:
            with pytest.raises(BinError, match="there is nothing to put back"):
                vault_bin.restore(vault, vault_db, left.id)

    ending = {left.id: (PURGING, "neither")}
    assert made[:2] == [Flush(parent(left.location), ending), Flush(BIN, {})]
    assert vault_bin.entry(vault_db, left.id) is None
    assert not (vault.root / BIN / str(left.id)).exists()
    assert mail_files(vault) == census  # A removal moves its file; nothing was deleted.


def unflushed_purge(
    monkeypatch: pytest.MonkeyPatch,
    vault: Vault,
    vault_db: sqlite3.Connection,
    message_row: int,
) -> vault_bin.Entry:
    """Remove a row's file, due, and purge it with the flush after its delete failing, as on a
    failing disk: its file is deleted, and its entry left purging (#201).

    Returns:
        Its entry, as the purge left it.
    """
    vault_bin.remove(vault, vault_db, message_row, now=NOW - RETENTION)
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "full_fsync", fail)  # _delete()'s, after its delete.
        report = vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW)
    (cut,) = [each for each in vault_bin.entries(vault_db) if each.message_row == message_row]
    assert [each.id for each, _ in report.unflushed] == [cut.id]
    assert (cut.state, place(vault, cut.id, cut.path)) == (PURGING, "neither")
    return cut


def cut_after_the_delete(
    cut: str,
    monkeypatch: pytest.MonkeyPatch,
    vault: Vault,
    vault_db: sqlite3.Connection,
    message_row: int,
) -> vault_bin.Entry:
    """Leave the purge of a row's file, due, cut short after its delete: by a crash just after
    it ("crash"), or by the flush after it failing ("unflushed").

    Returns:
        Its entry, as the purge left it.
    """
    if cut == "crash":
        return cut_short_after_the_delete(monkeypatch, vault, vault_db, message_row)
    return unflushed_purge(monkeypatch, vault, vault_db, message_row)


@pytest.mark.parametrize("then", ["purge", "restore"])
@pytest.mark.parametrize("cut", ["crash", "unflushed"])
def test_the_bin_operation_that_finishes_a_purge_cut_short_after_its_delete_names_it(
    cut: str,
    then: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A purge cut short after its delete, by a crash or by a flush that failed: the purge, or
    the restore of another entry, whose recovery finishes it names it as a purge it finished,
    not as one it held back, and no bin operation after that names it again (#284, acceptance
    criterion 3)."""
    first, second = message_rows(vault_db)[:2]
    kept = vault_bin.remove(vault, vault_db, second, now=NOW)  # Held, and not due.
    left = cut_after_the_delete(cut, monkeypatch, vault, vault_db, first)

    if then == "purge":
        report = vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW)
        assert not (report.purged or report.held_back or report.failed or report.unflushed)
        finished = report.finished
    else:
        restored = vault_bin.restore(vault, vault_db, kept.id)
        assert not restored.held_back
        finished = list(restored.finished)

    assert finished == [left]
    assert vault_bin.entry(vault_db, left.id) is None
    assert not (vault.root / BIN / str(left.id)).exists()
    assert vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW).finished == []


def test_a_purge_held_back_whole_is_never_said_to_be_finished(
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A purge a crash cut short before its delete is held back, its file whole, by the restore
    of another entry, and named by the next purge as #180 names it, held back: neither says it
    finished that purge (#284, acceptance criterion 4)."""
    first, second = message_rows(vault_db)[:2]
    other = vault_bin.remove(vault, vault_db, second, now=NOW)
    cut = cut_short_purge(monkeypatch, vault, vault_db, first, age=timedelta(days=1))

    restored = vault_bin.restore(vault, vault_db, other.id)
    report = vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW)

    assert (restored.held_back, restored.finished) == (False, ())
    assert ([each.id for each in report.held_back], report.finished) == ([cut.id], [])
    (held,) = vault_bin.entries(vault_db)
    assert (held.state, held.purge_cut_short) == (HELD, True)
    assert (vault.root / held.location).is_file()


@pytest.mark.parametrize(
    ("cut", "step"), [("crash", "end purge"), ("unflushed", "end purge"), ("whole", "hold back")]
)
def test_recovery_logs_that_a_purge_was_cut_short_not_that_a_crash_left_it(
    cut: str,
    step: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """The line recovery logs as it settles a purge says the purge was cut short, and what it
    did, whether a crash or a flush that failed left the entry so, not that a crash did (#284,
    acceptance criterion 3)."""
    row = message_rows(vault_db)[0]
    if cut == "whole":
        left = cut_short_purge(monkeypatch, vault, vault_db, row)
    else:
        left = cut_after_the_delete(cut, monkeypatch, vault, vault_db, row)

    with caplog.at_level("INFO", logger=vault_bin.__name__):
        assert vault_bin.recover(vault, vault_db) == [left]

    assert f"Settled vault bin entry {left.id}, whose purge was cut short: {step}" in (
        caplog.messages
    )
    assert not any("crash" in message for message in caplog.messages)


@pytest.mark.parametrize("folder", ["missing", "a-file"])
def test_a_restore_cut_short_before_its_folders_directory_was_made_is_settled(
    folder: str,
    monkeypatch: pytest.MonkeyPatch,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A copy of deleted mail from a folder the vault has no directory for, whose restore was
    cut short before it made one: the recovery holds the entry again, flushing the bin's
    directory and passing over the folder's, which isn't there (ENOENT) or whose name a file
    has (ENOTDIR), so has no name in it to flush. check() lists the entry as one the next bin
    operation settles, as that recovery does; without _flush()'s skip, it would stay restoring
    (acceptance criterion 4)."""
    entry = vault_bin.put_bytes(
        vault, vault_db, note(4), path="Maildir/work/Elsewhere/cur/1-4:2,.eml", now=NOW
    )
    home = vault.root / entry.path
    if folder == "a-file":  # A file has the name the folder's directory would take.
        home.parent.parent.parent.mkdir(parents=True)
        home.parent.parent.write_bytes(b"in the way")
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "_settle_now", lambda *args: None)  # Dead: nothing settles.
        patch.setattr(vault_bin, "_make_directories", crash)  # Before it makes the directory.
        with pytest.raises(Crash):
            vault_bin.restore(vault, vault_db, entry.id)
    (cut,) = vault_bin.entries(vault_db)
    assert (cut.state, place(vault, cut.id, cut.path)) == (RESTORING, "bin")
    assert not home.parent.is_dir()
    found = vault_bin.check(vault, vault_db)
    assert (found.unsettled, found.problems) == ([(cut, Step.UNDO_RESTORE)], 0)

    with flushes(vault, vault_db) as made:
        assert vault_bin.recover(vault, vault_db) == [cut]

    assert made[-1] == Flush(parent(cut.location), {cut.id: (RESTORING, "bin")})
    assert vault_bin.entries(vault_db) == [entry]
    assert (vault.root / entry.location).read_bytes() == note(4)


@pytest.mark.parametrize("cut", ["purge", "clearing", "unflushed"])
def test_ending_what_a_delete_left_deletes_nothing_in_the_vault(
    cut: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """Recovery ends a purge cut short after its delete, forgets a copy whose clearing was cut
    short after its delete, and ends a purge whose delete couldn't be flushed, each once it has
    flushed the directory the file was deleted from, and deletes nothing: every message file in
    the vault, the bin's and a tripwire no row records included, is there after as before, as
    #174's census shows of what else it settles (acceptance criterion 5, D9 invariant 5)."""
    first, second, third = message_rows(vault_db)
    tripwire = file_of(vault, vault_db, third).parent / "1700000001-99:2,S.eml"
    tripwire.write_bytes(note(9))  # No row records it: nothing here may touch it.
    kept = vault_bin.remove(vault, vault_db, second, now=NOW)  # Held, and not due.
    if cut == "purge":
        settling = cut_short_after_the_delete(monkeypatch, vault, vault_db, first)
    elif cut == "clearing":
        settling = cut_short_clearing(monkeypatch, vault, vault_db, "put-bytes")
    else:
        vault_bin.remove(vault, vault_db, first, now=NOW - RETENTION)
        with monkeypatch.context() as patch:
            patch.setattr(vault_bin, "full_fsync", fail)  # _delete()'s, after its delete.
            assert vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW).unflushed
        (settling,) = [each for each in vault_bin.entries(vault_db) if each.state == PURGING]
    before = mail_files(vault)

    with monkeypatch.context() as patch:
        patch.setattr(vault_bin.os, "unlink", records_only(os.unlink))  # A tripwire.
        assert vault_bin.recover(vault, vault_db) == [settling]

    assert mail_files(vault) == before
    assert tripwire.read_bytes() == note(9)
    assert vault_bin.entries(vault_db) == [kept]
    assert vault_bin.check(vault, vault_db).problems == 0


#: How many entries the test of what flushes cost purges and ends: what it shows is per entry.
MANY = 5


def test_a_purge_flushes_what_it_did_and_a_recovery_one_more_directory_an_entry(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """What #201 costs in flushes. A purge of many entries makes those it made before: each
    entry's directory once, after its delete, then .bin/ once the entry's directories are gone,
    2 an entry. A recovery that ends cut-short purges whose files had gone flushes each one's
    directory first, then .bin/ as before: 2 an entry, where it made 1. A purge marks one entry
    at a time, so a crash leaves at most one such entry for a recovery to end."""

    def copies() -> list[vault_bin.Entry]:
        return [
            vault_bin.put_bytes(
                vault, vault_db, note(number), path=f"Maildir/work/INBOX/cur/1-{number}:2,.eml"
            )
            for number in range(MANY)
        ]

    def each_once_then_bin(entries: list[vault_bin.Entry]) -> Counter[str]:
        return Counter([*(parent(each.location) for each in entries), *[BIN] * len(entries)])

    purged = copies()
    with flushes(vault, vault_db) as purging:
        report = vault_bin.purge(vault, vault_db, older_than=timedelta(0))
    assert len(report.purged) == MANY
    assert Counter(each.path for each in purging) == each_once_then_bin(purged)

    ended = copies()
    with transaction(vault_db):
        vault_db.execute("UPDATE bin SET state = 'purging'")
    for each in ended:  # Each purge cut short just after its delete.
        (vault.root / each.location).unlink()
    with flushes(vault, vault_db) as ending:
        assert len(vault_bin.recover(vault, vault_db)) == MANY
    assert Counter(each.path for each in ending) == each_once_then_bin(ended)
    assert vault_bin.entries(vault_db) == []


@dataclass(frozen=True)
class Deleted:
    """A delete the bin made, which lasts only once a flush of its directory makes it last.

    Attributes:
        directory: The directory it was made in.
        identity: That directory's device and inode, by which a flush is matched to it.
        name: What was deleted there.
        data: A file's bytes, or None for a directory.
    """

    directory: Path
    identity: tuple[int, int]
    name: str
    data: bytes | None


#: What can befall a flush (:class:`Disk`).
BEFORE, AFTER, FAIL = "a crash just before it", "a crash just after it", "it failing"


class Disk:
    """The disk under the bin, on which a test plays crashes, failed flushes and power cuts.

    The flushes the bin makes, through fsync_directory() and full_fsync() where core/bin.py
    imports them, are counted from 0, and :meth:`arm` puts a crash just before one of them, a
    crash just after it, or its failing as on a failing disk. Each delete the bin makes through a
    directory's descriptor, as _delete() and _prune() make theirs, is kept until a flush of that
    directory makes it last, and :meth:`cut` plays a power cut: each delete no flush has made
    last comes undone, the latest first, a directory back empty and a file with its bytes,
    unless the directory it was in is gone for good. Writes and renames last as they are made,
    and nothing is flushed for real: this tells only whether the bin flushes a delete before it
    records it.

    Attributes:
        flushes: How many flushes the bin has made since :meth:`arm`.
    """

    def __init__(self, vault: Vault, patch: pytest.MonkeyPatch) -> None:
        """Watch the bin's flushes and deletes on a vault, until the patch is undone."""
        self.flushes = 0
        self._fault: tuple[int, str] | None = None
        self._vault = vault
        self._deleted: list[Deleted] = []
        unlink, rmdir = os.unlink, os.rmdir

        def by_path(path: Path) -> None:
            # Fails as fsync_directory() would, which opens a directory only (#215).
            os.close(os.open(path, os.O_RDONLY | os.O_DIRECTORY))
            self._flush(os.stat(path))

        def deleting(path: str, *, dir_fd: int | None = None) -> None:
            data = self._read(path, dir_fd) if dir_fd is not None else None
            unlink(path, dir_fd=dir_fd)
            if dir_fd is not None:
                self._note(path, dir_fd, data)

        def removing(path: str, *, dir_fd: int | None = None) -> None:
            rmdir(path, dir_fd=dir_fd)
            if dir_fd is not None:
                self._note(path, dir_fd, None)

        patch.setattr(vault_bin, "fsync_directory", by_path)
        patch.setattr(vault_bin, "full_fsync", lambda number: self._flush(os.fstat(number)))
        patch.setattr(vault_bin.os, "unlink", deleting)
        patch.setattr(vault_bin.os, "rmdir", removing)

    @property
    def unlasting(self) -> bool:
        """Whether a power cut now would undo a delete: one no flush has made last, in a
        directory that is there. Undoing one brings back only what was in it."""
        return any(each.directory.is_dir() for each in self._deleted)

    def arm(self, fault: tuple[int, str] | None) -> None:
        """Count the flushes from 0 again, and put a fault at one of them, or none."""
        self.flushes, self._fault = 0, fault

    def cut(self) -> None:
        """Cut the power: undo each delete no flush has made last, the latest first."""
        for each in reversed(self._deleted):
            if each.directory.is_dir():  # Else it is gone for good, and all that was in it.
                if each.data is None:
                    (each.directory / each.name).mkdir()
                else:
                    (each.directory / each.name).write_bytes(each.data)
        self._deleted.clear()

    def _flush(self, found: os.stat_result) -> None:
        """Flush what ``found`` says, or befall the fault armed for this flush."""
        index, self.flushes = self.flushes, self.flushes + 1
        if self._fault == (index, FAIL):
            raise OSError(errno.EIO, "the flush failed")
        if self._fault == (index, BEFORE):
            raise Crash
        if stat.S_ISDIR(found.st_mode):
            made = (found.st_dev, found.st_ino)
            self._deleted = [each for each in self._deleted if each.identity != made]
        if self._fault == (index, AFTER):
            raise Crash

    @staticmethod
    def _read(name: str, directory: int) -> bytes:
        """Read a file about to be deleted, by its name in a directory."""
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory), "rb") as file:
            return file.read()

    def _note(self, name: str, directory: int, data: bytes | None) -> None:
        """Keep a delete made in a directory, which no flush has made last yet."""
        found = os.fstat(directory)
        (path,) = [
            each
            for each in (self._vault.root, *self._vault.root.rglob("*"))
            if os.path.samestat(each.lstat(), found)
        ]
        self._deleted.append(Deleted(path, (found.st_dev, found.st_ino), name, data))


#: A fault at a flush, by the flush's count and what befalls it, or None for none; and whether
#: a power cut comes with it.
type Fault = tuple[tuple[int, str] | None, bool]


def at_each_flush(count: int, *befalling: str) -> list[tuple[int, str] | None]:
    """No fault, then each of some faults at each of a run's flushes."""
    return [None, *((index, what) for index in range(count) for what in befalling)]


def said(fault: Fault) -> str:
    """Say what a fault is, for a failure's message."""
    where, cut = fault
    what = "no fault" if where is None else f"{where[1]} at flush {where[0]}"
    return f"{what}{', and a power cut' if cut else ''}"


@dataclass(frozen=True)
class Ran:
    """What a run of the oracle below found.

    Attributes:
        flushes: How many flushes the delete, then the first recovery, made.
        unlasting: Whether a power cut just after each would have undone a delete.
        held: Whether the entry was held, with its file whole, at the end, rather than gone.
    """

    flushes: list[int]
    unlasting: list[bool]
    held: bool


@pytest.mark.parametrize("deleting", ["purge", "clearing"])
def test_a_crash_or_a_power_cut_at_any_flush_leaves_what_recovery_settles(
    deleting: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An oracle (#201). A purge, or a recovery's clearing of a copy a crash left part-written,
    meets a crash just before or just after one of its flushes, or that flush failing; then the
    recovery of the next bin operation meets a crash just before or just after one of its own;
    and each crash is a power cut too, or isn't, the cut undoing every delete no flush had made
    last (:class:`Disk`). After each, check() finds no problem: the entry and its file agree, or
    the entry is one the next bin operation settles. After a last recovery, the entry is gone
    with its file, or held with its file whole. A power cut that would undo nothing is left
    out, as the same as none. An entry held at the end is marked so in its row (#180)."""
    template = open_vault(tmp_path / "template", create=True)
    with contextlib.closing(template.open_db()) as vault_db:
        if deleting == "purge":  # An entry, due.
            vault_bin.put_bytes(template, vault_db, note(4), path=COPY_PATH, now=NOW - RETENTION)
        else:  # A copy, part-written when a crash cut it short; recovery clears it.
            with monkeypatch.context() as patch:
                patch.setattr(vault_bin, "_discard", lambda *args: None)
                patch.setattr(vault_bin, "fsync_directory", crash)
                with pytest.raises(Crash):
                    vault_bin.put_bytes(template, vault_db, note(4), path=COPY_PATH)
            (copy,) = vault_bin.entries(vault_db)
            (template.root / copy.location).write_bytes(note(4)[:10])
    runs = itertools.count()

    def run(first: Fault, second: Fault) -> Ran:
        """On a copy of the template, delete meeting the first fault, then recover meeting the
        second, then recover once more, checking after each."""
        root = tmp_path / str(next(runs))
        shutil.copytree(template.root, root, symlinks=True)
        vault, flushes, unlasting = open_vault(root), [], []
        case = f"{deleting} with {said(first)}, then a recovery with {said(second)}"
        with contextlib.closing(vault.open_db()) as vault_db, monkeypatch.context() as patch:
            vault_db.execute("PRAGMA synchronous = OFF")  # No power is cut for real here.
            disk = Disk(vault, patch)
            for step, (fault, cut) in enumerate((first, second)):
                disk.arm(fault)
                with contextlib.suppress(Crash):
                    if step == 0 and deleting == "purge":
                        vault_bin.purge(vault, vault_db, older_than=RETENTION, now=NOW)
                    else:
                        vault_bin.recover(vault, vault_db)
                flushes.append(disk.flushes)
                unlasting.append(disk.unlasting)
                if cut:
                    disk.cut()
                found = vault_bin.check(vault, vault_db)
                assert found.problems == 0, f"{case}: after step {step + 1}, {found}"
            disk.arm(None)
            vault_bin.recover(vault, vault_db)
            found = vault_bin.check(vault, vault_db)
            assert (found.unsettled, found.problems) == ([], 0), f"{case}: at the end, {found}"
            assert {each.state for each in found.entries} <= {HELD}, case
            # Held only once a recovery held it back, as its row says (#180).
            assert found.cut_short == found.entries, case
        return Ran(flushes, unlasting, bool(found.entries))

    endings = []
    for first_fault in at_each_flush(2, BEFORE, AFTER, FAIL):  # Its directory's, then .bin/'s.
        uncut = run((first_fault, False), (None, False))
        if first_fault is None:  # Each flush the delete makes has its faults.
            assert uncut.flushes[0] == 2
        firsts = [(first_fault, False)]
        if uncut.unlasting[0]:
            firsts.append((first_fault, True))
        for first in firsts:
            then = run(first, (None, False)) if first[1] else uncut
            endings.append(then.held)
            for second_fault in at_each_flush(then.flushes[1], BEFORE, AFTER)[1:]:
                second = run(first, (second_fault, False))
                endings.append(second.held)
                if second.unlasting[1]:
                    endings.append(run(first, (second_fault, True)).held)
    # Every outcome is seen: a part-written copy is never kept, and a purge's file comes back
    # whole, to be held, only after a power cut undid its delete.
    assert set(endings) == ({False, True} if deleting == "purge" else {False})
    assert len(endings) >= 20


# --- Copies in batches (#339) -----------------------------------------------------------------


def copies_of(count: int) -> list[vault_bin.Copy]:
    """Copies of deleted mail for a batch, notes 1 on, each under a UID of its own in INBOX."""
    return [
        vault_bin.Copy(
            note(number),
            f"Maildir/work/INBOX/cur/1-{number}:2,.eml",
            note={"folder": "INBOX", "uid": number},
        )
        for number in range(1, count + 1)
    ]


def test_put_copies_keeps_each_copy_as_put_bytes_keeps_one(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A batch keeps an entry for each copy, as put_bytes() keeps one (#339): held, written, with
    its reason, path and note, its bytes in the bin, and its record beside them saying what its
    row does (#130). Restoring each puts it at its path."""
    batch = copies_of(3)

    kept = vault_bin.put_copies(vault, vault_db, batch, now=NOW)

    assert vault_bin.entries(vault_db) == kept
    for entry, copy in zip(kept, batch, strict=True):
        assert isinstance(entry, vault_bin.Entry)
        assert (entry.state, entry.written, entry.reason) == (HELD, True, Reason.DELETED)
        assert (entry.path, entry.note, entry.message_row) == (copy.path, copy.note, None)
        assert (entry.size, entry.sha256) == (len(copy.data), hashlib.sha256(copy.data).hexdigest())
        assert entry.removed_at == int(NOW.timestamp())
        assert (vault.root / entry.location).read_bytes() == copy.data
        assert record_of(vault, entry) == vault_bin._record_of(vault_db, entry.id)
        assert not (vault.root / BIN / str(entry.id) / vault_bin._RECORD_TEMPORARY).exists()
    assert vault_bin.check(vault, vault_db).problems == 0

    for entry in kept:
        assert isinstance(entry, vault_bin.Entry)
        vault_bin.restore(vault, vault_db, entry.id)
    assert [(vault.root / copy.path).read_bytes() for copy in batch] == [note(1), note(2), note(3)]


@pytest.mark.parametrize(
    "why", ["path", "directory", "write", "other-bytes", "record", "record-name"]
)
def test_a_copy_left_out_of_a_batch_costs_no_other_copy_its_entry(
    why: str, monkeypatch: pytest.MonkeyPatch, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A copy that can't be kept is left out alone (#339): one whose path isn't a message file's,
    whose directory can't be made (this user may not), that can't be written (the disk filling
    part-way), that reads back other bytes, or whose record can't be written, or take its name.
    The batch says why in its place, keeps the copies before and after it, and leaves nothing of
    it: no entry, file or directory (D9, invariant 1: a delete needs no copy)."""
    batch = copies_of(3)
    middle = batch[1]
    if why == "path":
        batch[1] = dataclasses.replace(middle, path="vault.db")
    made, written, hashed = (
        vault_bin._make_directories,
        vault_bin._write_copy,
        vault_bin.sha256_file,
    )
    recorded, named = vault_bin._write_temporary_record, vault_bin._name_record

    def making(path: Path, root: Path, *, flush: bool = True) -> list[Path]:
        if path.relative_to(root).parts[:2] == (BIN, "2"):  # The middle copy's, in a new vault.
            raise OSError(errno.EACCES, os.strerror(errno.EACCES), os.fspath(path))
        return made(path, root, flush=flush)

    def filling(target: Path, data: bytes) -> None:
        if data != middle.data:
            return written(target, data)
        target.write_bytes(data[:10])  # Part of it, then the disk is full.
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    def hashing(path: Path, **options: int) -> str | None:
        return "0" * 64 if path.name == "1-2:2,.eml" else hashed(path, **options)

    def recording(vault: Vault, record: dict[str, object], flush: Callable[[int], None]) -> None:
        if record["path"] == middle.path:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        recorded(vault, record, flush)

    def naming(vault: Vault, name: str, flush: Callable[[int], None]) -> None:
        if name == "2":  # The middle copy's entry, in a new vault.
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        named(vault, name, flush)

    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "_make_directories", making if why == "directory" else made)
        patch.setattr(vault_bin, "_write_copy", filling if why == "write" else written)
        patch.setattr(vault_bin, "sha256_file", hashing if why == "other-bytes" else hashed)
        patch.setattr(
            vault_bin, "_write_temporary_record", recording if why == "record" else recorded
        )
        patch.setattr(vault_bin, "_name_record", naming if why == "record-name" else named)
        first, left_out, last = vault_bin.put_copies(vault, vault_db, batch, now=NOW)

    if why in ("path", "other-bytes"):
        assert isinstance(left_out, BinError)
    else:
        assert isinstance(left_out, OSError) and not isinstance(left_out, BinError)
    assert isinstance(first, vault_bin.Entry) and isinstance(last, vault_bin.Entry)
    assert vault_bin.entries(vault_db) == [first, last]
    assert (vault.root / first.location).read_bytes() == note(1)
    assert (vault.root / last.location).read_bytes() == note(3)
    assert sorted(path.name for path in (vault.root / BIN).iterdir()) == sorted(
        [str(first.id), str(last.id)]
    )
    assert vault_bin.check(vault, vault_db).problems == 0


@pytest.mark.parametrize("failing", ["the vault's directory", "a full flush", "the second"])
def test_an_error_no_copy_gets_past_keeps_none_of_the_batch_and_raises(
    failing: str, monkeypatch: pytest.MonkeyPatch, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """An error no copy can get past, as a flush of the vault's directory, for .bin/'s name, or
    either of the batch's full flushes failing on a failing disk, raises, and clears every copy
    of the batch: no entry, file or directory is left (#339)."""
    handing, flushing = vault_bin._hand_over_directory, vault_bin.fsync_directory
    flushed = itertools.count()

    def handing_over(directory: Path) -> None:
        if directory == vault.root:
            fail()
        handing(directory)

    def flushing_fully(directory: Path) -> None:
        if next(flushed) == (0 if failing == "a full flush" else 1):
            fail()
        flushing(directory)

    with monkeypatch.context() as patch:
        if failing == "the vault's directory":
            patch.setattr(vault_bin, "_hand_over_directory", handing_over)
        else:
            patch.setattr(vault_bin, "fsync_directory", flushing_fully)
        with pytest.raises(OSError, match="the flush failed"):
            vault_bin.put_copies(vault, vault_db, copies_of(3), now=NOW)

    assert vault_bin.entries(vault_db) == []
    assert list((vault.root / BIN).iterdir()) == []
    assert vault_bin.check(vault, vault_db).problems == 0


def test_a_batch_hands_each_name_and_byte_to_the_drive_then_makes_two_full_flushes(
    monkeypatch: pytest.MonkeyPatch, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """What a batch of two copies flushes, in order (#339). One transaction records both
    entries. A plain fsync() hands the drive the vault's directory, for .bin/'s name, and .bin/,
    once for the batch, then each level of each entry's own directory; then each copy and its
    directory; then each record, under its temporary name. A full flush puts all that on the disk,
    each record's bytes before it takes its name; each entry's directory is handed over again for
    its record's name; a second full flush, and one transaction holds both entries."""
    made: list[tuple[str, str]] = []
    real = vault_bin.transaction

    def where(descriptor: int) -> str:
        opened = os.fstat(descriptor)
        (path,) = [
            each
            for each in (vault.root, *vault.root.rglob("*"))
            if os.path.samestat(each.lstat(), opened)
        ]
        return path.relative_to(vault.root).as_posix()

    def flushing(descriptor: int) -> None:
        made.append(("full", where(descriptor)))

    def flushing_directory(path: Path) -> None:
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            flushing(descriptor)
        finally:
            os.close(descriptor)

    @contextlib.contextmanager
    def committing(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        with real(connection) as opened:
            yield opened
        made.append(("commit", ""))

    with monkeypatch.context() as patch:
        patch.setattr(
            vault_bin, "_hand_over", lambda descriptor: made.append(("hand", where(descriptor)))
        )
        patch.setattr(vault_bin, "full_fsync", flushing)
        patch.setattr(vault_bin, "fsync_directory", flushing_directory)
        patch.setattr(vault_bin, "transaction", committing)
        first, second = vault_bin.put_copies(vault, vault_db, copies_of(2), now=NOW)

    assert isinstance(first, vault_bin.Entry) and isinstance(second, vault_bin.Entry)

    def levels(entry: vault_bin.Entry) -> list[tuple[str, str]]:
        own = f"{BIN}/{entry.id}"
        return [("hand", own), *(("hand", f"{own}/{level}") for level in above_cur)]

    above_cur = ["Maildir", "Maildir/work", "Maildir/work/INBOX"]
    assert made == [
        ("commit", ""),
        ("hand", "."),
        ("hand", BIN),
        *levels(first),
        *levels(second),
        ("hand", first.location),
        ("hand", parent(first.location)),
        ("hand", second.location),
        ("hand", parent(second.location)),
        ("hand", f"{BIN}/{first.id}/{vault_bin._RECORD_TEMPORARY}"),
        ("hand", f"{BIN}/{second.id}/{vault_bin._RECORD_TEMPORARY}"),
        ("full", BIN),
        ("hand", f"{BIN}/{first.id}"),
        ("hand", f"{BIN}/{second.id}"),
        ("full", BIN),
        ("commit", ""),
    ]


@dataclass
class Change:
    """A change the bin made in the vault, which a power cut undoes until it is on the disk
    (:class:`Drive`).

    Attributes:
        identity: The device and inode of the directory a name changed in; for bytes written to
            a file the bin made, the file's own.
        names: The names it changed there; none for bytes.
        undo: What undoes it.
        handed: Whether a flush has handed it to the drive.
        lasting: Whether it is on the disk.
    """

    identity: tuple[int, int]
    names: tuple[str, ...]
    undo: Callable[[], None]
    handed: bool = False
    lasting: bool = False


class Drive:
    """The disk under the bin, and the drive's cache in front of it, as macOS's flushes see
    them, on which a test plays crashes and power cuts (#339).

    Each change the bin makes in the vault waits in memory: a name made, renamed or removed in
    a directory (``mkdir``, a file made with ``O_CREAT``, ``replace``, ``unlink``, ``rmdir``), and
    the bytes of a file it made. A plain ``fsync()`` of the directory, or of the file
    (``_hand_over()``), hands its changes to the drive; a full flush (``full_fsync()``,
    ``fsync_directory()``) hands over its own, then puts everything handed over on the disk, as
    ``F_FULLFSYNC`` does (fcntl(2)). A power cut (:meth:`cut`) undoes every change not on the
    disk, the latest first: a name made goes, with all below it; one removed comes back, a
    directory empty and a file with its bytes; a rename goes back; a file's bytes are lost. A
    change in a directory that has gone is gone for good. Linux's ``fsync()``, which puts its
    own changes on the disk at once, can only make more of them last.

    The bin's writes, flushes and commits are counted from 0, and :meth:`arm` puts a crash just
    before one of them: from then on each of them crashes too, as the process is dead, so no
    handler of the bin's gets to clean up. After each commit, every held entry's file and record
    must be on the disk: each name on its path, from ``.bin/`` down, and their bytes.

    Attributes:
        events: How many writes, flushes and commits the bin has made since :meth:`arm`.
    """

    def __init__(self, vault: Vault, patch: pytest.MonkeyPatch) -> None:
        """Watch the bin's writes, flushes and commits on a vault, until the patch is undone."""
        self.events = 0
        self._vault = vault
        self._crash_at: int | None = None
        self._dead = False
        self._changes: list[Change] = []
        self._real = (os.mkdir, os.open, os.replace, os.unlink, os.rmdir)
        committing = vault_bin.transaction

        @contextlib.contextmanager
        def transaction(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
            self._event()  # Dead already: nothing begins.
            with committing(connection) as opened:
                yield opened
                self._event()  # A crash just before the commit: rolled back.
            self._check_held(connection)

        def by_path(path: Path) -> None:
            descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)  # As fsync_directory().
            try:
                self._flush(descriptor, full=True)
            finally:
                os.close(descriptor)

        patch.setattr(vault_bin.os, "mkdir", self._mkdir)
        patch.setattr(vault_bin.os, "open", self._open)
        patch.setattr(vault_bin.os, "replace", self._replace)
        patch.setattr(vault_bin.os, "unlink", self._unlink)
        patch.setattr(vault_bin.os, "rmdir", self._rmdir)
        patch.setattr(vault_bin, "_hand_over", lambda number: self._flush(number, full=False))
        patch.setattr(vault_bin, "full_fsync", lambda number: self._flush(number, full=True))
        patch.setattr(vault_module, "full_fsync", lambda number: self._flush(number, full=True))
        patch.setattr(vault_bin, "fsync_directory", by_path)
        patch.setattr(vault_bin, "transaction", transaction)

    def arm(self, crash_at: int | None) -> None:
        """Count from 0 again, and crash just before that write, flush or commit, or at none."""
        self.events, self._crash_at, self._dead = 0, crash_at, False

    def cut(self, *, reordered: bool = False) -> None:
        """Cut the power: undo each change not on the disk, the latest first.

        Args:
            reordered: Whether the drive had written out every name handed to it, and none of
                the bytes, as a drive may reorder what it was handed (fsync(2)).
        """
        for change in reversed(self._changes):
            if reordered and change.handed and change.names:
                change.lasting = True
            if not change.lasting:
                change.undo()
        self._changes = [change for change in self._changes if change.lasting]

    def _event(self) -> None:
        """Count a write, flush or commit, or crash before it."""
        if self._dead:
            raise Crash
        index, self.events = self.events, self.events + 1
        if index == self._crash_at:
            self._dead = True
            raise Crash

    def _flush(self, descriptor: int, *, full: bool) -> None:
        """Hand a file's or a directory's changes to the drive, and if ``full``, put everything
        handed over on the disk."""
        self._event()
        identity = self._identity(os.fstat(descriptor))
        for change in self._changes:
            change.handed = change.handed or change.identity == identity
            change.lasting = change.lasting or (full and change.handed)

    def _check_held(self, connection: sqlite3.Connection) -> None:
        """Make sure each held entry's file and record, names and bytes, are on the disk."""
        for entry_id, path in connection.execute("SELECT id, path FROM bin WHERE state = 'held'"):
            own = self._vault.root / BIN / str(entry_id)
            directory = self._vault.root
            for name in (BIN, str(entry_id), *path.split("/")):
                assert self._lasting(directory, name), f"entry {entry_id}: {name} in {directory}"
                directory = directory / name
            assert self._lasting(own, vault_bin.RECORD), f"entry {entry_id}'s record's name"
            for each in (directory, own / vault_bin.RECORD):
                identity = self._identity(each.lstat())
                assert not any(
                    not change.lasting and change.identity == identity and not change.names
                    for change in self._changes
                ), f"entry {entry_id}: the bytes of {each}"

    def _lasting(self, directory: Path, name: str) -> bool:
        """Say whether every change to a name in a directory is on the disk."""
        identity = self._identity(directory.stat())
        return not any(
            not change.lasting and change.identity == identity and name in change.names
            for change in self._changes
        )

    @staticmethod
    def _identity(found: os.stat_result) -> tuple[int, int]:
        """A file's or a directory's device and inode."""
        return found.st_dev, found.st_ino

    def _where(self, identity: tuple[int, int]) -> Path | None:
        """Find a directory or a file in the vault by its device and inode, if it is there."""
        for path in (self._vault.root, *self._vault.root.rglob("*")):
            if self._identity(path.lstat()) == identity:
                return path
        return None

    def _parent(
        self, path: str | os.PathLike[str], directory: int | None
    ) -> tuple[int, int] | None:
        """The identity of the directory a name is in, when it is the vault's own; else None."""
        if directory is not None:
            found = os.fstat(directory)
        else:
            found = os.stat(os.path.dirname(os.fspath(path)))
        identity = self._identity(found)
        return identity if self._where(identity) is not None else None

    def _note(
        self, identity: tuple[int, int], names: tuple[str, ...], undo: Callable[[], None]
    ) -> None:
        """Keep a change, which waits in memory."""
        self._changes.append(Change(identity, names, undo))

    def _forget_in(self, identity: tuple[int, int]) -> None:
        """Forget every change in a directory, or to a file, gone for good, whose identity a new
        one may take."""
        self._changes = [change for change in self._changes if change.identity != identity]

    def _mkdir(
        self, path: str | os.PathLike[str], mode: int = 0o777, *, dir_fd: int | None = None
    ) -> None:
        """Make a directory, as ``os.mkdir()`` does; its name waits in its parent."""
        mkdir = self._real[0]
        self._event()
        mkdir(path, mode, dir_fd=dir_fd)
        parent, name = self._parent(path, dir_fd), os.path.basename(os.fspath(path))
        if parent is not None:
            self._note(parent, (name,), lambda: self._unmake(parent, name))

    def _open(
        self,
        path: str | os.PathLike[str],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        """Open a file, as ``os.open()`` does; one it makes has its name and its bytes wait."""
        opening = self._real[1]
        if not flags & os.O_CREAT:
            return opening(path, flags, mode, dir_fd=dir_fd)
        self._event()
        descriptor = opening(path, flags, mode, dir_fd=dir_fd)
        parent, name = self._parent(path, dir_fd), os.path.basename(os.fspath(path))
        if parent is not None:
            made = self._identity(os.fstat(descriptor))
            self._note(parent, (name,), lambda: self._unmake(parent, name))
            self._note(made, (), lambda: self._truncate(made))
        return descriptor

    def _replace(
        self,
        source: str | os.PathLike[str],
        target: str | os.PathLike[str],
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        """Rename over a name, as ``os.replace()`` does; both names wait in their directory."""
        replacing = self._real[2]
        self._event()
        parent = self._parent(target, dst_dir_fd)
        before = self._read(target, dst_dir_fd)
        replacing(source, target, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if parent is not None:
            names = (os.path.basename(os.fspath(source)), os.path.basename(os.fspath(target)))
            self._note(parent, names, lambda: self._unreplace(parent, *names, before))

    def _unlink(self, path: str | os.PathLike[str], *, dir_fd: int | None = None) -> None:
        """Delete a file, as ``os.unlink()`` does; its name's removal waits, with its bytes."""
        unlinking = self._real[3]
        self._event()
        try:
            found = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            unlinking(path, dir_fd=dir_fd)  # Raises, as it would.
            return
        data = self._read(path, dir_fd)
        unlinking(path, dir_fd=dir_fd)
        parent, name = self._parent(path, dir_fd), os.path.basename(os.fspath(path))
        self._forget_in(self._identity(found))
        if parent is not None and data is not None:
            self._note(parent, (name,), lambda: self._restore(parent, name, data))

    def _rmdir(self, path: str | os.PathLike[str], *, dir_fd: int | None = None) -> None:
        """Remove a directory, as ``os.rmdir()`` does; its name's removal waits."""
        removing = self._real[4]
        self._event()
        found = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
        removing(path, dir_fd=dir_fd)
        parent, name = self._parent(path, dir_fd), os.path.basename(os.fspath(path))
        self._forget_in(self._identity(found))
        if parent is not None:
            self._note(parent, (name,), lambda: self._restore(parent, name, None))

    def _read(self, path: str | os.PathLike[str], directory: int | None) -> bytes | None:
        """Read a regular file's bytes by its name, if one is there."""
        try:
            descriptor = self._real[1](path, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
        except OSError:
            return None
        with os.fdopen(descriptor, "rb") as file:
            return file.read() if stat.S_ISREG(os.fstat(file.fileno()).st_mode) else None

    def _unmake(self, parent: tuple[int, int], name: str) -> None:
        """Undo a name made: it goes, with whatever is below it."""
        directory = self._where(parent)
        if directory is not None and os.path.lexists(directory / name):
            self._remove(directory / name)

    def _remove(self, path: Path) -> None:
        """Remove a file, or a directory and all below it, with the real calls."""
        if path.is_dir() and not path.is_symlink():
            for each in path.iterdir():
                self._remove(each)
            self._real[4](path)
        else:
            self._real[3](path)

    def _truncate(self, identity: tuple[int, int]) -> None:
        """Undo the bytes written to a file: they never reached the disk."""
        found = self._where(identity)
        if found is not None:
            os.truncate(found, 0)

    def _unreplace(
        self, parent: tuple[int, int], source: str, target: str, before: bytes | None
    ) -> None:
        """Undo a rename over a name: it goes back, and what the name had comes back."""
        directory = self._where(parent)
        if directory is not None and os.path.lexists(directory / target):
            self._real[2](directory / target, directory / source)
            if before is not None:
                (directory / target).write_bytes(before)

    def _restore(self, parent: tuple[int, int], name: str, data: bytes | None) -> None:
        """Undo a name removed: a file comes back with its bytes, a directory empty."""
        directory = self._where(parent)
        if directory is None or os.path.lexists(directory / name):
            return
        if data is None:
            self._real[0](directory / name, 0o700)
        else:
            (directory / name).write_bytes(data)


def test_a_crash_or_a_power_cut_at_any_step_of_a_batch_leaves_what_recovery_settles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An oracle (#339). A batch of two copies, into a vault with no .bin/ yet, meets a crash
    just before each of its writes, flushes and commits in turn, and a power cut with it or not
    (:class:`Drive`), one that loses whatever isn't on the disk, or one whose drive had written
    out the names it was handed and none of the bytes. Every record is whole then, or absent.
    Then the next bin operation's recovery runs, and a power cut follows it. Each held entry is
    on the disk at the commit that holds it, names and bytes, the batch's and the recovery's
    alike. In the end there is an entry for each copy whose file read back whole after the
    crash, and none for any other: each held, its file whole and its record beside it, and
    check() finds nothing out of place, no stray file included."""
    template = open_vault(tmp_path / "template", create=True)
    template.open_db().close()
    batch = copies_of(2)
    data = {copy.path: copy.data for copy in batch}
    runs = itertools.count()

    def run(crash_at: int | None, cut: str | None) -> tuple[int, int]:
        """On a copy of the template, keep the batch meeting a crash, then recover; say how many
        writes, flushes and commits the batch made, and how many copies were kept."""
        root = tmp_path / str(next(runs))
        shutil.copytree(template.root, root, symlinks=True)
        vault = open_vault(root)
        case = f"a crash before step {crash_at}, and {cut or 'no'} power cut"
        with contextlib.closing(vault.open_db()) as vault_db:
            vault_db.execute("PRAGMA synchronous = OFF")  # No power is cut for real here.
            with monkeypatch.context() as patch:
                drive = Drive(vault, patch)
                drive.arm(crash_at)
                with contextlib.suppress(Crash):
                    vault_bin.put_copies(vault, vault_db, batch, now=NOW)
                made = drive.events
                if cut is not None:
                    drive.cut(reordered=cut == "a reordered")
                for record in (vault.root / BIN).glob(f"*/{vault_bin.RECORD}"):
                    json.loads(record.read_bytes())  # Whole, or it wouldn't be there.
                whole = {
                    each.id
                    for each in vault_bin.entries(vault_db)
                    if each.state == HELD
                    or (
                        (vault.root / each.location).is_file()
                        and hashlib.sha256((vault.root / each.location).read_bytes()).hexdigest()
                        == each.sha256
                    )
                }
                drive.arm(None)
                vault_bin.recover(vault, vault_db)
                drive.cut()
            found = vault_bin.check(vault, vault_db)
            assert (found.unsettled, found.problems) == ([], 0), f"{case}: {found}"
            assert {each.id for each in found.entries} == whole, case
            for each in found.entries:
                assert each.state == HELD, case
                assert (vault.root / each.location).read_bytes() == data[each.path], case
                assert record_of(vault, each) == vault_bin._record_of(vault_db, each.id), case
        return made, len(found.entries)

    steps, kept = run(None, None)
    assert kept == 2 and steps >= 40  # Every write, flush and commit of it counted.
    endings = []
    for crash_at in range(steps):
        for cut in (None, "a", "a reordered"):
            endings.append(run(crash_at, cut)[1])
    # Every outcome is seen: none kept, one, and both, though a crash came before the end.
    assert set(endings) == {0, 1, 2}


# --- Restoring past a rewritten twin (#215) ---------------------------------------------------


def archived_elsewhere(
    server: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    data: bytes,
) -> Path:
    """Archive a removed file's bytes again from another folder, to a file of their own, as
    after another client moved the message there: the vault's other file of the same bytes.

    Returns:
        That file.
    """
    server.add_message("Archive", data, internal_date=WHEN)
    server.expunge("INBOX", [1])
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    sha256 = hashlib.sha256(data).hexdigest()
    ((twin,),) = rows(vault_db, "SELECT id FROM messages WHERE sha256 = ?", sha256)
    return file_of(vault, vault_db, twin)


def rewrite(path: Path) -> None:
    """Rewrite a file to other bytes of the same length, as another program, a sync tool or a
    disk fault may, though the app never rewrites a file (D2): its last byte changed."""
    data = bytearray(path.read_bytes())
    data[-1] ^= 0x01
    path.write_bytes(bytes(data))


@pytest.mark.parametrize("left", ["rewritten", "gone"])
def test_restoring_goes_ahead_once_no_other_file_holds_the_same_bytes(
    left: str,
    archived: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """The vault keeps one file for the same bytes (D2), but a row alone doesn't hold them:
    once the other file is rewritten to other bytes of the same length, or is gone, the bin's
    copy is the account's one whole file of those bytes, and restoring it puts it back byte for
    byte, with its row, rather than leave it for the purge (acceptance criterion 1). The other
    file is left as it is, for doctor to report."""
    row = message_rows(vault_db)[0]
    path = file_of(vault, vault_db, row)
    data, before = path.read_bytes(), rows(vault_db, "SELECT * FROM messages WHERE id = ?", row)
    entry = vault_bin.remove(vault, vault_db, row, now=NOW)
    twin = archived_elsewhere(archived, cache, vault, vault_db, data)
    with pytest.raises(BinError, match="same bytes"):  # While it holds them, as before.
        vault_bin.restore(vault, vault_db, entry.id)
    if left == "rewritten":
        rewrite(twin)
    else:
        twin.unlink()

    restored = vault_bin.restore(vault, vault_db, entry.id)

    assert restored.message_row == row and path.read_bytes() == data
    assert rows(vault_db, "SELECT * FROM messages WHERE id = ?", row) == before
    assert vault_bin.entries(vault_db) == []
    found, relative = doctor(vault, vault_db), twin.relative_to(vault.root).as_posix()
    if left == "rewritten":
        assert twin.read_bytes() != data and (found.changed, found.missing) == ([relative], [])
    else:
        assert (found.changed, found.missing) == ([], [relative])


@pytest.mark.parametrize("why", ["EACCES", "EIO"])
def test_restoring_is_refused_while_a_file_that_may_hold_the_same_bytes_cant_be_read(
    why: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """Another file of the same bytes that can't be read, as one this user may not read
    (EACCES) or one on a failing disk (EIO), may hold them still: the restore is refused,
    naming it and why, and changes nothing, rather than risk a second file of the same bytes
    (D2). Once it can be read, holding other bytes, the restore goes ahead."""
    row = message_rows(vault_db)[0]
    data = file_of(vault, vault_db, row).read_bytes()
    entry = vault_bin.remove(vault, vault_db, row, now=NOW)
    twin = archived_elsewhere(archived, cache, vault, vault_db, data)
    rewrite(twin)  # Only reading it tells that it holds other bytes.
    census, before = mail_files(vault), rows(vault_db, "SELECT * FROM messages")
    hashed = vault_bin.sha256_file

    def failing(path: Path, **options: int) -> str | None:
        if path == twin:
            raise OSError(errno.EIO, os.strerror(errno.EIO))  # No path: a read that failed.
        return hashed(path, **options)

    mode = stat.S_IMODE(twin.lstat().st_mode)
    with monkeypatch.context() as patch:
        if why == "EIO":
            patch.setattr(vault_bin, "sha256_file", failing)
        else:
            twin.chmod(0o000)
        try:
            if why == "EACCES" and os.access(twin, os.R_OK):
                pytest.skip("this user can read a file it has no permission for")
            with pytest.raises(BinError) as refused_so:
                vault_bin.restore(vault, vault_db, entry.id)
        finally:
            twin.chmod(mode)

    reason = os.strerror(errno.EIO if why == "EIO" else errno.EACCES)
    assert str(refused_so.value) == (
        f"entry {entry.id} wasn't restored: another file of your vault, "
        f"{twin.relative_to(vault.root).as_posix()} ({reason}), can't be read to tell whether "
        "it holds the same bytes, and your vault keeps one file for the same bytes"
    )
    assert vault_bin.entries(vault_db) == [entry] and mail_files(vault) == census
    assert rows(vault_db, "SELECT * FROM messages") == before

    assert vault_bin.restore(vault, vault_db, entry.id).message_row == row


# --- Never waiting on a FIFO (#215) -----------------------------------------------------------


def on_its_own[T](vault: Vault, call: Callable[[sqlite3.Connection], T]) -> Callable[[], T]:
    """Make a bin call to run on a thread of its own, with a vault.db connection of its own, as
    each thread needs (:func:`~tests.conftest.at_once`)."""

    def run() -> T:
        with contextlib.closing(vault.open_db()) as vault_db:
            return call(vault_db)

    return run


def test_a_fifo_where_the_other_file_was_holds_up_no_restore(
    archived: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A FIFO put where the other file of the same bytes was holds no bytes, and is never
    waited on: the restore goes ahead at once, and leaves the FIFO as it is (#215)."""
    row = message_rows(vault_db)[0]
    path = file_of(vault, vault_db, row)
    data = path.read_bytes()
    entry = vault_bin.remove(vault, vault_db, row, now=NOW)
    twin = archived_elsewhere(archived, cache, vault, vault_db, data)
    twin.unlink()
    os.mkfifo(twin)

    restored = at_once(on_its_own(vault, lambda db: vault_bin.restore(vault, db, entry.id)), twin)

    assert restored.message_row == row and path.read_bytes() == data
    assert stat.S_ISFIFO(twin.lstat().st_mode)


@pytest.mark.parametrize("cut", ["copy", "copy-hashed", "restore"])
def test_a_fifo_where_recovery_reads_a_file_is_never_waited_on(
    cut: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A FIFO put where a crash left a file that recovery reads holds nothing up: a copy
    put_bytes was writing, in the bin, which recovery hashes, or opens to flush once it has
    hashed it whole (copy-hashed: the FIFO came just after); and a restore's file back at its
    path, which it hashes. Recovery leaves the entry, as one whose file can't be read; check()
    counts it as one that can't be looked at, and says why (acceptance criterion 2)."""
    if cut == "restore":
        entry = cut_short(monkeypatch, vault, vault_db, message_rows(vault_db)[0], "restore")
        fifo = vault.root / entry.path
    else:
        entry = cut_short_copy(monkeypatch, vault, vault_db, whole=True)
        fifo = vault.root / entry.location
    fifo.unlink()
    os.mkfifo(fifo)
    if cut == "copy-hashed":  # Hashed whole just before the FIFO came, as recovery decides.
        hashed = vault_bin.sha256_file

        def whole(path: Path, **options: int) -> str | None:
            return entry.sha256 if path == fifo else hashed(path, **options)

        monkeypatch.setattr(vault_bin, "sha256_file", whole)

    settled = at_once(on_its_own(vault, lambda db: vault_bin.recover(vault, db)), fifo)

    assert settled == [] and vault_bin.entries(vault_db) == [entry]
    assert stat.S_ISFIFO(fifo.lstat().st_mode)
    if cut != "copy-hashed":  # check() hashes it too, where nothing comes between.
        found = at_once(on_its_own(vault, lambda db: vault_bin.check(vault, db)), fifo)
        relative = fifo.relative_to(vault.root).as_posix()
        assert found.unreachable == [(entry, f"{relative}: not a regular file")]


def test_a_fifo_named_bin_holds_up_no_recovery(
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A FIFO put where .bin/ was, as PR #260's review probed, is no directory to flush, and
    holds up neither check() nor a recovery: a purge cut short after its delete is ended at
    once, as when .bin/ has gone, and the FIFO is left as it is (#215)."""
    cut = cut_short_after_the_delete(monkeypatch, vault, vault_db, message_rows(vault_db)[0])
    fifo = vault.root / BIN
    shutil.rmtree(fifo)
    os.mkfifo(fifo)

    found = at_once(on_its_own(vault, lambda db: vault_bin.check(vault, db)), fifo)
    settled = at_once(on_its_own(vault, lambda db: vault_bin.recover(vault, db)), fifo)

    # The next bin operation ends the purge, as its file has gone.
    assert (found.unsettled, found.problems) == ([(cut, Step.END_PURGE)], 0)
    assert settled == [cut] and vault_bin.entries(vault_db) == []
    assert stat.S_ISFIFO(fifo.lstat().st_mode)


@pytest.mark.parametrize("reads", ["check", "removal"])
def test_a_fifo_swapped_in_after_a_look_holds_up_neither_check_nor_a_removal(
    reads: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A FIFO swapped in for a file just after a look by its name found the file: check()'s
    hash of a held entry counts it as one that can't be looked at, saying why (#149), and a
    removal's hash of the file it moves refuses it, recording nothing; each at once (#215)."""
    row = message_rows(vault_db)[0]
    if reads == "check":
        entry = vault_bin.remove(vault, vault_db, row, now=NOW)
        fifo = vault.root / entry.location
    else:
        fifo = file_of(vault, vault_db, row)
    looked = fifo.lstat()  # What the look found: the whole file.
    fifo.unlink()
    os.mkfifo(fifo)
    lstat = os.lstat

    def as_it_was(path: str | Path, *args: object, **options: object) -> os.stat_result:
        return looked if Path(os.fsdecode(path)) == fifo else lstat(path, *args, **options)

    monkeypatch.setattr(os, "lstat", as_it_was)
    if reads == "check":
        found = at_once(on_its_own(vault, lambda db: vault_bin.check(vault, db)), fifo)
        assert found.unreachable == [(entry, f"{entry.location}: not a regular file")]
    else:
        with pytest.raises(vault_module.NotRegularFile):
            at_once(on_its_own(vault, lambda db: vault_bin.remove(vault, db, row, now=NOW)), fifo)
        assert vault_bin.entries(vault_db) == [] and message_rows(vault_db)[0] == row
    assert stat.S_ISFIFO(lstat(fifo).st_mode)


def test_describe_never_waits_on_a_fifo_where_an_entrys_file_was(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """bin list and the bin screen name an entry by its headers: a FIFO where its file was in
    the bin says nothing, at once, rather than hold up the list (acceptance criterion 2)."""
    entry = vault_bin.remove(vault, vault_db, message_rows(vault_db)[0], now=NOW)
    fifo = vault.root / entry.location
    fifo.unlink()
    os.mkfifo(fifo)

    assert at_once(lambda: vault_bin.describe(vault, entry), fifo) == (None, None)


# --- A moved file's length and hash, from one read (#309) -------------------------------------

#: What another program writes to the end of a vault file, in the tests below.
APPENDED = b"X-Appended: by another program\r\n"


def test_a_file_grown_after_the_look_is_recorded_by_the_bytes_read(
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A file another program appends to between a removal's look at it and its read, as a
    patched open does, is recorded with the length and the sha256 of the bytes read, the grown
    ones: never the length the look found with the hash of other bytes, which check() would
    take for a file changed in the bin (#309, acceptance criterion 3)."""
    row = message_rows(vault_db)[0]
    path = file_of(vault, vault_db, row)
    grown = path.read_bytes() + APPENDED
    opened = os.open

    def growing(name: str | Path, flags: int, *args: object, **options: object) -> int:
        if Path(os.fsdecode(name)) == path and path.read_bytes() != grown:
            with path.open("ab") as file:
                file.write(APPENDED)
        return opened(name, flags, *args, **options)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", growing)
        entry = vault_bin.remove(vault, vault_db, row, now=NOW)

    assert (vault.root / entry.location).read_bytes() == grown
    assert (entry.size, entry.sha256) == (len(grown), hashlib.sha256(grown).hexdigest())
    assert vault_bin.check(vault, vault_db).problems == 0


@pytest.mark.parametrize("change", ["grows", "shrinks"])
def test_a_file_whose_length_changes_while_it_is_read_is_refused(
    change: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A file whose length changes once its descriptor has said what it is, as another program
    appending to it or cutting it short would, is refused, saying so: nothing moves, and nothing
    is recorded, rather than an entry with the length of one set of bytes and the sha256 of
    another. Once it stays as it is, it is removed (#309, acceptance criterion 3)."""
    row = message_rows(vault_db)[0]
    path = file_of(vault, vault_db, row)
    data = path.read_bytes()
    looked, before = path.stat(), set(on_disk(vault))
    fstat, changed = os.fstat, []

    def changing(descriptor: int) -> os.stat_result:
        found = fstat(descriptor)
        if not changed and os.path.samestat(found, looked):
            changed.append(descriptor)  # Just after the descriptor said how long the file is.
            if change == "grows":
                with path.open("ab") as file:
                    file.write(APPENDED)
            else:
                os.truncate(path, len(data) // 2)
        return found

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", changing)
        with pytest.raises(BinError) as refused:
            vault_bin.remove(vault, vault_db, row, now=NOW)

    assert changed, "the file was never read through a descriptor"
    assert str(refused.value) == (
        f"{path} changed while it was read, so nothing was removed; try again"
    )
    assert vault_bin.entries(vault_db) == [] and message_rows(vault_db)[0] == row
    assert set(on_disk(vault)) == before

    now = path.read_bytes()
    entry = vault_bin.remove(vault, vault_db, row, now=NOW)
    assert (entry.size, entry.sha256) == (len(now), hashlib.sha256(now).hexdigest())


# --- Flushing the levels a move finds (#215) --------------------------------------------------


def test_a_move_flushes_each_level_it_found_before_its_rename(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Each level of the directory a move puts its file in is flushed in its parent, once,
    before the rename, and so before the move is recorded: the levels it makes as it makes them,
    and those it finds there, which an earlier run may have made and stopped short of flushing,
    in a run of their own. A removal into a .bin/ there already, a restore into its folder's
    directories, a copy of deleted mail into a .bin/ there already, and a restore into a folder
    whose directories are partly there (acceptance criterion 4)."""
    first, second = message_rows(vault_db)[:2]
    vault_bin.remove(vault, vault_db, first, now=NOW)  # Makes .bin/.

    with flushes(vault, vault_db, making=True) as removing:
        entry = vault_bin.remove(vault, vault_db, second, now=NOW)
    home, waiting = parent(entry.path), parent(entry.location)
    made = above(entry.location)[1:]  # Below .bin/, every level is made: the id is new.
    record = [each.path for each in recording(entry.id, {})]  # Then its record's (#130).
    assert [each.path for each in removing] == [*made, ".", home, waiting, *record]
    assert [each.entries[entry.id] for each in removing] == [(MOVING, "vault")] * (
        len(made) + 1
    ) + [(MOVING, "bin")] * 4

    with flushes(vault, vault_db, making=True) as restoring:
        vault_bin.restore(vault, vault_db, entry.id)
    assert [each.path for each in restoring] == [*above(entry.path), home, waiting, BIN]
    assert [each.entries.get(entry.id) for each in restoring] == [(RESTORING, "bin")] * len(
        above(entry.path)
    ) + [(RESTORING, "vault")] * 2 + [None]

    with flushes(vault, vault_db, making=True) as keeping:
        copy = vault_bin.put_bytes(vault, vault_db, note(5), path=COPY_PATH, now=NOW)
    made = above(copy.location)[1:]
    assert [each.path for each in keeping] == [
        *made,
        ".",
        copy.location,
        parent(copy.location),
        *(each.path for each in recording(copy.id, {})),
    ]

    elsewhere = "Maildir/work/Gone/cur/1-9:2,.eml"  # A folder the vault has no directory for.
    gone = vault_bin.put_bytes(vault, vault_db, note(9), path=elsewhere, now=NOW)
    with flushes(vault, vault_db, making=True) as restoring:
        vault_bin.restore(vault, vault_db, gone.id)
    # Maildir/ and work/ found, each flushed in its parent; Gone/ and cur/ made, each so too.
    made_there, found_there = ["Maildir/work", "Maildir/work/Gone"], [".", "Maildir"]
    assert sorted(made_there + found_there) == above(elsewhere)
    assert [each.path for each in restoring] == [
        *made_there,
        *found_there,
        parent(elsewhere),
        parent(gone.location),
        BIN,
    ]
    assert (vault.root / elsewhere).read_bytes() == note(9)


@pytest.mark.parametrize("move", ["removal", "restore", "copy"])
def test_a_move_whose_found_level_cant_be_flushed_moves_nothing(
    move: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A level a move found that can't be flushed, as on a failing disk, stops the move before
    its rename: the error is the caller's, and the move is undone at once, so the file stays
    where it was and the vault is as it was (#215)."""
    first, second = message_rows(vault_db)[:2]
    held = vault_bin.remove(vault, vault_db, first, now=NOW)  # Makes .bin/.
    path = file_of(vault, vault_db, second)
    census, before = mail_files(vault), rows(vault_db, "SELECT * FROM messages")
    flush, failed = vault_bin.fsync_directory, []

    def failing_once(directory: Path) -> None:
        if not failed:
            failed.append(directory.relative_to(vault.root).as_posix())
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        flush(directory)

    with monkeypatch.context() as patch, pytest.raises(OSError, match="Input/output"):
        patch.setattr(vault_bin, "fsync_directory", failing_once)
        if move == "removal":
            vault_bin.remove(vault, vault_db, second, now=NOW)
        elif move == "restore":
            vault_bin.restore(vault, vault_db, held.id)
        else:
            vault_bin.put_bytes(vault, vault_db, note(5), path=COPY_PATH, now=NOW)

    assert failed == ["."]  # The vault's directory, which names .bin/ or Maildir/.
    assert vault_bin.entries(vault_db) == [held]
    assert mail_files(vault) == census and rows(vault_db, "SELECT * FROM messages") == before
    assert path.is_file() and (vault.root / held.location).is_file()
    assert doctor(vault, vault_db).problems == 0


# --- doctor and rebuild-index -----------------------------------------------------------------


def test_doctor_leaves_the_bin_out_and_check_lists_it(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """doctor's check is of the vault's files: a removed file isn't an orphan, nor its row
    missing. check() lists the bin's entries, and the bin's own problems apart: a file gone
    from it, one changed, and one no entry names (acceptance criterion 4)."""
    first, second, third = (
        vault_bin.remove(vault, vault_db, row, now=NOW) for row in message_rows(vault_db)
    )

    assert doctor(vault, vault_db).problems == 0
    clean = vault_bin.check(vault, vault_db)
    assert (clean.entries, clean.problems) == ([first, second, third], 0)
    assert clean.bytes == first.size + second.size + third.size

    (vault.root / first.location).unlink()
    (vault.root / second.location).write_bytes(b"changed")
    stray = vault.root / BIN / "99" / "stray.eml"
    stray.parent.mkdir()
    stray.write_bytes(note(8))
    (vault.root / BIN / ".DS_Store").write_bytes(b"Finder's own")

    found = vault_bin.check(vault, vault_db)

    assert (found.missing, found.changed) == ([first], [second])
    assert found.strays == [f"{BIN}/99/stray.eml"]
    assert found.problems == 3
    assert doctor(vault, vault_db).problems == 0


def test_check_takes_a_file_a_disk_lists_decomposed_for_its_entrys(
    monkeypatch: pytest.MonkeyPatch,
    server: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """HFS+, exFAT and FAT32 list a composed name decomposed, and find it by either spelling:
    the file of an entry removed from a folder named so is its entry's, never a stray."""
    name = "Entwürfe"
    server.add_folder(name)
    server.add_message(name, note(5), internal_date=WHEN)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    ((row,),) = rows(
        vault_db,
        "SELECT m.id FROM messages m JOIN folders f ON f.id = m.folder_id WHERE f.name = ?",
        name,
    )
    entry = vault_bin.remove(vault, vault_db, row, now=NOW)
    walk = os.walk

    def decomposing(top: Path, **options: object) -> Iterator[tuple[str, list[str], list[str]]]:
        """Walk as such a disk lists the names, decomposed."""
        for walked, directories, files in walk(top, **options):
            below = unicodedata.normalize("NFD", Path(walked).relative_to(vault.root).as_posix())
            spelled = [unicodedata.normalize("NFD", file) for file in files]
            yield str(vault.root / below), directories, spelled

    monkeypatch.setattr(vault_bin.os, "walk", decomposing)
    found = vault_bin.check(vault, vault_db)

    assert unicodedata.normalize("NFD", name) != name
    assert (found.entries, found.missing, found.strays, found.problems) == ([entry], [], [], 0)


# --- An entry that can't be looked at (#149) --------------------------------------------------


@contextlib.contextmanager
def out_of_sight(directory: Path, mode: int = 0o000) -> Iterator[None]:
    """Take away this user's permission to look into a directory, for real, then give it back.

    At 0o000 nothing in it can be looked at: ``lstat()`` of anything in it fails (EACCES). At
    0o300 what is in it can be looked at, and renamed, but the directory can't be opened, so it
    can't be flushed either, as #183's review probed. The test is skipped where this user can
    look anyway, as root can.

    Args:
        directory: The directory, in the test's own tmp_path.
        mode: Its mode meanwhile.
    """
    before = stat.S_IMODE(directory.lstat().st_mode)
    directory.chmod(mode)
    try:
        if not refused(directory, mode):
            pytest.skip("this user can look into a directory it has no permission for")
        yield
    finally:
        directory.chmod(before)


def refused(directory: Path, mode: int) -> bool:
    """Say whether this user is refused what a directory's ``mode`` takes away."""
    try:
        if mode & stat.S_IXUSR:  # Still searchable: opening it is what is taken away.
            os.close(os.open(directory, os.O_RDONLY))
        else:
            os.lstat(directory / "anything")
    except PermissionError:
        return True
    except FileNotFoundError:
        pass
    return False


def cut_short(
    monkeypatch: pytest.MonkeyPatch,
    vault: Vault,
    vault_db: sqlite3.Connection,
    message_row: int,
    move: str,
) -> vault_bin.Entry:
    """Leave a removal of a row's file, or the restore that follows it, between its two
    transactions, as a crash would: ``removal`` and ``restore`` after their rename, and
    ``removal-before`` and ``restore-before`` before it, their directories made. Recovery is
    dead meanwhile, so an entry an earlier call cut short stays so.

    Returns:
        Its entry, as the crash left it.
    """
    made = vault_bin._make_directories

    def made_then_crash(path: Path, root: Path) -> None:
        made(path, root)
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "_settle_now", lambda *args: None)  # Dead: nothing settles.
        patch.setattr(vault_bin, "recover", lambda *args: [])
        if move.startswith("restore"):
            entry = vault_bin.remove(vault, vault_db, message_row, now=NOW)
        if move == "removal":  # Just after its rename, past the flush of a .bin/ found (#215).
            moved = crash_once_moved(file_of(vault, vault_db, message_row))
            patch.setattr(vault_bin, "fsync_directory", moved)
        elif move == "restore":
            patch.setattr(vault_bin, "_put_back", crash)
        else:
            patch.setattr(vault_bin, "_make_directories", made_then_crash)
        with pytest.raises(Crash):
            if move.startswith("restore"):
                vault_bin.restore(vault, vault_db, entry.id)
            else:
                vault_bin.remove(vault, vault_db, message_row, now=NOW)
    (cut,) = [
        each
        for each in vault_bin.entries(vault_db)
        if each.message_row == message_row and each.state != HELD
    ]
    assert cut.state == (RESTORING if move.startswith("restore") else MOVING)
    return cut


@pytest.mark.parametrize("state", [HELD, MOVING, RESTORING, PURGING])
def test_check_counts_an_entry_whose_place_cant_be_looked_at(
    state: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """While this user may not look into an entry's directory, .bin/<id>/, check() counts it as
    a problem of its own, apart from missing, changed and stray files and from what the next
    bin operation settles by itself, with what can't be looked at and why. The recovery that
    bin operation runs leaves it as it is, as check() says; and once it can be looked at, the
    entry is as it was, and check() lists it as before (#149)."""
    row = message_rows(vault_db)[0]
    if state == HELD:
        entry = vault_bin.remove(vault, vault_db, row, now=NOW)
    elif state == PURGING:
        entry = cut_short_purge(monkeypatch, vault, vault_db, row)
    else:
        entry = cut_short(
            monkeypatch, vault, vault_db, row, "removal" if state == MOVING else "restore"
        )
    changes = vault_db.total_changes

    with out_of_sight(vault.root / BIN / str(entry.id)):
        found = vault_bin.check(vault, vault_db)
        assert vault_bin.recover(vault, vault_db) == []

    # A held entry's levels are looked at one by one; a cut-short one's file, as recovery does.
    looked = f"{BIN}/{entry.id}/{MAILDIR}" if state == HELD else entry.location
    assert found.unreachable == [(entry, f"{looked}: Permission denied")]
    assert (found.missing, found.changed, found.unsettled, found.strays) == ([], [], [], [])
    assert found.problems == 1
    assert vault_db.total_changes == changes and vault_bin.entries(vault_db) == [entry]
    again = vault_bin.check(vault, vault_db)
    settles = {MOVING: Step.FINISH_MOVE, RESTORING: Step.FINISH_RESTORE, PURGING: Step.HOLD_BACK}
    assert (again.unsettled, again.unreachable) == (
        [] if state == HELD else [(entry, settles[state])],
        [],
    )
    assert again.problems == 0


def cut_short_copy(
    monkeypatch: pytest.MonkeyPatch, vault: Vault, vault_db: sqlite3.Connection, *, whole: bool
) -> vault_bin.Entry:
    """Leave a copy put_bytes was writing, with a path in the folder of the vault's first file,
    as a crash would: read back whole, or cut short.

    Returns:
        Its entry, as the crash left it.
    """
    folder = file_of(vault, vault_db, message_rows(vault_db)[0]).parent.relative_to(vault.root)
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "_discard", lambda *args: None)
        patch.setattr(vault_bin, "fsync_directory", crash)
        with pytest.raises(Crash):
            vault_bin.put_bytes(vault, vault_db, note(4), path=f"{folder.as_posix()}/1-4:2,.eml")
    (cut,) = [each for each in vault_bin.entries(vault_db) if each.written]
    if not whole:
        (vault.root / cut.location).write_bytes(note(4)[:10])
    return cut


def taken(cut: vault_bin.Entry, after: vault_bin.Entry | None) -> Step:
    """Tell the step a recovery took with an entry a crash left unsettled by what it was doing,
    and what is left of it: held in the bin, or gone from it (#218).

    Args:
        cut: The entry as the crash left it.
        after: The entry once the recovery settled it, or None once it left the bin.
    """
    if after is None:  # Finished out of the bin, undone before it was in, ended or cleared.
        if cut.state == PURGING:
            return Step.END_PURGE
        if cut.state == RESTORING:
            return Step.FINISH_RESTORE
        return Step.CLEAR_COPY if cut.written else Step.UNDO_MOVE
    assert after.state == HELD
    if cut.state == PURGING:
        return Step.HOLD_BACK
    if cut.state == RESTORING:
        return Step.UNDO_RESTORE
    return Step.KEEP_COPY if cut.written else Step.FINISH_MOVE


@pytest.mark.parametrize("mode", [0o000, 0o300], ids=["unsearchable", "unreadable"])
@pytest.mark.parametrize("where", ["vault", "bin"])
@pytest.mark.parametrize(
    "move",
    [
        "removal-before",
        "removal",
        "restore-before",
        "restore",
        "purge",
        "purge-deleted",
        "copy",
        "copy-partial",
        "copy-deleted",
    ],
)
def test_check_says_an_entry_cant_be_looked_at_just_when_recovery_leaves_it(
    move: str,
    where: str,
    mode: int,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """An oracle: whatever move, purge or copy a crash cut short, and whichever cur/ of its this
    user may not search, or may search but not read, check() counts the entry as one that can't
    be looked at exactly when the recovery of the next bin operation leaves it as it is, and
    lists it as unsettled, no problem, when that recovery settles it (#149), with the step that
    recovery takes, as what is left of the entry shows (#218). A purge held back, and a removal
    undone before its rename, flush nothing, so a cur/ that can't be read doesn't stop them; a
    purge, or a copy's clearing, cut short after its delete flushes the bin's cur/ it deleted
    from first (#201); a purge and a copy need nothing of the vault's folder."""
    row = message_rows(vault_db)[0]
    if move.startswith("purge"):
        cut = cut_short_purge(monkeypatch, vault, vault_db, row)
    elif move.startswith("copy"):
        cut = cut_short_copy(monkeypatch, vault, vault_db, whole=move != "copy-partial")
    else:
        cut = cut_short(monkeypatch, vault, vault_db, row, move)
    if move.endswith("-deleted"):  # Cut short just after the delete, before its flush.
        (vault.root / cut.location).unlink()
    directory = (vault.root / (cut.path if where == "vault" else cut.location)).parent

    with out_of_sight(directory, mode):
        found = vault_bin.check(vault, vault_db)
        settled = vault_bin.recover(vault, vault_db)

    if settled:
        assert settled == [cut]
        step = taken(cut, vault_bin.entry(vault_db, cut.id))
        assert (found.unsettled, found.unreachable) == ([(cut, step)], [])
    else:
        assert vault_bin.entries(vault_db) == [cut]
        assert found.unsettled == []
        assert [each for each, _ in found.unreachable] == [cut]
    # A cur/ of the bin's that can't be listed hides whether a stray is in it: one problem of its
    # own, unless the line of an entry that can't be looked at for it names it already (#218).
    listed = f"{directory.relative_to(vault.root).as_posix()}: Permission denied"
    assert found.unreadable == ([listed] if where == "bin" and settled else [])
    assert found.problems == len(found.unreachable) + len(found.unreadable)
    # Which of the cases recovery settles, so that the oracle is seen to cover both outcomes.
    expected = {
        ("purge", "vault"): True,
        ("purge", "bin"): mode == 0o300,
        ("purge-deleted", "vault"): True,  # Its bin's cur/ is flushed, so it must open (#201).
        ("removal-before", "vault"): mode == 0o300,
        ("removal-before", "bin"): mode == 0o300,
        ("copy", "vault"): True,
        ("copy-partial", "vault"): True,
        ("copy-deleted", "vault"): True,
    }
    assert bool(settled) == expected.get((move, where), False)


def test_check_names_the_directory_a_recovery_cant_open_to_flush(
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A removal cut short after its rename, in a folder whose cur/ can be searched but not
    read: its file and its place can be looked at, but the folder can't be opened to flush it,
    so check() names the folder, which is what the user can put right (#183, #149)."""
    cut = cut_short(monkeypatch, vault, vault_db, message_rows(vault_db)[0], "removal")
    folder = (vault.root / cut.path).parent

    with out_of_sight(folder, 0o300):
        found = vault_bin.check(vault, vault_db)

    relative = folder.relative_to(vault.root).as_posix()
    assert found.unreachable == [(cut, f"{relative}: Permission denied")]


def test_a_held_entry_whose_bytes_cant_be_read_cant_be_looked_at(
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A held entry whose bytes can't be read, as on a failing disk, is neither missing nor
    changed but can't be looked at, with the system's reason; one whose place fails so too
    names it (#149)."""
    first, second = (
        vault_bin.remove(vault, vault_db, row, now=NOW) for row in message_rows(vault_db)[:2]
    )
    hashed = vault_bin.sha256_file

    def failing(path: Path) -> str:
        if path == vault.root / first.location:
            raise OSError(errno.EIO, os.strerror(errno.EIO))  # No path: a read that failed.
        return hashed(path)

    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "sha256_file", failing)
        unreadable(patch, vault.root / BIN / str(second.id), errno.EIO)
        found = vault_bin.check(vault, vault_db)

    io = os.strerror(errno.EIO)
    assert found.unreachable == [
        (first, f"{first.location}: {io}"),
        (second, f"{BIN}/{second.id}: {io}"),
    ]
    assert (found.missing, found.changed, found.problems) == ([], [], 2)


@contextlib.contextmanager
def tripwires(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Make every call that could change the vault or vault.db a tripwire, meanwhile: settling,
    flushing, moving, deleting, making a directory, and any transaction."""
    with monkeypatch.context() as patch:
        for name in ("transaction", "fsync_directory", "full_fsync", "_make_directories"):
            patch.setattr(vault_bin, name, crash)
        for name in ("_delete", "_prune", "_forget", "_discard", "_end_put", "_end_restore"):
            patch.setattr(vault_bin, name, crash)
        for name in ("rename", "replace", "unlink", "rmdir", "link", "mkdir"):
            patch.setattr(vault_bin.os, name, crash)
        yield


def test_check_settles_flushes_moves_and_deletes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """check() only reads (D9, invariant 5): while it looks at a held entry, one a crash left
    for the next bin operation to settle, and one that can't be looked at, every call that
    could change the vault or vault.db is a tripwire, and afterwards everything is as it was
    (#149)."""
    first, second, third = message_rows(vault_db)
    held = vault_bin.remove(vault, vault_db, first, now=NOW)
    moving = cut_short(monkeypatch, vault, vault_db, second, "removal")
    restoring = cut_short(monkeypatch, vault, vault_db, third, "restore-before")
    census, before = mail_files(vault), vault_bin.entries(vault_db)
    changes = vault_db.total_changes

    with out_of_sight(vault.root / BIN / str(restoring.id)), tripwires(monkeypatch):
        found = vault_bin.check(vault, vault_db)

    unreachable = [each for each, _ in found.unreachable]
    assert (found.unsettled, unreachable) == ([(moving, Step.FINISH_MOVE)], [restoring])
    assert found.missing == found.changed == [] and held in found.entries
    assert vault_db.total_changes == changes and vault_bin.entries(vault_db) == before
    assert mail_files(vault) == census


@pytest.mark.parametrize("state", [MOVING, RESTORING, PURGING])
def test_restore_refuses_an_entry_that_cant_be_looked_at_and_says_why(
    state: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """restore() refuses an entry its recovery left because its place can't be looked at, and
    changes nothing: the refusal says what the crash cut short, and that the entry can't be
    looked at. A purge's file was in the bin alone, so its refusal speaks of no other place,
    and says it was left mid-purge, not moved (#149, and #174's review); and that its place
    can't be looked at or flushed, as a purge whose flush keeps failing is left too (#284)."""
    row = message_rows(vault_db)[0]
    if state == PURGING:
        cut = cut_short_purge(monkeypatch, vault, vault_db, row)
    else:
        cut = cut_short(
            monkeypatch, vault, vault_db, row, "removal" if state == MOVING else "restore"
        )
    census, before = mail_files(vault), rows(vault_db, "SELECT * FROM messages")

    with out_of_sight(vault.root / BIN / str(cut.id)), pytest.raises(BinError) as refused_so:
        vault_bin.restore(vault, vault_db, cut.id)

    said = vault_bin.STATE_WORDS[state]
    where = (
        "its place in the bin can't be looked at or flushed"
        if state == PURGING
        else "its file is in neither place or both, or can't be looked at"
    )
    assert str(refused_so.value) == (
        f"entry {cut.id} was {said}, and {where}: see mail-archive doctor"
    )
    assert vault_bin.entries(vault_db) == [cut]
    assert mail_files(vault) == census
    assert rows(vault_db, "SELECT * FROM messages") == before


def test_restore_refuses_an_entry_whose_purge_still_cant_be_flushed_and_says_why(
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A purge whose delete couldn't be flushed, whose directory still can't be: the recovery
    restore() runs first leaves it purging, and restore() refuses it, changing nothing, in words
    that say it was left mid-purge and its place can't be flushed, not that mail-archive stopped
    (#284)."""
    cut = unflushed_purge(monkeypatch, vault, vault_db, message_rows(vault_db)[0])
    census = mail_files(vault)

    with monkeypatch.context() as patch, pytest.raises(BinError) as refused_so:
        patch.setattr(vault_bin, "fsync_directory", fail)  # Recovery's, before it ends the purge.
        vault_bin.restore(vault, vault_db, cut.id)

    assert str(refused_so.value) == (
        f"entry {cut.id} was left mid-purge, and its place in the bin can't be looked at or "
        "flushed: see mail-archive doctor"
    )
    assert vault_bin.entries(vault_db) == [cut]
    assert mail_files(vault) == census


# --- What the next bin operation does with each entry (#218) ---------------------------------


def record_again(vault_db: sqlite3.Connection, entry: vault_bin.Entry) -> None:
    """Record an entry's message in vault.db again, under a new id, as archiving it again
    would."""
    assert entry.message is not None
    values = {name: value for name, value in entry.message.items() if name != "id"}
    columns = ", ".join(f'"{name}"' for name in values)
    marks = ", ".join("?" for _ in values)
    with transaction(vault_db):
        vault_db.execute(
            f"INSERT INTO messages ({columns}) VALUES ({marks})",  # noqa: S608 - its columns
            tuple(values.values()),
        )


def left_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
    vault: Vault,
    vault_db: sqlite3.Connection,
    message_row: int,
    why: str,
) -> vault_bin.Entry:
    """Leave a removal or a restore of a row's file between its two transactions, as a crash
    would, so that recovery leaves it as it is: with its file in the bin and at its path both
    (``both``), a restore's file back at its path with other bytes (``other-bytes``), or a
    restore's message that vault.db records again (``recorded-again``).

    Returns:
        Its entry, as the crash left it.
    """
    cut = cut_short(
        monkeypatch, vault, vault_db, message_row, "removal" if why == "both" else "restore"
    )
    home = vault.root / cut.path
    if why == "both":  # A copy put back by hand, the bin's still there.
        shutil.copy2(vault.root / cut.location, home)
    elif why == "other-bytes":
        home.write_bytes(note(9))
    else:
        record_again(vault_db, cut)
    return cut


def on_disk(vault: Vault) -> dict[str, tuple[int, int, int, bytes | None]]:
    """Take in every file and directory under the vault but vault.db's own: its inode, size and
    modification time, and a file's bytes."""
    found = {}
    for path in sorted(vault.root.rglob("*")):
        if path.name.startswith(vault_module.DB_FILE):
            continue
        seen = path.lstat()
        data = path.read_bytes() if stat.S_ISREG(seen.st_mode) else None
        found[path.relative_to(vault.root).as_posix()] = (
            seen.st_ino,
            seen.st_size,
            seen.st_mtime_ns,
            data,
        )
    return found


#: What recovery does with the entry each case of the oracle below leaves, so that the oracle
#: is seen to cover every step.
RECOVERY_DOES = {
    "removal-before": Step.UNDO_MOVE,
    "removal": Step.FINISH_MOVE,
    "restore-before": Step.UNDO_RESTORE,
    "restore": Step.FINISH_RESTORE,
    "purge": Step.HOLD_BACK,
    "purge-deleted": Step.END_PURGE,
    "copy": Step.KEEP_COPY,
    "copy-partial": Step.CLEAR_COPY,
    "both": Step.LEAVE_BOTH,
    "other-bytes": Step.LEAVE_OTHER_BYTES,
    "recorded-again": Step.LEAVE_RECORDED,
}

#: What recovery logs as it leaves an entry as it is, for each reason (_settle()).
LEAVING = {
    "is in the bin and at its path both": Step.LEAVE_BOTH,
    "the file at its path has other bytes": Step.LEAVE_OTHER_BYTES,
    "vault.db records its file again": Step.LEAVE_RECORDED,
}


@pytest.mark.parametrize("case", list(RECOVERY_DOES))
def test_check_says_what_the_next_bin_operation_does_with_each_entry(
    case: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """An oracle (#218): whatever a crash cut short, check() says what the recovery of the next
    bin operation does with the entry. One it settles is unsettled, no problem, with the step
    it takes, as what is left of the entry shows; one it leaves as it is, as it logs why, is
    left, with that why, which counts as a problem. check() only reads: every call that could
    change the vault or vault.db is a tripwire meanwhile, and afterwards every file and
    directory, each one's inode, size, modification time and bytes, and vault.db, are as they
    were."""
    row = message_rows(vault_db)[0]
    if case.startswith("purge"):
        cut = cut_short_purge(monkeypatch, vault, vault_db, row)
        if case == "purge-deleted":  # Cut short just after the delete, before its flush.
            (vault.root / cut.location).unlink()
    elif case.startswith("copy"):
        cut = cut_short_copy(monkeypatch, vault, vault_db, whole=case == "copy")
    elif case in ("both", "other-bytes", "recorded-again"):
        cut = left_as_it_is(monkeypatch, vault, vault_db, row, case)
    else:
        cut = cut_short(monkeypatch, vault, vault_db, row, case)
    before, records = on_disk(vault), rows(vault_db, "SELECT * FROM messages")
    changes = vault_db.total_changes

    with tripwires(monkeypatch):
        found = vault_bin.check(vault, vault_db)

    assert on_disk(vault) == before and vault_db.total_changes == changes
    assert rows(vault_db, "SELECT * FROM messages") == records
    assert vault_bin.entries(vault_db) == [cut]
    with caplog.at_level("WARNING", logger=vault_bin.__name__):
        settled = vault_bin.recover(vault, vault_db)
    if settled:
        assert settled == [cut]
        step = taken(cut, vault_bin.entry(vault_db, cut.id))
        assert (found.unsettled, found.left, found.problems) == ([(cut, step)], [], 0)
    else:
        assert vault_bin.entries(vault_db) == [cut]
        (step,) = [step for saying, step in LEAVING.items() if saying in caplog.text]
        assert (found.unsettled, found.left, found.problems) == ([], [(cut, step)], 1)
    assert found.unreachable == []
    assert step is RECOVERY_DOES[case]
    assert set(RECOVERY_DOES.values()) == set(Step)


@pytest.mark.parametrize("where", ["stray", "listing", "entry", "bin"])
def test_check_counts_a_directory_in_the_bin_it_cant_read_once(
    where: str,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A directory under .bin/ that can't be listed hides whether a stray is in it, so check()
    names it, with why, and counts it as a problem of the bin's (#218): one with a stray in it
    that no entry names, at mode 0000, as #193's review probed (``stray``); an entry's own
    directory that can be searched but not listed, so its entry can still be looked at
    (``listing``); and .bin/ itself, which hides every entry's place too (``bin``). An entry's
    own directory that can't be searched either makes its entry one that can't be looked at,
    whose line names it: that one isn't counted again (``entry``)."""
    entry = vault_bin.remove(vault, vault_db, message_rows(vault_db)[0], now=NOW)
    if where == "stray":
        directory = vault.root / BIN / "99"
        directory.mkdir()
        (directory / "stray.eml").write_bytes(note(8))
    else:
        directory = vault.root / BIN if where == "bin" else vault.root / BIN / str(entry.id)

    with out_of_sight(directory, 0o300 if where == "listing" else 0o000):
        found = vault_bin.check(vault, vault_db)

    named = f"{directory.relative_to(vault.root).as_posix()}: Permission denied"
    unreachable = [each for each, _ in found.unreachable]
    assert found.unreadable == ([] if where == "entry" else [named])
    assert unreachable == ([entry] if where in ("entry", "bin") else [])
    assert found.strays == [] and found.problems == (2 if where == "bin" else 1)


def test_rebuild_index_leaves_the_bin_alone(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """rebuild-index reads the vault's folders: a file in the bin gets no row, and its entry
    stays as it was; recording the bin's entries again leaves alone one vault.db has (#130)."""
    entry = vault_bin.remove(vault, vault_db, message_rows(vault_db)[0], now=NOW)
    before = rows(vault_db, "SELECT * FROM messages")

    report = rebuild_index(vault, vault_db)

    assert report.added == 0 and not report.skipped
    assert rows(vault_db, "SELECT * FROM messages") == before
    assert vault_bin.record_again(vault, vault_db) == vault_bin.RecordedAgain()
    assert vault_bin.entries(vault_db) == [entry]


def test_describe_reads_the_sender_and_subject_from_the_bin(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """bin list names each entry's message by its headers, read from its file in the bin."""
    entry = vault_bin.remove(vault, vault_db, message_rows(vault_db)[0], now=NOW)
    data = (vault.root / entry.location).read_bytes()
    head = data.split(b"\r\n\r\n")[0].decode()
    sender = next(line for line in head.splitlines() if line.startswith("From: "))[6:]
    subject = next(line for line in head.splitlines() if line.startswith("Subject: "))[9:]

    assert vault_bin.describe(vault, entry) == (sender, subject)
    (vault.root / entry.location).unlink()
    assert vault_bin.describe(vault, entry) == (None, None)


def test_an_entrys_record_is_plain_json(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """vault.db keeps an entry's row and links as JSON, readable without mail-archive."""
    row = message_rows(vault_db)[0]
    entry = vault_bin.remove(vault, vault_db, row, now=NOW)
    ((message, linked),) = rows(vault_db, "SELECT message, links FROM bin WHERE id = ?", entry.id)
    assert json.loads(message)["id"] == row
    assert tuple(json.loads(linked)) == entry.links


# --- After vault.db is lost (#130) ------------------------------------------------------------


def lose(
    vault: Vault, vault_db: sqlite3.Connection
) -> tuple[sqlite3.Connection, vault_bin.RecordedAgain]:
    """Lose vault.db, and make it again as rebuild-index does: its rows from Maildir/ alone,
    then the vault bin's entries from the records beside their files.

    Args:
        vault: The vault.
        vault_db: Its vault.db, which is closed, then deleted.

    Returns:
        The vault.db made again, which the caller closes, and what was recorded again.
    """
    vault_db.close()
    vault.db_path.unlink()
    rebuilt = open_vault(vault.root, rebuilding=True).open_db()
    try:
        rebuild_index(vault, rebuilt)
        return rebuilt, vault_bin.record_again(vault, rebuilt)
    except BaseException:
        rebuilt.close()
        raise


#: Why an entry whose record says it was removed when bin list couldn't show, or a purge of the
#: whole bin wouldn't take for more than a day, isn't recorded again (review of #393).
REMOVED_OUT_OF_RANGE = "its record says it was removed before 1970, or more than a day from now"


def nesting_read_but_not_written() -> int | None:
    """A depth of JSON arrays nested in one another that json.loads reads, but json.dumps can't
    write back, on this platform: from the middle of the depths that differ so, if any do, as
    each stops at its own stack overflow.

    Returns:
        The depth, or None.
    """

    def deepest(works: Callable[[int], bool]) -> int:
        low, high = 0, vault_bin._RECORD_LIMIT // 2
        while low < high:
            middle = (low + high + 1) // 2
            low, high = (middle, high) if works(middle) else (low, middle - 1)
        return low

    def reads(depth: int) -> bool:
        try:
            json.loads("[" * depth + "]" * depth)
        except RecursionError:
            return False
        return True

    def writes(depth: int) -> bool:
        try:
            json.dumps(json.loads("[" * depth + "]" * depth))
        except RecursionError:
            return False
        return True

    read, written = deepest(reads), deepest(writes)
    return (read + written) // 2 if read > written + 2 else None


def recorded_again(entry: vault_bin.Entry, rebuilt: sqlite3.Connection) -> vault_bin.Entry:
    """An entry as it is once recorded again: as it was, but that its message's row is under its
    folder's row in the vault.db made again, and links no journal item, as the journal went with
    the old one."""
    if entry.message is None:
        return entry
    account, *levels = entry.path.split("/")[1:-2]
    ((folder,),) = rows(
        rebuilt, "SELECT id FROM folders WHERE account = ? AND path = ?", account, "/".join(levels)
    )
    return dataclasses.replace(entry, message={**entry.message, "folder_id": folder}, links=())


def outside_the_bin(vault: Vault) -> dict[str, bytes]:
    """Every file in the vault but those in .bin/ and vault.db, by path, with its bytes."""
    return {
        path.relative_to(vault.root).as_posix(): path.read_bytes()
        for path in vault.root.rglob("*")
        if path.is_file()
        and not path.is_symlink()
        and path.relative_to(vault.root).parts[0] != BIN
        and not path.name.startswith(vault_module.DB_FILE)
    }


def test_an_entrys_record_beside_its_file_says_what_vault_db_does(
    server: FakeImapServer, cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Each entry's record is plain JSON beside its file, in its own directory, under a hidden
    name: its row, but for its state, with its message's row and the journal's links to it, and
    the removal records it made, each copy the file stood for (#124); no more than vault.db
    holds (D16). Nothing else is left beside it, and doctor sees no stray."""
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    server.add_message("Archive", note(0), internal_date=WHEN + timedelta(days=1))
    sync(server, cache)
    archive(server, cache, vault, vault_db)

    entry = vault_bin.remove(vault, vault_db, message_rows(vault_db)[0], now=NOW)

    assert sorted(path.name for path in (vault.root / BIN / str(entry.id)).iterdir()) == [
        vault_bin.RECORD,
        MAILDIR,
    ]
    ((message, linked),) = rows(vault_db, "SELECT message, links FROM bin WHERE id = ?", entry.id)
    assert record_of(vault, entry) == {
        "format": 1,
        "id": entry.id,
        "reason": "removed",
        "account": "work",
        "path": entry.path,
        "size": entry.size,
        "sha256": entry.sha256,
        "removed_at": entry.removed_at,
        "written": False,
        "message_row": entry.message_row,
        "message": json.loads(message),
        "links": json.loads(linked),
        "note": None,
        "purge_cut_short": False,
        "removals": [
            {
                "account": "work",
                "segments": segments,
                "uidvalidity": uidvalidity,
                "uid": uid,
                "gm_msgid": gm_msgid,
                "removed_at": entry.removed_at,
            }
            for _, segments, uidvalidity, uid, gm_msgid in records(vault_db)
        ],
    }
    assert len(entry.links) == 2 and len(records(vault_db)) == 2
    assert vault_bin.check(vault, vault_db).problems == 0


def test_every_entry_is_recorded_again_as_it_was_once_vault_db_is_lost(
    monkeypatch: pytest.MonkeyPatch,
    server: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """With vault.db lost and made again from the files, every entry is in the bin as it was,
    under its id: its reason, its path, when it came in and so when it may be purged, its size
    and sha256, its caller's note, whether its purge was cut short, and its message's row, with
    the removal records it made (#124). So are one held back when its purge was cut short, a file
    that held two copies, a copy of deleted mail and a superseded draft (acceptance criterion 1).
    Its message's row is under the folder's row made again, and links no journal item, as the
    journal went with the old vault.db. doctor and check() find nothing wrong."""
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    server.add_message("Archive", note(0), internal_date=WHEN + timedelta(days=1))
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    first, second, _ = message_rows(vault_db)
    cut_short_purge(monkeypatch, vault, vault_db, second, age=timedelta(days=3))
    twice = vault_bin.remove(vault, vault_db, first, now=NOW - timedelta(days=2))  # Holds it back.
    vault_bin.put_bytes(
        vault, vault_db, note(7), path=DELETED_PATH, note={"uid": 7}, now=NOW - timedelta(days=1)
    )
    draft = vault.root / LOCAL / "work" / "Drafts" / "cur" / "L0123456789abcdef:2,D.eml"
    draft.parent.mkdir(parents=True)
    draft.write_bytes(note(8))
    vault_bin.put(vault, vault_db, draft, Reason.DRAFT, now=NOW)
    before, removals = vault_bin.entries(vault_db), records(vault_db)
    assert [each.reason for each in before] == [Reason.REMOVED] * 2 + [Reason.DELETED, Reason.DRAFT]
    assert [each.purge_cut_short for each in before] == [True, False, False, False]
    assert len(twice.links) == 2 and len(removals) == 3

    rebuilt, report = lose(vault, vault_db)

    with contextlib.closing(rebuilt):
        again = [recorded_again(each, rebuilt) for each in before]
        assert report == vault_bin.RecordedAgain(recorded=again)
        assert vault_bin.entries(rebuilt) == again
        assert [each.purge_after(RETENTION) for each in again] == [
            each.purge_after(RETENTION) for each in before
        ]
        assert records(rebuilt) == removals
        assert vault_bin.check(vault, rebuilt).problems == 0
        assert doctor(vault, rebuilt).problems == 0
        # Its ids are taken: the next entry's is the next one up.
        assert vault_bin.remove(vault, rebuilt, message_rows(rebuilt)[0]).id == before[-1].id + 1


def test_a_restore_once_vault_db_is_lost_puts_back_the_same_bytes_and_the_whole_row(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Restoring an entry recorded again puts back its file byte for byte at its path, and its
    row as it was, under the folder's row made again: every column a file rebuild-index finds
    gets, and what only vault.db knew, as when it was archived and its date and size on the
    server (acceptance criterion 2). Its removal records go, as the message is in the vault
    again, and so do its directory and its record; doctor and check() find nothing wrong."""
    row = message_rows(vault_db)[0]
    path = file_of(vault, vault_db, row)
    data = path.read_bytes()
    cursor = vault_db.execute("SELECT * FROM messages WHERE id = ?", (row,))
    names = [column[0] for column in cursor.description]
    before = dict(zip(names, cursor.fetchone(), strict=True))
    entry = vault_bin.remove(vault, vault_db, row, now=NOW)

    rebuilt, _ = lose(vault, vault_db)

    with contextlib.closing(rebuilt):
        restored = vault_bin.restore(vault, rebuilt, entry.id)
        assert path.read_bytes() == data
        ((folder,),) = rows(rebuilt, "SELECT id FROM folders WHERE path = 'INBOX'")
        cursor = rebuilt.execute("SELECT * FROM messages WHERE id = ?", (restored.message_row,))
        after = dict(zip(names, cursor.fetchone(), strict=True))
        assert after == {**before, "id": after["id"], "folder_id": folder}
        # At least what rebuild-index gave the files it found, as the others.
        found = rebuilt.execute("SELECT * FROM messages WHERE id != ?", (after["id"],)).fetchone()
        given = {name for name, value in zip(names, found, strict=True) if value is not None}
        derived = {"account", "folder_id", "uidvalidity", "uid", "sha256", "size", "message_id"}
        assert derived <= given <= {name for name, value in after.items() if value is not None}
        assert before["internal_date"] is not None and before["rfc822_size"] is not None
        assert (records(rebuilt), vault_bin.entries(rebuilt)) == ([], [])
        assert not (vault.root / BIN / str(entry.id)).exists()
        assert doctor(vault, rebuilt).problems == 0
        assert vault_bin.check(vault, rebuilt).problems == 0


def test_a_purge_once_vault_db_is_lost_counts_from_when_a_file_first_came_in(
    tmp_path: Path, archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """An entry recorded again is due by when its file first came in, not when it was recorded
    again: a purge now takes the one removed 30 days ago, and leaves the one removed a day after
    that. It deletes that entry's file and record, and nothing outside .bin/: every other file of
    the vault, a tripwire no row records among them, and one outside the vault, keep their bytes
    (acceptance criterion 3)."""
    first, second, third = message_rows(vault_db)
    removed = datetime.now(UTC) - RETENTION
    due = vault_bin.remove(vault, vault_db, first, now=removed)
    young = vault_bin.remove(vault, vault_db, second, now=removed + timedelta(days=1))
    tripwire = file_of(vault, vault_db, third).parent / "1700000001-99:2,S.eml"
    tripwire.write_bytes(note(9))
    outside = tmp_path / "outside.eml"
    outside.write_bytes(note(8))

    rebuilt, _ = lose(vault, vault_db)

    with contextlib.closing(rebuilt):
        kept = outside_the_bin(vault)
        assert tripwire.relative_to(vault.root).as_posix() in kept
        report = vault_bin.purge(vault, rebuilt, older_than=RETENTION)
        assert report.purged == [recorded_again(due, rebuilt)]
        assert vault_bin.entries(rebuilt) == [recorded_again(young, rebuilt)]
        assert not (vault.root / BIN / str(due.id)).exists()
        assert outside_the_bin(vault) == kept
        assert outside.read_bytes() == note(8)


@pytest.mark.parametrize(
    "record",
    [
        "garbled",
        "nested",
        "overflowing",
        "surrogate-in-its-path",
        "surrogate-in-a-removal",
        "surrogate-in-its-message",
        "nested-past-writing",
        "removed-in-the-year-33658",
        "removed-before-1970",
        "removed-two-days-from-now",
        "another-entrys",
        "gone",
        "unreadable",
    ],
)
def test_doctor_names_no_entry_recorded_again_but_one_whose_record_cant_be_read(
    record: str, archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Once vault.db is made again, check() reports no entry recorded again as a stray. One whose
    record isn't JSON, or is nested deeper than the JSON reader goes, whose message has a value
    its row can't hold, which a restore would fail on, that holds a lone surrogate, which JSON
    can say but no file name or vault.db can hold, in its path, a removal record or its message,
    or a note nested deeper than JSON writes back, though it reads it, whose removal date is one
    bin list couldn't show, or a purge of the whole bin wouldn't take for more than a day
    (review of #393), is another entry's, can't be read, or isn't there, as an earlier
    release's, isn't recorded, and is named with why; check() reports its file as a stray, as
    before. A purge of the whole bin leaves it, and the next entry passes its id over
    (acceptance criterion 4)."""
    first, second, _ = message_rows(vault_db)
    kept = vault_bin.remove(vault, vault_db, first, now=NOW)
    lost = vault_bin.remove(vault, vault_db, second, now=NOW)
    path = vault.root / BIN / str(lost.id) / vault_bin.RECORD
    said = json.loads(path.read_bytes())
    lone = chr(0xD800)
    if record == "garbled":
        path.write_bytes(path.read_bytes()[:-1])
    elif record == "nested":
        path.write_bytes(b"[" * 200_000 + b"]" * 200_000)
    elif record == "overflowing":  # Past what SQLite holds, as no row of vault.db can say.
        said["message"]["backed_up_at"] = 2**63
        path.write_text(json.dumps(said))
    elif record.startswith("surrogate"):
        if record == "surrogate-in-its-path":
            said["path"] = said["path"].replace("INBOX", f"IN{lone}BOX")
        elif record == "surrogate-in-a-removal":
            said["removals"][0]["segments"] = f'["IN{lone}BOX"]'
        else:
            said["message"]["identity"] = f"identity{lone}"
        path.write_text(json.dumps(said))  # The surrogate escaped, as JSON can write it.
    elif record == "nested-past-writing":
        depth = nesting_read_but_not_written()
        if depth is None:
            pytest.skip("this platform's JSON writes back all it reads")
        text = json.dumps({**said, "note": {"x": 0}})
        path.write_text(text.replace('{"x": 0}', '{"x": ' + "[" * depth + "]" * depth + "}"))
    elif record.startswith("removed"):
        said["removed_at"] = {
            "removed-in-the-year-33658": 10**12,
            "removed-before-1970": -1,
            "removed-two-days-from-now": int((datetime.now(UTC) + timedelta(days=2)).timestamp()),
        }[record]
        path.write_text(json.dumps(said))
    elif record == "another-entrys":
        path.write_bytes((vault.root / BIN / str(kept.id) / vault_bin.RECORD).read_bytes())
    elif record == "gone":
        path.unlink()
    else:
        path.chmod(0)
        if os.access(path, os.R_OK):
            pytest.skip("this user can read the file anyway, as root can")
    data = (vault.root / lost.location).read_bytes()

    rebuilt, report = lose(vault, vault_db)

    with contextlib.closing(rebuilt):
        why = {
            "garbled": "its record isn't JSON",
            "nested": "its record isn't JSON",
            "overflowing": "its record's message isn't its file's",
            "surrogate-in-its-path": "its record holds text that isn't Unicode",
            "surrogate-in-a-removal": "its record holds text that isn't Unicode",
            "surrogate-in-its-message": "its record holds text that isn't Unicode",
            "nested-past-writing": "its record is nested deeper than it can be written back",
            "removed-in-the-year-33658": REMOVED_OUT_OF_RANGE,
            "removed-before-1970": REMOVED_OUT_OF_RANGE,
            "removed-two-days-from-now": REMOVED_OUT_OF_RANGE,
            "another-entrys": f"its record is entry {kept.id}'s",
            "gone": "no record of its entry is beside its file",
            "unreadable": f"its record can't be read: {os.strerror(errno.EACCES)}",
        }[record]
        assert report.recorded == [recorded_again(kept, rebuilt)]
        assert report.unrecorded == [(f"{BIN}/{lost.id}", why)]
        found = vault_bin.check(vault, rebuilt)
        assert (found.entries, found.problems) == (report.recorded, 1)
        assert found.strays == [lost.location]
        assert vault_bin.purge(vault, rebuilt, older_than=timedelta(0)).purged == report.recorded
        assert (vault.root / lost.location).read_bytes() == data
        assert vault_bin.remove(vault, rebuilt, message_rows(rebuilt)[0]).id == lost.id + 1


@pytest.mark.parametrize("ahead", [timedelta(0), timedelta(hours=23)])
def test_a_removal_date_from_a_clock_that_ran_ahead_by_up_to_a_day_is_taken(
    ahead: timedelta, archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A removal date up to a day after the moment rebuild-index records the entry again, as
    another machine whose clock ran ahead may have written, is taken as it is: the entry is
    recorded again, purged by it like any other (review of #393)."""
    now = datetime.now(UTC)
    entry = vault_bin.remove(vault, vault_db, message_rows(vault_db)[0], now=now + ahead)

    rebuilt, report = lose(vault, vault_db)

    with contextlib.closing(rebuilt):
        assert report.recorded == [recorded_again(entry, rebuilt)]
        assert report.recorded[0].removed_at == int((now + ahead).timestamp())


@pytest.mark.parametrize("linked", ["directory", "file"])
def test_recording_again_never_follows_a_symbolic_link(
    linked: str,
    tmp_path: Path,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """An entry's directory that is a symbolic link to one outside the vault, or a file in the
    bin that is a link to one, records nothing, and is named: what it points to, a tripwire with
    a whole record beside it, is never read as an entry's, and a purge never reaches it."""
    entry = vault_bin.remove(vault, vault_db, message_rows(vault_db)[0], now=NOW)
    own = vault.root / BIN / str(entry.id)
    outside = tmp_path / "outside"
    shutil.copytree(own, outside)
    tripwire = outside / entry.path
    if linked == "directory":
        shutil.rmtree(own)
        own.symlink_to(outside)
    else:
        (vault.root / entry.location).unlink()
        (vault.root / entry.location).symlink_to(tripwire)
    data = tripwire.read_bytes()

    rebuilt, report = lose(vault, vault_db)

    with contextlib.closing(rebuilt):
        assert report.recorded == [] and len(report.unrecorded) == 1
        assert report.unrecorded[0][0] == f"{BIN}/{entry.id}"
        assert vault_bin.purge(vault, rebuilt, older_than=timedelta(0)).purged == []
        assert tripwire.read_bytes() == data


def test_recording_again_names_a_bin_it_cant_read(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A .bin/ that can't be listed, as one this user may not read, records nothing and is
    named, with why; vault.db is made again all the same, and a later rebuild-index, once it can
    be read, records its entries."""
    entry = vault_bin.remove(vault, vault_db, message_rows(vault_db)[0], now=NOW)
    vault_db.close()
    vault.db_path.unlink()

    with contextlib.closing(open_vault(vault.root, rebuilding=True).open_db()) as rebuilt:
        rebuild_index(vault, rebuilt)
        with out_of_sight(vault.root / BIN):
            report = vault_bin.record_again(vault, rebuilt)
        assert report == vault_bin.RecordedAgain(unrecorded=[(BIN, os.strerror(errno.EACCES))])
        assert [each.id for each in vault_bin.record_again(vault, rebuilt).recorded] == [entry.id]


#: Where a crash can land in the writing of a record (_write_record), in order: its bytes
#: written but for their last half, a power cut taking the rest; written but not flushed;
#: flushed but not renamed to its name; renamed; and its directory not flushed after.
WRITING = ("torn", "before-its-flush", "before-its-rename", "after-its-rename", "unflushed-name")


def crash_in_writing(
    patch: pytest.MonkeyPatch, vault: Vault, point: str | None
) -> Callable[[], dict[str, object] | None]:
    """Make the bin's next writing of a record die at a point of WRITING, or at none.

    Returns:
        A call that gives the record the bin last set out to write, or None before it did.
    """
    write, flush, replace = vault_bin._write_record, vault_bin.full_fsync, os.replace
    written: list[dict[str, object]] = []

    def writing(at: Vault, record: dict[str, object]) -> None:
        written.append(record)
        temporary = at.root / BIN / str(record["id"]) / vault_bin._RECORD_TEMPORARY
        flushes = itertools.count()

        def flushing(descriptor: int) -> None:
            index = next(flushes)
            if index == 0 and point == "torn":
                os.truncate(temporary, temporary.stat().st_size // 2)
            if (index, point) in ((0, "torn"), (0, "before-its-flush"), (1, "unflushed-name")):
                raise Crash
            flush(descriptor)

        def replacing(*args: object, **options: object) -> None:
            if point == "before-its-rename":
                raise Crash
            replace(*args, **options)
            if point == "after-its-rename":
                raise Crash

        with pytest.MonkeyPatch.context() as inner:
            inner.setattr(vault_bin, "full_fsync", flushing)
            inner.setattr(vault_bin.os, "replace", replacing)
            write(at, record)

    patch.setattr(vault_bin, "_write_record", writing)
    return lambda: written[-1] if written else None


@pytest.mark.parametrize("then", ["recovery", "lost-vault-db"])
@pytest.mark.parametrize("point", [None, *WRITING])
@pytest.mark.parametrize("writer", ["removal", "copy", "earlier-release"])
def test_a_crash_while_a_record_is_written_leaves_it_whole_or_absent_and_recovery_settles_it(
    writer: str,
    point: str | None,
    then: str,
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A crash anywhere in the writing of a record leaves the record whole or absent, never
    part-written: a removal's, written as its move ends; a copy's, as it is kept; and the one
    the next bin operation writes for an entry an earlier release made. Its entry is as the
    crash left it, for recover() to settle: held, with its record whole and saying what its row
    does (acceptance criterion 5). With vault.db lost instead, rebuild-index records the entry
    again while its record is whole, and else names it, its file kept as a stray."""
    row = message_rows(vault_db)[0]
    data = note(4) if writer == "copy" else file_of(vault, vault_db, row).read_bytes()
    if writer == "earlier-release":  # Its record, never written; the column, as 0014 left it.
        entry = vault_bin.remove(vault, vault_db, row, now=NOW)
        (vault.root / BIN / str(entry.id) / vault_bin.RECORD).unlink()
        with transaction(vault_db):
            vault_db.execute("UPDATE bin SET record_current = 0")
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "_discard", lambda *args: None)  # Dead: as a crash leaves it.
        writing = crash_in_writing(patch, vault, point)
        with pytest.raises(Crash) if point else contextlib.nullcontext():
            if writer == "removal":
                vault_bin.remove(vault, vault_db, row, now=NOW)
            elif writer == "copy":
                vault_bin.put_bytes(vault, vault_db, data, path=COPY_PATH, now=NOW)
            else:
                vault_bin.recover(vault, vault_db)
    record = writing()
    assert record is not None
    (left,) = vault_bin.entries(vault_db)
    path = vault.root / BIN / str(left.id) / vault_bin.RECORD
    whole = point in (None, "after-its-rename", "unflushed-name")
    assert (json.loads(path.read_bytes()) if path.exists() else None) == (record if whole else None)
    # What the crash left under the temporary name, if anything, which nothing reads as a record.
    temporary = path.parent / vault_bin._RECORD_TEMPORARY
    assert temporary.exists() == (point in ("torn", "before-its-flush", "before-its-rename"))
    if point == "torn":
        with pytest.raises(ValueError):
            json.loads(temporary.read_bytes())
    held = point is None or writer == "earlier-release"
    assert left.state == (HELD if held else MOVING)
    assert (vault.root / left.location).read_bytes() == data

    if then == "recovery":
        assert vault_bin.recover(vault, vault_db) == ([] if held else [left])
        (settled,) = vault_bin.entries(vault_db)
        assert settled.state == HELD
        assert record_of(vault, settled) == vault_bin._record_of(vault_db, settled.id)
        assert sorted(each.name for each in path.parent.iterdir()) == [vault_bin.RECORD, MAILDIR]
        assert vault_bin.check(vault, vault_db).problems == 0
        return
    rebuilt, report = lose(vault, vault_db)
    with contextlib.closing(rebuilt):
        if whole:
            assert [each.id for each in report.recorded] == [left.id]
            assert vault_bin.check(vault, rebuilt).problems == 0
        else:
            assert report == vault_bin.RecordedAgain(
                unrecorded=[(f"{BIN}/{left.id}", "no record of its entry is beside its file")]
            )
            assert vault_bin.check(vault, rebuilt).strays == [left.location]
        assert (vault.root / left.location).read_bytes() == data


@pytest.mark.parametrize("planted", ["hard-link", "symbolic-link"])
def test_a_record_is_never_written_through_what_waits_under_its_temporary_name(
    planted: str, archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A record is written to a temporary file made afresh. Whatever waits under that name, as a
    hard link to a vault file, which writing through it would truncate and overwrite, or a
    symbolic link to one, loses only that name, and the file it reaches keeps its bytes; the
    record is written whole all the same (review of #393)."""
    first, second, _ = message_rows(vault_db)
    target = file_of(vault, vault_db, second)
    data = target.read_bytes()
    entry = vault_bin.remove(vault, vault_db, first, now=NOW)
    temporary = vault.root / BIN / str(entry.id) / vault_bin._RECORD_TEMPORARY
    if planted == "hard-link":
        os.link(target, temporary)
    else:
        temporary.symlink_to(target)
    with transaction(vault_db):  # Its record to write again, as an earlier release's entry's.
        vault_db.execute("UPDATE bin SET record_current = 0")

    vault_bin.recover(vault, vault_db)

    assert target.read_bytes() == data and target.stat().st_nlink == 1
    assert not os.path.lexists(temporary)
    assert record_of(vault, entry) == vault_bin._record_of(vault_db, entry.id)


def test_a_move_whose_record_cant_be_written_is_one_that_cant_be_looked_at(
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A removal a crash cut short after its rename, whose entry's own directory can be gone
    through but not opened, as #183's review probed at 0o300, can't have its record written
    there: recovery leaves it as it is, and check() counts it as an entry that can't be looked
    at, not one the next bin operation settles. Once the directory can be opened, the next
    recovery finishes the move, its record with it."""
    cut = cut_short(monkeypatch, vault, vault_db, message_rows(vault_db)[0], "removal")

    with out_of_sight(vault.root / BIN / str(cut.id), mode=0o300):
        assert vault_bin.recover(vault, vault_db) == []
        found = vault_bin.check(vault, vault_db)
        assert ([each for each, _ in found.unreachable], found.unsettled) == ([cut], [])

    assert vault_bin.recover(vault, vault_db) == [cut]
    (held,) = vault_bin.entries(vault_db)
    assert held.state == HELD
    assert record_of(vault, held) == vault_bin._record_of(vault_db, held.id)


def test_a_record_follows_its_entrys_removal_records_when_mail_is_archived_by_hand(
    archived: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """Archiving removed mail by hand drops its removal records (#124) while its entry stays in
    the bin, and the next bin operation writes the entry's record again without them: a
    vault.db made again doesn't skip the mail it saved again."""
    entry = vault_bin.remove(vault, vault_db, message_rows(vault_db)[0], now=NOW)
    assert len(record_of(vault, entry)["removals"]) == 1
    sync(archived, cache)
    archive(archived, cache, vault, vault_db, select={"ids": [cached_id(cache, entry)]})
    assert records(vault_db) == []

    vault_bin.recover(vault, vault_db)

    assert record_of(vault, entry) == vault_bin._record_of(vault_db, entry.id)
    assert record_of(vault, entry)["removals"] == []


def test_an_archive_once_vault_db_is_lost_skips_mail_still_in_the_bin(
    archived: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """The removal records come back with their entry, so an archive of the folder saves no
    second file of mail still in the bin, and the entry can be restored as before."""
    entry = vault_bin.remove(vault, vault_db, message_rows(vault_db)[0], now=NOW)
    data = (vault.root / entry.location).read_bytes()

    rebuilt, _ = lose(vault, vault_db)

    with contextlib.closing(rebuilt):
        archive(archived, cache, vault, rebuilt)
        assert not (vault.root / entry.path).exists()
        assert len(message_rows(rebuilt)) == 2
        vault_bin.restore(vault, rebuilt, entry.id)
        assert (vault.root / entry.path).read_bytes() == data
        assert doctor(vault, rebuilt).problems == 0


def test_an_entry_whose_folders_directory_has_gone_gets_a_row_for_it(
    server: FakeImapServer, cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A folder whose directory was taken away by hand has none for rebuild-index to make a row
    from: recording an entry of it again makes the row, as rebuild-index would for a directory,
    and a restore makes the directory again, its file and its row back in it."""
    server.add_message("Archive", note(5), internal_date=WHEN)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    ((row,),) = rows(
        vault_db,
        "SELECT m.id FROM messages m JOIN folders f ON f.id = m.folder_id WHERE f.path = ?",
        "Archive",
    )
    entry = vault_bin.remove(vault, vault_db, row, now=NOW)
    data = (vault.root / entry.location).read_bytes()
    shutil.rmtree(vault.root / MAILDIR / "work" / "Archive")

    rebuilt, report = lose(vault, vault_db)

    with contextlib.closing(rebuilt):
        assert report.recorded == [recorded_again(entry, rebuilt)]
        assert rows(rebuilt, "SELECT segments, name FROM folders WHERE path = 'Archive'") == [
            ('["Archive"]', None)
        ]
        vault_bin.restore(vault, rebuilt, entry.id)
        assert (vault.root / entry.path).read_bytes() == data
        assert doctor(vault, rebuilt).problems == 0


def test_a_record_left_beside_no_file_records_nothing(
    monkeypatch: pytest.MonkeyPatch,
    archived: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A crash between the end of a restore and the removal of its entry's directory leaves the
    record beside no file: its mail is in the vault again, so it records nothing, and nothing is
    wrong."""
    row = message_rows(vault_db)[0]
    entry = vault_bin.remove(vault, vault_db, row, now=NOW)
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "_prune", crash)  # Just after the restore is recorded.
        with pytest.raises(Crash):
            vault_bin.restore(vault, vault_db, entry.id)
    assert (vault.root / BIN / str(entry.id) / vault_bin.RECORD).is_file()

    rebuilt, report = lose(vault, vault_db)

    with contextlib.closing(rebuilt):
        assert report == vault_bin.RecordedAgain()
        assert vault_bin.entries(rebuilt) == []
        assert vault_bin.check(vault, rebuilt).problems == 0
        assert doctor(vault, rebuilt).problems == 0
        assert (vault.root / entry.path).is_file() and len(message_rows(rebuilt)) == 3


def test_a_restore_once_vault_db_is_lost_links_no_journal_item(
    archived: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """The journal's items that linked an entry's row went with the old vault.db, and their ids
    are new items' in the one made again: restoring the entry links none of them, not even one
    that links nothing, as an item whose file went to the bin doesn't."""
    entry = vault_bin.remove(vault, vault_db, message_rows(vault_db)[0], now=NOW)
    assert entry.links

    rebuilt, _ = lose(vault, vault_db)

    with contextlib.closing(rebuilt):
        archived.add_message("Archive", note(5), internal_date=WHEN)
        sync(archived, cache)
        archive(archived, cache, vault, rebuilt)
        ((item, row),) = rows(rebuilt, "SELECT id, message FROM job_items")
        assert item in entry.links  # An id the old journal's item had.
        vault_bin.remove(vault, rebuilt, row, now=NOW)  # Its item links nothing now.
        journal = links(rebuilt)
        vault_bin.restore(vault, rebuilt, entry.id)
        assert links(rebuilt) == journal
