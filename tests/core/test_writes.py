"""Server writes (#9): flags, moves, plain deletes, appends and undo, with the vault in step.

Every message comes from ``tests.messages``; none is real mail. The writes run against the fake
server, with a real vault and header cache, so what they write down is checked as well as what
they send.
"""

import contextlib
import errno
import hashlib
import itertools
import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mail_archive.core import bin as vault_bin
from mail_archive.core import vault as vault_module
from mail_archive.core import writes
from mail_archive.core.body_cache import BodyCache
from mail_archive.core.db import CACHE, connect, transaction
from mail_archive.core.imap import ImapCommandError, ImapConnectionError
from mail_archive.core.listing import SERVER, VAULT
from mail_archive.core.models import FolderStatus
from mail_archive.core.state import (
    Detail,
    MessageState,
    Place,
    ServerGone,
    attach_vault,
    record_server_gone,
    vault_row_states,
)
from mail_archive.core.sync import MINIMAL_FETCH, AccountResult, FolderResult, sync_account
from mail_archive.core.vault import (
    BIN,
    MAILDIR,
    Vault,
    VaultGone,
    doctor,
    open_vault,
    parse_file_name,
    rename_for_flags,
    sha256_file,
)
from mail_archive.core.writes import (
    IN_VAULT,
    NOT_IN_VAULT,
    MoveFolder,
    ServerCopy,
    UndoStack,
    WriteRefused,
    append_message,
    change_flags,
    delete_warning,
    flags_for_vault,
    move_messages,
    owe_renames,
    plain_delete,
    server_copy,
    undo,
)
from mail_archive.demo.fake_server import FakeImapServer, FakeWritableImapSession
from tests.archiving import ACCOUNT, archive, sync
from tests.core import test_conversations
from tests.core.test_conversations import Unreadable
from tests.messages import PLAIN, note

WHEN = datetime(2026, 9, 24, 7, 30, tzinfo=UTC)

TRASH = MoveFolder("Trash", special_use="\\Trash")
ARCHIVE = MoveFolder("Archive", special_use="\\Archive")


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    """A new, empty vault."""
    return open_vault(tmp_path / "vault", create=True)


@pytest.fixture
def vault_db(vault: Vault) -> Iterator[sqlite3.Connection]:
    """The vault's ``vault.db``, closed however the test ends."""
    with closing(vault.open_db()) as connection:
        yield connection


@pytest.fixture
def server(request: pytest.FixtureRequest) -> FakeImapServer:
    """A plain server with three notes in INBOX, an Archive folder and a Trash folder, in that
    order; without the capabilities a test names by parametrizing it indirectly, if any."""
    built = FakeImapServer(without=getattr(request, "param", ()))
    built.add_folder("Archive", special_use="\\Archive")
    built.add_folder("Trash", special_use="\\Trash")
    for number in range(1, 4):
        built.add_message("INBOX", note(number), internal_date=WHEN)
    return built


@pytest.fixture
def cache(tmp_path: Path, server: FakeImapServer, vault: Vault) -> Iterator[sqlite3.Connection]:
    """The header cache, synced from the server, with ``vault.db`` attached."""
    with closing(connect(tmp_path / "cache.db", CACHE)) as connection:
        sync(server, connection)
        with attach_vault(connection, vault):
            yield connection


@pytest.fixture
def writer(server: FakeImapServer) -> Iterator[FakeWritableImapSession]:
    """A writable session on the server."""
    with server.connect_writable() as session:
        yield session


def copies(cache: sqlite3.Connection, uids: tuple[int, ...] = (1,)) -> list[ServerCopy]:
    """The server copies of INBOX's messages, by UID."""
    found = []
    for uid in uids:
        (row,) = cache.execute(
            "SELECT s.id FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE f.name = 'INBOX' AND s.uid = ?",
            (uid,),
        ).fetchone()
        copy = server_copy(cache, SERVER, row)
        assert copy is not None
        found.append(copy)
    return found


def files(vault: Vault) -> dict[str, bytes]:
    """Every vault file's bytes, by its name."""
    return {
        path.name: path.read_bytes()
        for path in sorted((vault.root / MAILDIR).rglob("*"))
        if path.is_file() and path.parent.name == "cur"
    }


def flags_in_cache(cache: sqlite3.Connection, uid: int) -> frozenset[str]:
    """What the cache says one INBOX message's flags are."""
    (value,) = cache.execute(
        "SELECT s.flags FROM server_messages s JOIN folders f ON f.id = s.folder_id "
        "WHERE f.name = 'INBOX' AND s.uid = ?",
        (uid,),
    ).fetchone()
    return frozenset(json.loads(value))


def sent_by(server: FakeImapServer, writer: FakeWritableImapSession) -> list[str]:
    """The IMAP commands one session sent, oldest first."""
    return [call.command for call in server.calls.matching(session=writer.number) if call.command]


def present_uids(cache: sqlite3.Connection, folder: str) -> list[int]:
    """The UIDs one folder's list shows, ascending."""
    return [
        uid
        for (uid,) in cache.execute(
            "SELECT s.uid FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE f.name = ? AND s.present = 1 ORDER BY s.uid",
            (folder,),
        )
    ]


def vault_states(cache: sqlite3.Connection, uids: tuple[int, ...]) -> dict[int, MessageState]:
    """Where state says each message lives, by the INBOX UID its vault copy came from."""
    rows = dict(
        cache.execute(
            "SELECT v.uid, v.id FROM vault.messages v JOIN vault.folders vf "
            "ON vf.id = v.folder_id WHERE vf.name = 'INBOX'"
        ).fetchall()
    )
    found = vault_row_states(cache, [rows[uid] for uid in uids])
    return {uid: state for uid in uids if (state := found.get(rows[uid])) is not None}


def sweep(cache: sqlite3.Connection) -> tuple[int, int]:
    """Whether the account's last sweep completed, and whether anything has dirtied it since."""
    return cache.execute(
        "SELECT last_complete_sweep IS NOT NULL, dirty FROM accounts WHERE id = ?", (ACCOUNT,)
    ).fetchone()


def deleted_rows(vault_db: sqlite3.Connection) -> list[tuple]:
    """Every deleted-mail row, oldest first."""
    return vault_db.execute(
        "SELECT account, folder, uid, flags, subject, trash_folder, trash_uid, in_vault, "
        "bin_entry, undone_at FROM deleted_mail ORDER BY id"
    ).fetchall()


def cached_modseq(cache: sqlite3.Connection) -> int | None:
    """The HIGHESTMODSEQ the cache holds for INBOX, which the next sync's STATUS is held to."""
    (found,) = cache.execute("SELECT highest_modseq FROM folders WHERE name = 'INBOX'").fetchone()
    return found


def sync_as_the_job_does(
    server: FakeImapServer, cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> tuple[FolderResult, list[tuple[str, int, int, frozenset[str]]]]:
    """Sync as the sync job does, renaming afterwards the vault files of the messages whose
    flags it found changed (D2); then say what it did to INBOX, and which changes it reported."""
    changes: list[tuple[str, int, int, frozenset[str]]] = []
    with server.connect() as reader:
        result = sync_account(
            reader, cache, ACCOUNT, flags_changed=lambda *change: changes.append(change)
        )
    flags_for_vault(vault, vault_db, cache, ACCOUNT, changes)
    (inbox,) = [folder for folder in result.folders if folder.folder == "INBOX"]
    return inbox, changes


def letters(vault_db: sqlite3.Connection, uid: int) -> str:
    """The flag letters in the name of the vault file one INBOX message was archived to (D2)."""
    (name,) = vault_db.execute(
        "SELECT m.file_name FROM messages m JOIN folders f ON f.id = m.folder_id "
        "WHERE f.name = 'INBOX' AND m.uid = ?",
        (uid,),
    ).fetchone()
    return parse_file_name(name).letters  # type: ignore[union-attr]


# --- Finding a row's message --------------------------------------------------------------------


def test_a_vault_only_row_has_no_server_copy(
    cache: sqlite3.Connection, server: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A vault copy the server no longer has can't be written to: nothing names it there."""
    archive(server, cache, vault, vault_db)
    (row,) = cache.execute("SELECT id FROM vault.messages ORDER BY id LIMIT 1").fetchone()
    assert server_copy(cache, VAULT, row) is not None  # The server still has it.
    server.expunge("INBOX", [1, 2, 3])
    sync(server, cache)
    assert server_copy(cache, VAULT, row) is None


def test_a_row_that_is_gone_has_no_copy(cache: sqlite3.Connection) -> None:
    """A row the cache no longer has gives None, rather than a copy of nothing."""
    assert server_copy(cache, SERVER, 9999) is None
    with pytest.raises(ValueError, match="SERVER or VAULT"):
        server_copy(cache, 7, 1)


def test_the_warning_says_whether_the_vault_has_a_copy(
    cache: sqlite3.Connection, server: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A plain delete needs no vault copy, and its confirmation says when there is none (D9)."""
    assert copies(cache)[0].in_vault is False
    assert delete_warning(False) == NOT_IN_VAULT
    archive(server, cache, vault, vault_db)
    assert copies(cache)[0].in_vault is True
    assert delete_warning(True) == IN_VAULT


# --- Flags --------------------------------------------------------------------------------------


def test_a_flag_change_writes_the_server_the_cache_and_the_file_name(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
) -> None:
    """The flags reach the server, the cache shows them at once, and the vault file is renamed
    to match without its bytes changing (#9's hash test, D2)."""
    archive(server, cache, vault, vault_db)
    before = files(vault)
    name = next(iter(before))
    digests = {hashlib.sha256(data).hexdigest() for data in before.values()}
    done = change_flags(
        writer, cache, copies(cache), add={"\\Seen"}, vault=vault, vault_db=vault_db
    )
    assert done.flags == {1: frozenset({"\\Seen"})}
    assert flags_in_cache(cache, 1) == {"\\Seen"}
    with server.connect() as reader:
        reader.examine("INBOX")
        assert reader.fetch_flags([1])[0].flags == {"\\Seen"}
    after = files(vault)
    renamed = next(each.now for each in done.renamed)
    assert done.renamed[0].was == name
    assert renamed != name
    assert parse_file_name(renamed) is not None
    assert parse_file_name(renamed).letters == "S"  # type: ignore[union-attr]
    assert set(after) == (set(before) - {name}) | {renamed}
    assert {hashlib.sha256(data).hexdigest() for data in after.values()} == digests
    assert doctor(vault, vault_db).problems == 0


def test_taking_a_flag_away_renames_the_file_back(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
) -> None:
    """A flag taken away leaves the name as it was, and the file is still the same file."""
    archive(server, cache, vault, vault_db)
    before = files(vault)
    change_flags(writer, cache, copies(cache), add={"\\Seen"}, vault=vault, vault_db=vault_db)
    change_flags(writer, cache, copies(cache), remove={"\\Seen"}, vault=vault, vault_db=vault_db)
    assert files(vault) == before
    assert doctor(vault, vault_db).problems == 0


def test_a_stale_cache_keeps_its_modseq(
    cache: sqlite3.Connection, server: FakeImapServer, writer: FakeWritableImapSession
) -> None:
    """While a sync is part way through the folder, and the cache behind the server, the STORE's
    MODSEQ isn't written, as no write's is: another client's change with a smaller one would be
    skipped by the next CHANGEDSINCE (#176, #306)."""
    chosen = copies(cache)
    server.set_flags("INBOX", 2, ["\\Flagged"])  # Another client, which this cache hasn't seen.
    (before,) = cache.execute("SELECT highest_modseq FROM folders WHERE name = 'INBOX'").fetchone()
    with transaction(cache):
        cache.execute("UPDATE folders SET stale = 1 WHERE name = 'INBOX'")
    change_flags(writer, cache, chosen, add={"\\Seen"})
    (after,) = cache.execute("SELECT highest_modseq FROM folders WHERE name = 'INBOX'").fetchone()
    assert after == before


def test_a_cache_behind_the_server_keeps_its_modseq_and_the_next_sync_catches_up(
    cache: sqlite3.Connection, server: FakeImapServer, writer: FakeWritableImapSession
) -> None:
    """Another client flagged message 2 since the sync, so the HIGHESTMODSEQ the write's SELECT
    reports isn't the cache's: the cache is behind, though no sync has marked it stale. The
    STORE's MODSEQ isn't written, as no write's is, so the next sync asks CHANGEDSINCE what the
    cache last read, and the other client's flag arrives; written, it would have been skipped
    for good (#176, #306)."""
    server.set_flags("INBOX", 2, ["\\Flagged"])
    (before,) = cache.execute("SELECT highest_modseq FROM folders WHERE name = 'INBOX'").fetchone()
    change_flags(writer, cache, copies(cache), add={"\\Seen"})
    (after,) = cache.execute("SELECT highest_modseq FROM folders WHERE name = 'INBOX'").fetchone()
    assert after == before
    sync(server, cache)
    assert flags_in_cache(cache, 2) == {"\\Flagged"}
    assert flags_in_cache(cache, 1) == {"\\Seen"}


@pytest.mark.parametrize(
    ("remove", "nth"),
    [(frozenset(), 1), (frozenset({"\\Flagged"}), 2)],
    ids=["before the store", "between its two stores"],
)
def test_another_clients_change_to_another_message_during_a_flag_change_reaches_the_next_sync(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
    remove: frozenset[str],
    nth: int,
) -> None:
    """Another client answers message 2 after U's SELECT: before U's store, or between the two
    stores of a change that takes a star away too. Each store's reply names message 1 with its
    MODSEQ, as Dovecot's does, so nothing is fetched. The answer's mod-sequence is below the
    last store's, so had the write moved the folder's cached HIGHESTMODSEQ there, as it did
    while the cache was in step at its SELECT, the next sync's STATUS would have matched it and
    every later CHANGEDSINCE would have started after the answer: never read, and missing from
    the vault file's name, until message 2 changed again. The write leaves it alone, so the next
    sync reads the answer, and message 1's own change back as no change (#306, D2)."""
    archive(server, cache, vault, vault_db)
    server.set_flags("INBOX", 1, ["\\Flagged"])
    sync_as_the_job_does(server, cache, vault, vault_db)
    server.before("store_flags", lambda: server.set_flags("INBOX", 2, ["\\Answered"]), nth=nth)
    done = change_flags(
        writer, cache, copies(cache), add={"\\Seen"}, remove=remove, vault=vault, vault_db=vault_db
    )
    assert set(done.modseqs) == {1}
    assert sent_by(server, writer).count("UID FETCH") == 0
    inbox, changes = sync_as_the_job_does(server, cache, vault, vault_db)
    assert [(uid, flags) for _, _, uid, flags in changes] == [(2, {"\\Answered"})]
    assert inbox.changed == 1
    assert (flags_in_cache(cache, 2), letters(vault_db, 2)) == ({"\\Answered"}, "R")
    mine = ({"\\Flagged", "\\Seen"} - remove, "S" if remove else "FS")
    assert (flags_in_cache(cache, 1), letters(vault_db, 1)) == mine


def test_a_star_set_on_the_same_message_before_the_store_reaches_the_next_sync(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
) -> None:
    """Another client stars message 1 after U's SELECT and before its store. The store's reply
    names the message with one MODSEQ, above the star's, so nothing in it tells the two changes
    apart: U writes down the flags the list worked out, \\Seen without the star, and the vault
    file's name takes S alone. A search for what changed since the SELECT would name message 1
    alone too. Had U moved the folder's cached HIGHESTMODSEQ to its store's, the star would never
    have been read. The write leaves it alone, so the next sync reads the message's flags back,
    star and all: the row and the file's name hold both (#306, D2)."""
    archive(server, cache, vault, vault_db)
    server.before("store_flags", lambda: server.set_flags("INBOX", 1, ["\\Flagged"]))
    done = change_flags(
        writer, cache, copies(cache), add={"\\Seen"}, vault=vault, vault_db=vault_db
    )
    assert (set(done.modseqs), done.flags) == ({1}, {1: {"\\Seen"}})
    assert (flags_in_cache(cache, 1), letters(vault_db, 1)) == ({"\\Seen"}, "S")
    inbox, changes = sync_as_the_job_does(server, cache, vault, vault_db)
    assert [(uid, flags) for _, _, uid, flags in changes] == [(1, {"\\Flagged", "\\Seen"})]
    assert inbox.changed == 1
    assert (flags_in_cache(cache, 1), letters(vault_db, 1)) == ({"\\Flagged", "\\Seen"}, "FS")


@pytest.mark.parametrize("undone", [False, True], ids=["s", "s, then u"])
def test_a_flag_change_leaves_the_cached_highestmodseq_and_the_next_sync_reads_no_change(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
    undone: bool,
) -> None:
    """Nothing overlaps s, and the store's reply names the message with its MODSEQ, as Dovecot's
    does. The folder's cached HIGHESTMODSEQ stays as the last sync left it all the same: only a
    sync, which has read every change up to what it writes there, moves it (#306). So the next
    sync's STATUS finds INBOX changed, and its CHANGEDSINCE reads the write's own change back, or
    its undo's. The cache holds those flags already, written as sync writes them, so that sync
    changes no row, reports no change and renames no vault file: nothing the list shows moves.
    It leaves the cache in step, and the sync after it is one STATUS for INBOX (D15)."""
    archive(server, cache, vault, vault_db)
    server.set_flags("INBOX", 1, ["\\Answered", "\\Seen"])  # Two flags, so the JSON has a comma.
    sync_as_the_job_does(server, cache, vault, vault_db)
    before = cached_modseq(cache)
    assert before is not None
    done = change_flags(
        writer, cache, copies(cache), add={"\\Flagged"}, vault=vault, vault_db=vault_db
    )
    assert done.modseqs[1] > before
    flags, named = {"\\Answered", "\\Flagged", "\\Seen"}, "FRS"
    if undone:
        undo(writer, cache, done.undo, vault=vault, vault_db=vault_db)
        flags, named = {"\\Answered", "\\Seen"}, "RS"
    assert cached_modseq(cache) == before
    server.calls.clear()
    inbox, changes = sync_as_the_job_does(server, cache, vault, vault_db)
    assert (inbox.unchanged, inbox.changed, changes) == (False, 0, [])
    commands = [call.command for call in server.calls.matching(folder="INBOX")]
    assert commands == ["STATUS", "EXAMINE", "UID FETCH"]
    assert (flags_in_cache(cache, 1), letters(vault_db, 1)) == (flags, named)
    server.calls.clear()
    inbox, changes = sync_as_the_job_does(server, cache, vault, vault_db)
    assert (inbox.unchanged, changes) == (True, [])
    assert [call.command for call in server.calls.matching(folder="INBOX")] == ["STATUS"]


def test_a_flag_change_on_a_shared_file_renames_nothing(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
) -> None:
    """A file that holds the same bytes for several copies keeps the flags of the folder it was
    first archived from: a flag change on another copy renames nothing (D2)."""
    archive(server, cache, vault, vault_db)
    before = files(vault)
    # The same message, copied into Archive by another client, archived again: no second file.
    server.add_message("Archive", note(1), internal_date=WHEN)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    assert files(vault) == before
    (row,) = cache.execute(
        "SELECT s.id FROM server_messages s JOIN folders f ON f.id = s.folder_id "
        "WHERE f.name = 'Archive' AND s.uid = 1"
    ).fetchone()
    copy = server_copy(cache, SERVER, row)
    assert copy is not None
    assert copy.in_vault is True  # The vault holds the message...
    assert copy.vault_row is None  # ...but no file's flags follow this copy.
    done = change_flags(writer, cache, [copy], add={"\\Seen"}, vault=vault, vault_db=vault_db)
    assert done.renamed == ()
    assert files(vault) == before


def test_a_flag_change_without_a_vault_renames_nothing(
    cache: sqlite3.Connection, writer: FakeWritableImapSession
) -> None:
    """Before the first archive there is no file to rename, and the write still happens."""
    done = change_flags(writer, cache, copies(cache), add={"\\Flagged"})
    assert done.renamed == ()
    assert flags_in_cache(cache, 1) == {"\\Flagged"}


def test_a_flag_change_needs_a_change(
    cache: sqlite3.Connection, writer: FakeWritableImapSession
) -> None:
    """Adding and taking away nothing, or the same flag both ways, is a mistake in the caller."""
    chosen = copies(cache)
    with pytest.raises(ValueError, match="at least one flag"):
        change_flags(writer, cache, chosen)
    with pytest.raises(ValueError, match="both add and take away"):
        change_flags(writer, cache, chosen, add={"\\Seen"}, remove={"\\Seen"})
    with pytest.raises(ValueError, match="at least one message"):
        change_flags(writer, cache, [], add={"\\Seen"})


def test_a_renumbered_folder_refuses_the_write(
    cache: sqlite3.Connection, server: FakeImapServer, writer: FakeWritableImapSession
) -> None:
    """Once the server has renumbered the folder the UIDs may name other messages, so nothing
    is written."""
    chosen = copies(cache)
    server.reset_uidvalidity("INBOX")
    with pytest.raises(WriteRefused, match="renumbered"):
        change_flags(writer, cache, chosen, add={"\\Seen"})
    assert server.calls.count("UID STORE") == 0


@pytest.mark.parametrize("silent_fetch", [True, False], ids=["a MODSEQ reply", "no reply"])
@pytest.mark.parametrize("flag", ["\\Seen", "\\Flagged"], ids=["U", "s"])
def test_a_flag_change_to_a_retired_uid_is_refused_rather_than_written_down(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
    flag: str,
    silent_fetch: bool,
) -> None:
    """Another client has taken the message away since the sync, so the UID STORE names nothing
    and, under CONDSTORE, the server reports no mod-sequence for it, whether or not it sends one
    for a .SILENT store; the fetch that stands in for that reply shows no message under the UID
    (#203). That is the evidence a store has instead of a COPYUID, so the change is refused: the
    cache keeps the flags it had, and above all the vault file keeps its name, rather than
    recording a change the server never took."""
    archive(server, cache, vault, vault_db)
    before = files(vault)
    chosen = copies(cache)
    server.expunge("INBOX", [1])
    server.silent_fetch = silent_fetch
    with pytest.raises(WriteRefused, match="shows no change to it: it is gone"):
        change_flags(writer, cache, chosen, add={flag}, vault=vault, vault_db=vault_db)
    assert server.calls.count("UID STORE") == 1  # It was sent, and its answer was read,
    assert sent_by(server, writer)[-1] == "UID FETCH"  # and so was the fetch's.
    assert flags_in_cache(cache, 1) == frozenset()
    assert files(vault) == before


def test_a_flag_change_without_condstore_stands_on_the_servers_word(
    tmp_path: Path, vault: Vault
) -> None:
    """Without CONDSTORE a store owes no mod-sequence, so its silence says nothing and the
    server's word stands: the flags and the file's name follow, even for a UID another client
    retired. The row stays present either way, so unlike a move this can never make the vault
    copy read as only copy (D9, invariant 3); the next sync's flag sweep puts it right."""
    server = FakeImapServer(without={"CONDSTORE"})
    server.add_message("INBOX", note(1), internal_date=WHEN)
    with closing(connect(tmp_path / "c.db", CACHE)) as cache:
        sync(server, cache)
        with closing(vault.open_db()) as vault_db, attach_vault(cache, vault):
            archive(server, cache, vault, vault_db)
            chosen = copies(cache)
            server.expunge("INBOX", [1])
            with server.connect_writable() as writer:
                done = change_flags(
                    writer, cache, chosen, add={"\\Seen"}, vault=vault, vault_db=vault_db
                )
            assert done.modseqs == {}  # Nothing was owed, so nothing was reported,
            assert sent_by(server, writer) == ["SELECT", "UID STORE", "LOGOUT"]  # nor fetched.
            assert done.uids == (1,)
            assert flags_in_cache(cache, 1) == {"\\Seen"}
            assert parse_file_name(done.renamed[0].now).letters == "S"  # type: ignore[union-attr]
            assert vault_states(cache, (1,)) == {1: MessageState(Place.IN_VAULT)}


# --- Flags, on a server that sends no FETCH for a .SILENT store (#203) ---------------------------


@pytest.mark.parametrize(
    ("flag", "words", "letters"),
    [("\\Seen", "Marked it read", "S"), ("\\Flagged", "Starred it", "F")],
    ids=["U", "s"],
)
def test_a_flag_change_the_stores_reply_names_nothing_for_is_confirmed_by_a_fetch(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
    flag: str,
    words: str,
    letters: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The server takes the store but sends no untagged FETCH for it, as RFC 7162 allows for a
    .SILENT store under CONDSTORE. A fetch shows the flag on the message with a MODSEQ above the
    HIGHESTMODSEQ the write's SELECT reported, so the change is written down as if the reply had
    named it: in the cache, in the vault file's name, and in the words the note shows. The log
    says the reply named nothing, which is how the owner tells Gmail's answer."""
    archive(server, cache, vault, vault_db)
    server.silent_fetch = False
    with caplog.at_level("INFO", logger="mail_archive.core.writes"):
        done = change_flags(
            writer, cache, copies(cache), add={flag}, vault=vault, vault_db=vault_db
        )
    assert "didn't name 1 of its messages; a fetch showed 1 of those changed" in caplog.text
    assert sent_by(server, writer) == ["SELECT", "UID STORE", "UID FETCH"]
    assert (done.uids, done.modseqs, done.flags) == ((1,), {}, {1: {flag}})
    assert done.undo.words == words
    assert flags_in_cache(cache, 1) == {flag}
    assert parse_file_name(done.renamed[0].now).letters == letters  # type: ignore[union-attr]
    assert doctor(vault, vault_db).problems == 0


def test_a_fetched_modseq_never_moves_the_cached_highestmodseq(
    cache: sqlite3.Connection, server: FakeImapServer, writer: FakeWritableImapSession
) -> None:
    """No MODSEQ goes into the folder's cached HIGHESTMODSEQ, a fetched one no more than the
    store's own (#306). A fetch comes later, so the MODSEQ it shows may be another client's newer
    change to the same message, made after a change to another message the cache hasn't read:
    taking it would have the next CHANGEDSINCE skip that one. Left alone, the next sync reads
    this write's own change again, which changes nothing, and still finds the other client's."""
    (before,) = cache.execute("SELECT highest_modseq FROM folders WHERE name = 'INBOX'").fetchone()
    server.silent_fetch = False

    def another_client() -> None:
        server.set_flags("INBOX", 2, ["\\Answered"])
        server.set_flags("INBOX", 1, ["\\Seen", "\\Flagged"])

    server.before("fetch_flags", another_client)
    done = change_flags(writer, cache, copies(cache), add={"\\Seen"})
    assert done.flags == {1: {"\\Seen", "\\Flagged"}}
    (after,) = cache.execute("SELECT highest_modseq FROM folders WHERE name = 'INBOX'").fetchone()
    assert after == before
    sync(server, cache)
    assert flags_in_cache(cache, 2) == {"\\Answered"}


def test_a_store_whose_reply_names_every_message_draws_no_fetch(
    cache: sqlite3.Connection, server: FakeImapServer, writer: FakeWritableImapSession
) -> None:
    """Where the store's reply names each message with a MODSEQ, as Dovecot's does, that is the
    answer: nothing more is sent, so a server that reports costs no extra round trip."""
    done = change_flags(writer, cache, copies(cache, (1, 2)), add={"\\Seen"})
    assert done.uids == (1, 2)
    assert sent_by(server, writer) == ["SELECT", "UID STORE"]


@pytest.mark.parametrize("silent_fetch", [True, False], ids=["a MODSEQ reply", "no reply"])
def test_a_flag_the_message_has_already_is_refused_as_the_list_being_out_of_date(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
    silent_fetch: bool,
) -> None:
    """Webmail marked the message read since the sync, so U's store had nothing to change on it.
    The fetch shows \\Seen, but with the MODSEQ the message had when the write opened the
    folder: nothing has changed it since. Taken as this write's change, its undo would mark
    unread a message that was read before U, so it is refused, as the list being out of date,
    and nothing is written down."""
    archive(server, cache, vault, vault_db)
    before = files(vault)
    server.set_flags("INBOX", 1, ["\\Seen"])
    server.silent_fetch = silent_fetch
    with pytest.raises(WriteRefused, match="its flags weren't as the list says"):
        change_flags(writer, cache, copies(cache), add={"\\Seen"}, vault=vault, vault_db=vault_db)
    assert flags_in_cache(cache, 1) == frozenset()
    assert files(vault) == before


@pytest.mark.parametrize("added", [True, False], ids=["a flag added", "a flag taken away"])
def test_a_change_another_client_takes_back_before_the_fetch_is_refused(
    cache: sqlite3.Connection, server: FakeImapServer, writer: FakeWritableImapSession, added: bool
) -> None:
    """The store set \\Seen, or took it away, and another client changed it back before the
    fetch. The fetch shows a new MODSEQ, but not the change, so the change isn't on the
    message, and nothing is written down."""
    had = set() if added else {"\\Seen"}
    server.set_flags("INBOX", 1, had)
    sync(server, cache)
    server.silent_fetch = False
    server.before("fetch_flags", lambda: server.set_flags("INBOX", 1, had))
    with pytest.raises(WriteRefused, match="shows no change to it"):
        if added:
            change_flags(writer, cache, copies(cache), add={"\\Seen"})
        else:
            change_flags(writer, cache, copies(cache), remove={"\\Seen"})
    assert flags_in_cache(cache, 1) == had


def test_a_fetch_writes_down_the_flags_the_server_shows(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
) -> None:
    """Webmail starred the message since the sync, so the list shows no star. The fetch that
    confirms U shows the server's flags, star and all, and those are what the cache and the
    vault file's name take, rather than the list's with \\Seen added. Undo takes away only the
    \\Seen that U added, and is confirmed by its own fetch."""
    archive(server, cache, vault, vault_db)
    server.set_flags("INBOX", 1, ["\\Flagged"])
    server.silent_fetch = False
    done = change_flags(
        writer, cache, copies(cache), add={"\\Seen"}, vault=vault, vault_db=vault_db
    )
    assert done.flags == {1: {"\\Seen", "\\Flagged"}}
    assert flags_in_cache(cache, 1) == {"\\Seen", "\\Flagged"}
    assert parse_file_name(done.renamed[0].now).letters == "FS"  # type: ignore[union-attr]
    assert undo(writer, cache, done.undo, vault=vault, vault_db=vault_db) == "Marked it unread."
    assert flags_in_cache(cache, 1) == {"\\Flagged"}
    with server.connect() as reader:
        reader.examine("INBOX")
        assert reader.fetch_flags([1])[0].flags == {"\\Flagged"}
    letters = sorted(parse_file_name(name).letters for name in files(vault))  # type: ignore[union-attr]
    assert letters == ["", "", "F"]  # The star stays in the name; the S went with the undo.


def test_only_the_messages_a_fetch_shows_changed_are_written_down(
    cache: sqlite3.Connection, server: FakeImapServer, writer: FakeWritableImapSession
) -> None:
    """Of two messages, another client deleted one since the sync, so the fetch shows only the
    other: only it is written down, counted and undone."""
    server.silent_fetch = False
    server.expunge("INBOX", [1])
    done = change_flags(writer, cache, copies(cache, (1, 2)), add={"\\Seen"})
    assert done.uids == (2,)
    assert done.undo.words == "Marked it read"
    assert [reversal.uid for reversal in done.undo.reversals] == [2]
    assert (flags_in_cache(cache, 1), flags_in_cache(cache, 2)) == (frozenset(), {"\\Seen"})


@pytest.mark.parametrize("error", [ImapCommandError, ImapConnectionError], ids=["NO", "dropped"])
def test_a_fetch_that_fails_leaves_the_change_for_the_next_sync(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
    error: type[Exception],
) -> None:
    """The store went through, but the fetch that checks it failed, so nothing shows what it
    changed: nothing is written down, the refusal says the change may be on the server, and the
    next sync brings it."""
    archive(server, cache, vault, vault_db)
    before = files(vault)
    server.silent_fetch = False
    server.fail("fetch_flags", error=error)
    with pytest.raises(WriteRefused, match="the fetch that checks what it changed failed"):
        change_flags(writer, cache, copies(cache), add={"\\Seen"}, vault=vault, vault_db=vault_db)
    assert flags_in_cache(cache, 1) == frozenset()
    assert files(vault) == before
    sync(server, cache)
    assert flags_in_cache(cache, 1) == {"\\Seen"}


@pytest.mark.parametrize("silent_fetch", [True, False], ids=["a MODSEQ reply", "no reply"])
@pytest.mark.parametrize("since", ["deleted", "put back"])
def test_an_undo_the_server_shows_no_change_for_is_refused(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
    since: str,
    silent_fetch: bool,
) -> None:
    """Since U, another client deleted the message, or marked it unread itself, so the undo's
    store had nothing to change, and neither its reply nor the fetch after it shows a change.
    The undo of a flag change is read by the same rule as the change (#203): it is refused,
    says why, and leaves the cache and the vault file's name as U left them, rather than
    recording a change the server never took."""
    archive(server, cache, vault, vault_db)
    server.silent_fetch = silent_fetch
    done = change_flags(
        writer, cache, copies(cache), add={"\\Seen"}, vault=vault, vault_db=vault_db
    )
    marked = files(vault)
    if since == "deleted":
        server.expunge("INBOX", [1])
    else:
        server.set_flags("INBOX", 1, [])
    with pytest.raises(WriteRefused, match="another client has put its flags back already"):
        undo(writer, cache, done.undo, vault=vault, vault_db=vault_db)
    assert flags_in_cache(cache, 1) == {"\\Seen"}
    assert files(vault) == marked


def test_an_undo_whose_fetch_fails_is_left_for_the_next_sync(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
) -> None:
    """The undo's store went through, but the fetch that checks it failed, so nothing is written
    down and the refusal says the change may be on the server; the next sync brings it."""
    archive(server, cache, vault, vault_db)
    server.silent_fetch = False
    done = change_flags(
        writer, cache, copies(cache), add={"\\Seen"}, vault=vault, vault_db=vault_db
    )
    marked = files(vault)
    server.fail("fetch_flags", error=ImapCommandError)
    with pytest.raises(WriteRefused, match="the fetch that checks what it changed failed"):
        undo(writer, cache, done.undo, vault=vault, vault_db=vault_db)
    assert flags_in_cache(cache, 1) == {"\\Seen"}
    assert files(vault) == marked
    sync(server, cache)
    assert flags_in_cache(cache, 1) == frozenset()


@pytest.mark.parametrize(
    "scenario",
    [
        "marked read",
        "marked read and undone",
        "read already",
        "taken back before the fetch",
        "the fetch failed",
    ],
)
def test_no_answer_to_a_flag_change_makes_a_vault_copy_read_as_only_copy(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
    scenario: str,
) -> None:
    """Whatever the fetch that stands in for the store's reply shows, and whatever undo then
    does, the message is still on the server, so its vault copy never reads as only copy: not
    after the write, and not after the sweep that follows it (D9, invariant 3). A flag change
    never takes a row out of its folder's list."""
    archive(server, cache, vault, vault_db)
    server.silent_fetch = False
    if scenario == "read already":
        server.set_flags("INBOX", 1, ["\\Seen"])
    elif scenario == "taken back before the fetch":
        server.before("fetch_flags", lambda: server.set_flags("INBOX", 1, []))
    elif scenario == "the fetch failed":
        server.fail("fetch_flags", error=ImapCommandError)
    with contextlib.suppress(WriteRefused):
        done = change_flags(
            writer, cache, copies(cache), add={"\\Seen"}, vault=vault, vault_db=vault_db
        )
        if scenario == "marked read and undone":
            undo(writer, cache, done.undo, vault=vault, vault_db=vault_db)
    states = vault_states(cache, (1, 2, 3))
    assert Place.ONLY_COPY not in {state.place for state in states.values()}
    sync(server, cache)
    assert sweep(cache) == (1, 0)
    states = vault_states(cache, (1, 2, 3))
    assert Place.ONLY_COPY not in {state.place for state in states.values()}


def test_a_flag_change_sync_found_renames_the_file(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """A flag set elsewhere, as in webmail, renames the vault file once a sync has found it,
    and the bytes don't change (D2, #9's hash test)."""
    archive(server, cache, vault, vault_db)
    before = files(vault)
    name = next(iter(before))
    digest = sha256_file(next(path for path in (vault.root / MAILDIR).rglob(name)))
    server.set_flags("INBOX", 1, ["\\Seen", "\\Answered"])
    # As the sync job and `mail-archive sync` do it: the sync says which messages' flags it
    # changed, and the names follow afterwards, under the vault's lock.
    changes: list[tuple[str, int, int, frozenset[str]]] = []
    with server.connect() as reader:
        result = sync_account(
            reader,
            cache,
            ACCOUNT,
            flags_changed=lambda *change: changes.append(change),  # noqa: B023
        )
    assert sum(folder.changed for folder in result.folders) == 1
    assert changes == [("INBOX", 1700000001, 1, frozenset({"\\Seen", "\\Answered"}))]
    renamed = flags_for_vault(vault, vault_db, cache, ACCOUNT, changes)
    assert len(renamed) == 1
    after = files(vault)
    assert parse_file_name(renamed[0].now).letters == "RS"  # type: ignore[union-attr]
    assert set(after) == (set(before) - {name}) | {renamed[0].now}
    assert sha256_file(next(path for path in (vault.root / MAILDIR).rglob(renamed[0].now))) == (
        digest
    )
    assert doctor(vault, vault_db).problems == 0


def test_a_sync_rename_of_a_message_without_a_file_does_nothing(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Mail that isn't archived has no name to write flags into."""
    assert flags_for_vault(vault, vault_db, cache, ACCOUNT, [("INBOX", 1, 1, {"\\Seen"})]) == ()


# --- Renames owed (#420) ------------------------------------------------------------------------


def changes_read(
    server: FakeImapServer, cache: sqlite3.Connection
) -> list[tuple[str, int, int, frozenset[str]]]:
    """Sync, renaming nothing, and say which messages' flags the sync changed, as the sync job
    and the watchers hear it."""
    changes: list[tuple[str, int, int, frozenset[str]]] = []
    with server.connect() as reader:
        sync_account(reader, cache, ACCOUNT, flags_changed=lambda *change: changes.append(change))
    return changes


def owed(cache: sqlite3.Connection) -> list[int]:
    """The header cache rows whose messages' vault files owe a rename for their flags."""
    return [row for (row,) in cache.execute("SELECT message FROM owed_renames ORDER BY 1")]


def test_a_sync_renames_to_the_flags_the_cache_holds_not_those_it_read(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
) -> None:
    """A sync's rename takes the flags the header cache holds as it is made, not those the sync
    read: a write of the app's own that changed them in between, under the vault's lock, keeps
    its letters, rather than have the sync put back the older ones it read (#420)."""
    archive(server, cache, vault, vault_db)
    server.set_flags("INBOX", 1, ["\\Answered"])  # As in webmail.
    changes = changes_read(server, cache)
    assert changes == [("INBOX", 1700000001, 1, frozenset({"\\Answered"}))]
    change_flags(writer, cache, copies(cache), add={"\\Seen"}, vault=vault, vault_db=vault_db)
    assert letters(vault_db, 1) == "RS"
    renamed = flags_for_vault(vault, vault_db, cache, ACCOUNT, changes)
    assert [one.renamed for one in renamed] == [False]  # Named so already.
    assert letters(vault_db, 1) == "RS"
    assert owed(cache) == []


def test_a_rename_owed_is_made_later_to_the_flags_the_cache_holds_then(
    cache: sqlite3.Connection, server: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """While another command holds the vault, a sync's flag changes are owed and the file keeps
    its name. The next holder of the vault's lock, with no change of its own, makes the rename,
    to the flags the cache holds then, which a later sync, turned away too, changed again: so
    no rename puts back flags older than the cache's. The bytes don't change (D2, #420)."""
    archive(server, cache, vault, vault_db)
    before = files(vault)
    server.set_flags("INBOX", 1, ["\\Answered"])
    owe_renames(cache, ACCOUNT, changes_read(server, cache))  # As the busy vault has it.
    server.set_flags("INBOX", 1, ["\\Answered", "\\Flagged"])
    owe_renames(cache, ACCOUNT, changes_read(server, cache))  # Owed already: no second row.
    assert len(owed(cache)) == 1
    assert files(vault) == before
    renamed = flags_for_vault(vault, vault_db, cache, ACCOUNT, ())
    assert [parse_file_name(one.now).letters for one in renamed] == ["FR"]  # type: ignore[union-attr]
    assert owed(cache) == []
    after = files(vault)
    assert sorted(after.values()) == sorted(before.values())  # The same bytes, renamed.
    assert renamed[0].now in after and renamed[0].was not in after
    assert doctor(vault, vault_db).problems == 0


def test_an_owed_rename_whose_flags_change_as_it_is_made_stays_owed(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sync that writes newer flags into the cache while an owed rename is made, as one of
    another account or process can, keeps the rename owed rather than let it go with the older
    letters, so the holder's next pass names the file for the newer flags (#420)."""
    archive(server, cache, vault, vault_db)
    server.set_flags("INBOX", 1, ["\\Answered"])
    owe_renames(cache, ACCOUNT, changes_read(server, cache))
    rename = writes.rename_for_flags
    named: list[str] = []

    def meanwhile(*args: object, **options: object) -> object:
        done = rename(*args, **options)  # type: ignore[arg-type]
        named.append(letters(vault_db, 1))
        if len(named) == 1:  # Another sync writes newer flags, and its rename is owed already.
            server.set_flags("INBOX", 1, ["\\Answered", "\\Seen"])
            owe_renames(cache, ACCOUNT, changes_read(server, cache))
        return done

    monkeypatch.setattr(writes, "rename_for_flags", meanwhile)
    flags_for_vault(vault, vault_db, cache, ACCOUNT, ())
    assert named == ["R", "RS"]
    assert owed(cache) == []


def test_flags_that_change_at_every_owed_rename_end_the_passes_with_it_owed(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flags that change again as each pass makes their rename keep the holder of the vault's
    lock no longer than its passes: the rename stays owed, for the next holder (#420)."""
    archive(server, cache, vault, vault_db)
    server.set_flags("INBOX", 1, ["\\Answered"])
    owe_renames(cache, ACCOUNT, changes_read(server, cache))
    rename = writes.rename_for_flags
    flags = iter([["\\Seen"], ["\\Flagged"], ["\\Draft"], ["\\Answered"]])

    def again(*args: object, **options: object) -> object:
        done = rename(*args, **options)  # type: ignore[arg-type]
        server.set_flags("INBOX", 1, next(flags))
        changes_read(server, cache)
        return done

    monkeypatch.setattr(writes, "rename_for_flags", again)
    assert len(flags_for_vault(vault, vault_db, cache, ACCOUNT, ())) == writes._PASSES
    assert len(owed(cache)) == 1
    monkeypatch.undo()
    flags_for_vault(vault, vault_db, cache, ACCOUNT, ())
    assert letters(vault_db, 1) == "D"
    assert owed(cache) == []


def test_an_owed_rename_never_replaces_a_file(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An owed rename whose name another file has taken is logged and let go, as a sync's own
    is: no file is replaced, and neither file's bytes change (D2, #420)."""
    archive(server, cache, vault, vault_db)
    server.set_flags("INBOX", 1, ["\\Seen"])
    owe_renames(cache, ACCOUNT, changes_read(server, cache))
    ((name, path),) = vault_db.execute(
        "SELECT m.file_name, f.path FROM messages m JOIN folders f ON f.id = m.folder_id "
        "WHERE f.name = 'INBOX' AND m.uid = 1"
    ).fetchall()
    cur = vault.root / MAILDIR / ACCOUNT / path / "cur"
    parsed = parse_file_name(name)
    assert parsed is not None
    taken = cur / f"{parsed.base}:2,S.eml"
    taken.write_bytes(b"another file")
    held = (cur / name).read_bytes()
    assert flags_for_vault(vault, vault_db, cache, ACCOUNT, ()) == ()
    assert (cur / name).read_bytes() == held
    assert taken.read_bytes() == b"another file"
    assert "is taken" in caplog.text
    assert owed(cache) == []


def test_an_owed_rename_of_mail_the_server_no_longer_has_renames_nothing(
    cache: sqlite3.Connection, server: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Once the server copy has gone, only the user's own actions change a file's name, so a
    rename still owed for it renames nothing, and is let go (D2, #420)."""
    archive(server, cache, vault, vault_db)
    before = files(vault)
    server.set_flags("INBOX", 1, ["\\Seen"])
    owe_renames(cache, ACCOUNT, changes_read(server, cache))
    server.expunge("INBOX", [1])
    sync(server, cache)
    assert flags_for_vault(vault, vault_db, cache, ACCOUNT, ()) == ()
    assert files(vault) == before
    assert owed(cache) == []


def test_an_owed_rename_of_another_copy_of_a_shared_file_renames_nothing(
    cache: sqlite3.Connection, server: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A file that holds the same bytes for several copies keeps the flags of the folder it was
    first archived from, so a rename owed for another copy's flags renames nothing (D2, #420)."""
    archive(server, cache, vault, vault_db)
    before = files(vault)
    server.add_message("Archive", note(1), internal_date=WHEN)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    assert files(vault) == before  # No second file.
    server.set_flags("Archive", 1, ["\\Seen"])
    changes = changes_read(server, cache)
    assert [change[0] for change in changes] == ["Archive"]
    owe_renames(cache, ACCOUNT, changes)
    assert flags_for_vault(vault, vault_db, cache, ACCOUNT, ()) == ()
    assert files(vault) == before
    assert owed(cache) == []


def test_a_stop_between_owed_renames_leaves_the_rest_owed(
    cache: sqlite3.Connection, server: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Asked to stop, as the TUI's jobs are as it quits, the renames not made yet stay owed,
    for the next holder of the vault's lock (#420)."""
    archive(server, cache, vault, vault_db)
    for uid in (1, 2, 3):
        server.set_flags("INBOX", uid, ["\\Seen"])
    owe_renames(cache, ACCOUNT, changes_read(server, cache))
    asked = iter([False, True])
    renamed = flags_for_vault(
        vault, vault_db, cache, ACCOUNT, (), stopping=lambda: next(asked, True)
    )
    assert len(renamed) == 1
    assert len(owed(cache)) == 2
    assert len(flags_for_vault(vault, vault_db, cache, ACCOUNT, ())) == 2
    assert [letters(vault_db, uid) for uid in (1, 2, 3)] == ["S", "S", "S"]
    assert owed(cache) == []


def test_a_vault_gone_as_owed_renames_are_made_keeps_the_rest_owed(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A vault whose drive goes away as owed renames are made stops them: those made are let go,
    and the rest stay owed until the vault is back (#420)."""
    archive(server, cache, vault, vault_db)
    for uid in (1, 2, 3):
        server.set_flags("INBOX", uid, ["\\Seen"])
    owe_renames(cache, ACCOUNT, changes_read(server, cache))
    rename = writes.rename_for_flags
    calls = iter([rename])

    def gone_after_one(*args: object, **options: object) -> object:
        made = next(calls, None)
        if made is None:
            raise VaultGone("the vault's directory is gone")
        return made(*args, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(writes, "rename_for_flags", gone_after_one)
    with pytest.raises(VaultGone):
        flags_for_vault(vault, vault_db, cache, ACCOUNT, ())
    assert len(owed(cache)) == 2
    monkeypatch.undo()
    assert len(flags_for_vault(vault, vault_db, cache, ACCOUNT, ())) == 2
    assert owed(cache) == []


# --- rename_for_flags itself --------------------------------------------------------------------


def test_rename_for_flags_is_idempotent(
    cache: sqlite3.Connection, server: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Renaming to the name it already has changes nothing, and says so."""
    archive(server, cache, vault, vault_db)
    (row,) = vault_db.execute("SELECT id FROM messages ORDER BY id LIMIT 1").fetchone()
    first = rename_for_flags(vault, vault_db, row, {"\\Seen"})
    assert first is not None
    assert first.renamed is True
    again = rename_for_flags(vault, vault_db, row, {"\\Seen"})
    assert again is not None
    assert again.renamed is False
    assert again.now == first.now


def test_rename_for_flags_never_replaces_a_file(
    cache: sqlite3.Connection, server: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A name another file already has stops the rename: no file is ever replaced (D2)."""
    archive(server, cache, vault, vault_db)
    (row,) = vault_db.execute("SELECT id FROM messages ORDER BY id LIMIT 1").fetchone()
    ((name, path),) = vault_db.execute(
        "SELECT m.file_name, f.path FROM messages m JOIN folders f ON f.id = m.folder_id "
        "WHERE m.id = ?",
        (row,),
    ).fetchall()
    cur = vault.root / MAILDIR / ACCOUNT / path / "cur"
    parsed = parse_file_name(name)
    assert parsed is not None
    taken = cur / f"{parsed.base}:2,S.eml"
    taken.write_bytes(b"another file")
    with pytest.raises(Exception, match="is taken"):
        rename_for_flags(vault, vault_db, row, {"\\Seen"})
    assert (cur / name).is_file()
    assert taken.read_bytes() == b"another file"


def test_rename_for_flags_records_a_name_a_crash_left(
    cache: sqlite3.Connection, server: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A crash between the rename and the commit leaves the file under its new name; the next
    call records that name for the row rather than call the file missing."""
    archive(server, cache, vault, vault_db)
    (row,) = vault_db.execute("SELECT id FROM messages ORDER BY id LIMIT 1").fetchone()
    ((name, path),) = vault_db.execute(
        "SELECT m.file_name, f.path FROM messages m JOIN folders f ON f.id = m.folder_id "
        "WHERE m.id = ?",
        (row,),
    ).fetchall()
    cur = vault.root / MAILDIR / ACCOUNT / path / "cur"
    parsed = parse_file_name(name)
    assert parsed is not None
    left = f"{parsed.base}:2,S.eml"
    (cur / name).rename(cur / left)  # As the rename did, before its commit.
    recorded = rename_for_flags(vault, vault_db, row, {"\\Seen"})
    assert recorded is not None
    assert (recorded.now, recorded.renamed) == (left, False)
    assert doctor(vault, vault_db).problems == 0


def test_rename_for_flags_passes_over_what_it_cant_name(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """No row, a missing row, or an L<hash> name: nothing to write a server's flags into."""
    assert rename_for_flags(vault, vault_db, 999, {"\\Seen"}) is None


# --- Moving -------------------------------------------------------------------------------------


def test_a_move_takes_the_row_out_of_the_folders_list(
    cache: sqlite3.Connection, writer: FakeWritableImapSession
) -> None:
    """The mail reaches the other folder, and the list it left stops showing it at once."""
    done = move_messages(writer, cache, copies(cache), ARCHIVE)
    assert done.how == "move"
    assert done.new_uids == {1: 1}
    (present,) = cache.execute(
        "SELECT s.present FROM server_messages s JOIN folders f ON f.id = s.folder_id "
        "WHERE f.name = 'INBOX' AND s.uid = 1"
    ).fetchone()
    assert present == 0


def test_a_moved_minimal_row_keeps_what_its_header_says_for_threading_it(
    tmp_path: Path, server: FakeImapServer, vault: Vault, writer: FakeWritableImapSession
) -> None:
    """A message whose header row sync couldn't read moves as any does: the row written where
    it went is a minimal row too, with what the message's header says for threading it, and
    the thread that gave it, its parent's (#136); and with the version of the minimal fetch
    that read it (#242), so the retry doesn't fetch it again."""
    reply = test_conversations.note("reply", references=["note-1"])
    server.add_message("INBOX", reply, internal_date=WHEN)
    with closing(connect(tmp_path / "minimal.db", CACHE)) as cache:
        with server.connect() as session:
            reading = Unreadable(session, {"<reply@example.com>"})
            assert sync_account(reading, cache, ACCOUNT).swept  # type: ignore[arg-type]
        with attach_vault(cache, vault):
            done = move_messages(writer, cache, copies(cache, (4,)), ARCHIVE)
        left, went = cache.execute(
            "SELECT unreadable_headers, minimal_in_reply_to, minimal_refs, minimal_date, thread, "
            "minimal_gm_thrid, minimal_fetch "
            "FROM server_messages WHERE message_id = '<reply@example.com>' ORDER BY id"
        ).fetchall()
        (parent,) = cache.execute(
            "SELECT thread FROM server_messages WHERE message_id = '<note-1@example.com>'"
        ).fetchone()
    assert done.new_uids == {4: 1}
    assert went == left
    assert left[:3] == (1, None, "<note-1@example.com>")
    assert left[3] is not None and left[4] == parent is not None
    assert left[5:] == (None, MINIMAL_FETCH)  # No X-GM-THRID off Gmail.


def test_a_move_to_the_folder_it_is_in_is_refused(
    cache: sqlite3.Connection, writer: FakeWritableImapSession
) -> None:
    """Moving mail to its own folder would be a no-op the server might still charge for."""
    with pytest.raises(WriteRefused, match="already"):
        move_messages(writer, cache, copies(cache), MoveFolder("INBOX"))


def test_a_move_without_move_or_uidplus_is_refused(tmp_path: Path, vault: Vault) -> None:
    """A server that offers neither can't move mail by UID, so the move says why (D9)."""
    server = FakeImapServer(without={"MOVE", "UIDPLUS"})
    server.add_folder("Archive", special_use="\\Archive")
    server.add_message("INBOX", note(1), internal_date=WHEN)
    with closing(connect(tmp_path / "c.db", CACHE)) as cache:
        sync(server, cache)
        with attach_vault(cache, vault), server.connect_writable() as writer:
            with pytest.raises(WriteRefused, match="neither MOVE nor UIDPLUS"):
                move_messages(writer, cache, copies(cache), ARCHIVE)


def test_a_gmail_move_between_labels_changes_labels(tmp_path: Path, vault: Vault) -> None:
    """On Gmail a move between two label views is a label change, never a move (D2)."""
    server = FakeImapServer(gmail=True)
    server.add_message("INBOX", PLAIN, internal_date=WHEN, labels=["\\Inbox"])
    with closing(connect(tmp_path / "c.db", CACHE)) as cache:
        sync(server, cache)
        (row,) = cache.execute(
            "SELECT s.id FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE f.name = '[Gmail]/All Mail'"
        ).fetchone()
        with attach_vault(cache, vault), server.connect_writable() as writer:
            copy = server_copy(cache, SERVER, row)
            assert copy is not None
            inbox = MoveFolder("INBOX", label="\\Inbox")
            label = MoveFolder("Receipts", label="Receipts")
            done = move_messages(writer, cache, [copy], label, source=inbox)
        assert done.how == "labels"
        assert server.calls.count("UID MOVE") == 0
        assert server.calls.count("UID STORE") == 2


def test_undo_puts_a_gmail_label_move_back(tmp_path: Path, vault: Vault) -> None:
    """Undoing a label move takes the label it added away and puts the one it removed back,
    in All Mail, where a Gmail message lives and keeps its UID (D2)."""
    server = FakeImapServer(gmail=True)
    server.add_message("INBOX", PLAIN, internal_date=WHEN, labels=["\\Inbox"])
    with closing(connect(tmp_path / "c.db", CACHE)) as cache:
        sync(server, cache)
        (row,) = cache.execute(
            "SELECT s.id FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE f.name = '[Gmail]/All Mail'"
        ).fetchone()
        with attach_vault(cache, vault), server.connect_writable() as writer:
            copy = server_copy(cache, SERVER, row)
            assert copy is not None
            inbox = MoveFolder("INBOX", label="\\Inbox")
            label = MoveFolder("Receipts", label="Receipts")
            done = move_messages(writer, cache, [copy], label, source=inbox)
            assert done.undo.undoable
            writer.select("INBOX")
            assert writer.search_all_uids() == []  # Out of INBOX, into Receipts.
            undo(writer, cache, done.undo)
            writer.select("INBOX")
            assert len(writer.search_all_uids()) == 1  # Back in INBOX...
            writer.select("Receipts")
            assert writer.search_all_uids() == []  # ...and out of Receipts.


def test_a_gmail_delete_is_a_move_to_trash(tmp_path: Path, vault: Vault) -> None:
    """Trash is where a Gmail message lives, not a label, so deleting is a real move (D2)."""
    server = FakeImapServer(gmail=True)
    server.add_message("INBOX", PLAIN, internal_date=WHEN, labels=["\\Inbox"])
    with closing(connect(tmp_path / "c.db", CACHE)) as cache:
        sync(server, cache)
        (row,) = cache.execute(
            "SELECT s.id FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE f.name = '[Gmail]/All Mail'"
        ).fetchone()
        with attach_vault(cache, vault), server.connect_writable() as writer:
            copy = server_copy(cache, SERVER, row)
            assert copy is not None
            trash = MoveFolder("[Gmail]/Trash", special_use="\\Trash")
            done = move_messages(writer, cache, [copy], trash)
        assert done.how == "move"
        assert server.calls.count("UID MOVE") == 1


def test_off_gmail_a_move_out_of_a_folder_flagged_all_is_a_move(
    tmp_path: Path, vault: Vault
) -> None:
    """Only Gmail's folders are views of All Mail (D2). On another server a folder flagged
    \\All is a folder like any other, so a move out of it stays a real UID MOVE (#233)."""
    server = FakeImapServer()
    server.add_folder("All", special_use="\\All")
    server.add_folder("Archive", special_use="\\Archive")
    server.add_message("All", note(1), internal_date=WHEN)
    everything = MoveFolder("All", special_use="\\All")
    with closing(connect(tmp_path / "c.db", CACHE)) as cache:
        sync(server, cache)
        (row,) = cache.execute(
            "SELECT s.id FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE f.name = 'All'"
        ).fetchone()
        with attach_vault(cache, vault), server.connect_writable() as writer:
            copy = server_copy(cache, SERVER, row)
            assert copy is not None
            assert copy.special_use == "\\All"
            done = move_messages(writer, cache, [copy], ARCHIVE, source=everything)
        assert (done.how, done.undo.words) == ("move", "Moved it to Archive")
        assert server.calls.count("UID MOVE") == 1
        assert server.calls.count("UID STORE") == 0


# --- Plain delete -------------------------------------------------------------------------------


def test_a_plain_delete_moves_to_trash_and_writes_it_down(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
) -> None:
    """It needs no vault copy: the mail goes to Trash and the delete is recorded, with the UID
    the server's COPYUID gave it there (D9, invariant 1)."""
    chosen = copies(cache)
    done = plain_delete(writer, cache, vault, vault_db, chosen, TRASH)
    assert done.trash == "Trash"
    assert done.in_vault == 0
    ((account, folder, uid, flags, subject, trash, trash_uid, in_vault, entry, undone),) = (
        deleted_rows(vault_db)
    )
    assert (account, folder, uid) == (ACCOUNT, "INBOX", 1)
    assert json.loads(flags) == []
    assert subject == "Note 1"
    assert (trash, trash_uid, in_vault, entry, undone) == ("Trash", 1, 0, None, None)
    with writer._server.connect() as reader:
        reader.examine("Trash")
        assert reader.search_all_uids() == [1]


def test_a_plain_delete_keeps_the_bytes_of_unarchived_mail(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
    tmp_path: Path,
) -> None:
    """Mail that was cached but never archived gets a copy in the vault bin (#33)."""
    bodies = BodyCache(tmp_path / "bodies")
    bodies.put(ACCOUNT, "INBOX", 1700000001, 1, note(1))
    done = plain_delete(writer, cache, vault, vault_db, copies(cache), TRASH, bodies=bodies)
    assert len(done.kept) == 1
    entry = vault_bin.entry(vault_db, done.kept[0])
    assert entry is not None
    assert entry.reason is vault_bin.Reason.DELETED
    assert entry.sha256 == hashlib.sha256(note(1)).hexdigest()
    assert entry.path.startswith(f"{MAILDIR}/{ACCOUNT}/INBOX/cur/")
    assert (vault.root / entry.location).read_bytes() == note(1)
    assert deleted_rows(vault_db)[0][8] == entry.id


def test_a_plain_delete_keeps_the_bytes_of_several_unarchived_messages(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
    tmp_path: Path,
) -> None:
    """Several messages cached but never archived each get a copy in the vault bin, in one batch
    (#339): an entry of its own, whose file holds its bytes under its own path, and which its
    deleted-mail row names, as for one message."""
    bodies = BodyCache(tmp_path / "bodies")
    for uid in (1, 2, 3):
        bodies.put(ACCOUNT, "INBOX", 1700000001, uid, note(uid))

    done = plain_delete(
        writer, cache, vault, vault_db, copies(cache, (1, 2, 3)), TRASH, bodies=bodies
    )

    assert len(done.kept) == 3
    for uid, row in zip((1, 2, 3), deleted_rows(vault_db), strict=True):
        assert row[2] == uid
        entry = vault_bin.entry(vault_db, row[8])
        assert entry is not None and entry.state == vault_bin.HELD
        assert entry.reason is vault_bin.Reason.DELETED
        assert entry.sha256 == hashlib.sha256(note(uid)).hexdigest()
        assert entry.path == f"{MAILDIR}/{ACCOUNT}/INBOX/cur/1700000001-{uid}:2,.eml"
        assert entry.note == {
            "account": ACCOUNT,
            "folder": "INBOX",
            "uidvalidity": 1700000001,
            "uid": uid,
            "flags": [],
        }
        assert (vault.root / entry.location).read_bytes() == note(uid)
    assert sorted(done.kept) == sorted(row[8] for row in deleted_rows(vault_db))
    assert vault_bin.check(vault, vault_db).problems == 0


#: How many messages the check of a large delete's commits and flushes deletes: #14's batch.
DELETED = 200


def test_a_plain_delete_of_200_messages_commits_and_flushes_far_fewer_times_than_messages(
    tmp_path: Path, vault: Vault, vault_db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain delete of :data:`DELETED` messages cached but never archived keeps a copy of each
    with far fewer of vault.db's commits, and full flushes, than one set a message (#339): its
    one batch's two commits, which record every entry and hold them, and the deleted-mail rows'
    one; and the batch's two full flushes, which put every copy on the disk. Before #339 each
    copy took two commits and ten full flushes, its record's two included (#130): 401 commits
    and 2,000 full flushes for this delete."""
    server = FakeImapServer()
    server.add_folder("Trash", special_use="\\Trash")
    bodies = BodyCache(tmp_path / "bodies")
    for uid in range(1, DELETED + 1):
        server.add_message("INBOX", note(uid), internal_date=WHEN)
        bodies.put(ACCOUNT, "INBOX", 1700000001, uid, note(uid))
    commits, full = itertools.count(), itertools.count()
    flushing = vault_bin.full_fsync

    def counted(descriptor: int) -> None:
        next(full)
        flushing(descriptor)

    def traced(statement: str) -> None:
        if statement.strip().upper() == "COMMIT":
            next(commits)

    with closing(connect(tmp_path / "c.db", CACHE)) as cache:
        sync(server, cache)
        with attach_vault(cache, vault), server.connect_writable() as writer:
            chosen = copies(cache, tuple(range(1, DELETED + 1)))
            with monkeypatch.context() as patch:
                patch.setattr(vault_bin, "full_fsync", counted)
                patch.setattr(vault_module, "full_fsync", counted)  # fsync_directory()'s.
                vault_db.set_trace_callback(traced)
                done = plain_delete(writer, cache, vault, vault_db, chosen, TRASH, bodies=bodies)
                vault_db.set_trace_callback(None)

    assert len(done.kept) == DELETED and len(deleted_rows(vault_db)) == DELETED
    assert (next(commits), next(full)) == (3, 2)


def test_a_copy_that_reads_back_other_bytes_or_cant_be_written_is_left_out_alone(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Of three messages cached but never archived, one whose copy reads back other bytes and one
    whose copy the disk fills up under are left out alone (#339): each is logged, leaves nothing
    in the bin, and costs the third its copy no more than the delete its rows. All three go to
    Trash, and each has its deleted-mail row, as before; the third's alone names a bin entry
    (D9, invariant 1: a plain delete needs no copy)."""
    bodies = BodyCache(tmp_path / "bodies")
    for uid in (1, 2, 3):
        bodies.put(ACCOUNT, "INBOX", 1700000001, uid, note(uid))
    hashed, written = vault_bin.sha256_file, vault_bin._write_copy

    def hashing(path: Path, **options: int) -> str | None:
        return "0" * 64 if path.name == "1700000001-1:2,.eml" else hashed(path, **options)

    def filling(target: Path, data: bytes) -> None:
        if data != note(2):
            return written(target, data)
        target.write_bytes(data[:10])  # Part of it, then the disk is full.
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "sha256_file", hashing)
        patch.setattr(vault_bin, "_write_copy", filling)
        done = plain_delete(
            writer, cache, vault, vault_db, copies(cache, (1, 2, 3)), TRASH, bodies=bodies
        )

    (kept,) = vault_bin.entries(vault_db)
    assert done.kept == (kept.id,) and (vault.root / kept.location).read_bytes() == note(3)
    assert [(row[2], row[8]) for row in deleted_rows(vault_db)] == [
        (1, None),
        (2, None),
        (3, kept.id),
    ]
    with server.connect() as reader:
        reader.examine("Trash")
        assert reader.search_all_uids() == [1, 2, 3]
    assert [path.name for path in (vault.root / BIN).iterdir()] == [str(kept.id)]
    assert vault_bin.check(vault, vault_db).problems == 0
    left_out = [each for each in caplog.messages if "couldn't keep a copy of deleted mail" in each]
    assert len(left_out) == 2


@pytest.mark.parametrize(
    ("limit", "value", "batches"),
    [("KEEP_BATCH", 2, [2, 1]), ("KEEP_BATCH_BYTES", 1, [1, 1, 1])],
    ids=["by-count", "by-bytes"],
)
def test_a_plain_delete_keeps_its_copies_in_batches_of_a_bounded_size(
    limit: str,
    value: int,
    batches: list[int],
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delete's copies go to the vault bin in batches of at most KEEP_BATCH messages and
    KEEP_BATCH_BYTES (#339), so a crash leaves no more than one batch for the next recovery,
    and no more than a batch of bytes is held in memory at once: a message larger than the
    limit goes alone. Each batch is kept whole all the same."""
    bodies = BodyCache(tmp_path / "bodies")
    for uid in (1, 2, 3):
        bodies.put(ACCOUNT, "INBOX", 1700000001, uid, note(uid))
    sizes: list[int] = []
    putting = vault_bin.put_copies

    def put(
        vault: Vault, vault_db: sqlite3.Connection, batch: list[vault_bin.Copy], **options: object
    ) -> list[vault_bin.Entry | Exception]:
        sizes.append(len(batch))
        return putting(vault, vault_db, batch, **options)

    with monkeypatch.context() as patch:
        patch.setattr(writes, limit, value)
        patch.setattr(vault_bin, "put_copies", put)
        done = plain_delete(
            writer, cache, vault, vault_db, copies(cache, (1, 2, 3)), TRASH, bodies=bodies
        )

    assert sizes == batches
    assert [row[8] for row in deleted_rows(vault_db)] == list(done.kept)
    assert len(vault_bin.entries(vault_db)) == 3


def test_a_plain_delete_of_archived_mail_keeps_no_copy(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
    tmp_path: Path,
) -> None:
    """The vault file is the copy, so the bin gets none, and no vault file is touched."""
    archive(server, cache, vault, vault_db)
    before = files(vault)
    bodies = BodyCache(tmp_path / "bodies")
    bodies.put(ACCOUNT, "INBOX", 1700000001, 1, note(1))
    done = plain_delete(writer, cache, vault, vault_db, copies(cache), TRASH, bodies=bodies)
    assert done.kept == ()
    assert done.in_vault == 1
    assert deleted_rows(vault_db)[0][7] == 1  # in_vault
    assert files(vault) == before
    assert doctor(vault, vault_db).problems == 0


def test_a_plain_delete_without_cached_bytes_still_happens(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
    tmp_path: Path,
) -> None:
    """Nothing to copy doesn't stop the delete: it is the user's own choice (D9)."""
    done = plain_delete(
        writer, cache, vault, vault_db, copies(cache), TRASH, bodies=BodyCache(tmp_path / "b")
    )
    assert done.kept == ()
    assert len(deleted_rows(vault_db)) == 1


def test_a_delete_writes_down_only_what_really_moved(
    tmp_path: Path, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """On a server without MOVE, a message the ``UID COPY`` didn't name is left where it was,
    nothing says it was deleted, and the delete can't be undone (D9, invariant 1)."""
    server = FakeImapServer(without={"MOVE"})
    server.add_folder("Trash", special_use="\\Trash")
    for number in (1, 2):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    with closing(connect(tmp_path / "c.db", CACHE)) as cache:
        sync(server, cache)
        # Another client takes UID 2 away, which this cache hasn't heard about yet.
        server.expunge("INBOX", [2])
        with attach_vault(cache, vault), server.connect_writable() as writer:
            chosen = copies(cache, (1, 2))
            done = plain_delete(writer, cache, vault, vault_db, chosen, TRASH)
        assert done.uids == (1,)
        assert len(done.rows) == 1
        assert [row[2] for row in deleted_rows(vault_db)] == [1]  # UID 1 alone.
        assert not done.undo.undoable
        present = dict(
            cache.execute(
                "SELECT s.uid, s.present FROM server_messages s "
                "JOIN folders f ON f.id = s.folder_id WHERE f.name = 'INBOX'"
            ).fetchall()
        )
        assert present == {1: 0, 2: 1}  # UID 2 still reads as the server's.


# --- What a write leaves the cache saying -------------------------------------------------------


def test_a_move_leaves_the_mail_reading_as_the_servers(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
) -> None:
    """Taking the row out of the folder it left is not enough: every way state looks for a
    vault copy on the server needs a present row, so the copy would read as only copy while
    the mail is sitting in another folder. The row the move writes where the mail went says
    where it is, and the dirty mark stops "only copy" until the next complete sweep anyway
    (D9, invariant 3)."""
    archive(server, cache, vault, vault_db)
    assert sweep(cache) == (1, 0)  # A complete sweep stands, so only copy is sayable at all.
    assert vault_states(cache, (1, 2)) == {
        1: MessageState(Place.IN_VAULT),
        2: MessageState(Place.IN_VAULT),
    }
    done = move_messages(writer, cache, copies(cache), ARCHIVE)
    assert done.new_uids == {1: 1}
    assert vault_states(cache, (1, 2)) == {
        1: MessageState(Place.IN_VAULT),
        2: MessageState(Place.IN_VAULT),
    }
    assert present_uids(cache, "INBOX") == [2, 3]
    assert present_uids(cache, "Archive") == [1]  # Listed where it went, at its new UID.
    assert sweep(cache) == (1, 1)


def test_a_plain_delete_leaves_the_mail_reading_as_a_server_copy_in_trash(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
) -> None:
    """Mail in the server's Trash still counts as on the server, so its row says "server copy
    in Trash" and not "only copy" (D9, invariant 3; D10). The Trash UID from COPYUID is what
    says so, so the row says it at once rather than after the next sync."""
    archive(server, cache, vault, vault_db)
    done = plain_delete(writer, cache, vault, vault_db, copies(cache), TRASH)
    assert done.uids == (1,)
    assert vault_states(cache, (1, 2)) == {
        1: MessageState(Place.IN_VAULT, Detail.SERVER_COPY_IN_TRASH),
        2: MessageState(Place.IN_VAULT),
    }
    assert present_uids(cache, "INBOX") == [2, 3]
    assert present_uids(cache, "Trash") == [1]
    assert sweep(cache) == (1, 1)


def test_a_write_to_a_retired_uid_is_refused_rather_than_written_down(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
) -> None:
    """Another client has taken the message away since the sync, so the UID MOVE names nothing
    and the server answers OK with no COPYUID. Nothing is claimed on that: the delete is
    refused, the deleted-mail bin gets no row, Trash gets no mail, and the row stays in the
    list for the next sync to settle."""
    server.expunge("INBOX", [1])
    with pytest.raises(WriteRefused, match="moved nothing"):
        plain_delete(writer, cache, vault, vault_db, copies(cache), TRASH)
    assert deleted_rows(vault_db) == []
    assert present_uids(cache, "INBOX") == [1, 2, 3]
    assert present_uids(cache, "Trash") == []
    assert sweep(cache) == (1, 0)  # Nothing moved, so nothing dirtied the sweep.
    with server.connect() as reader:
        reader.examine("Trash")
        assert reader.search_all_uids() == []


def test_a_move_to_a_retired_uid_is_refused(
    cache: sqlite3.Connection, server: FakeImapServer, writer: FakeWritableImapSession
) -> None:
    """The same for a plain move: MoveResult.uids is the UIDs asked for, so only COPYUID can
    say the message was really there."""
    server.expunge("INBOX", [1])
    with pytest.raises(WriteRefused, match="moved nothing"):
        move_messages(writer, cache, copies(cache), ARCHIVE)
    assert present_uids(cache, "INBOX") == [1, 2, 3]
    assert present_uids(cache, "Archive") == []


# --- A sweep a write overlaps (#265) ------------------------------------------------------------


def overlapped_sweep(
    server: FakeImapServer,
    cache: sqlite3.Connection,
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
    write: Callable[[sqlite3.Connection], object],
) -> AccountResult:
    """Sweep the account while a write is made on a connection of its own to ``cache.db``, as
    the TUI makes its writes while its live sweeps run, or while the CLI syncs in another
    process.

    The write comes just after the sweep's last round has read the STATUS of Trash, the last
    folder it sweeps, and so of INBOX and Archive before it: the round sees nothing move, and
    the sweep completes after the write is written down.

    Args:
        server: The server, whose folders are INBOX, Archive and Trash, in that order.
        cache: The header cache the sweep writes.
        path: ``cache.db``'s path, for the write's own connection.
        monkeypatch: To hook the sweep's STATUS.
        write: The write, given its own connection to ``cache.db``.

    Returns:
        What the sweep did.
    """
    written: list[object] = []
    with closing(connect(path, CACHE)) as writing, server.connect() as reader:
        real = reader.status

        def status(name: str) -> FolderStatus:
            found = real(name)
            if name == "Trash" and not written:
                written.append(write(writing))
            return found

        monkeypatch.setattr(reader, "status", status)
        result = sync_account(reader, cache, ACCOUNT)
    assert written
    return result


#: A folder the server gains after the sweep's LIST, so the cache doesn't list it.
RECEIPTS = MoveFolder("Receipts")

#: A move that leaves its message no present row, so that only the dirty mark keeps its vault
#: copy from reading as only copy: without UIDPLUS no COPYUID is owed, so no row is written
#: where the mail went; and into a folder the cache doesn't list there is none to write one in,
#: though the server named the UID the mail got there.
NO_ROW_WHERE_IT_WENT = pytest.mark.parametrize(
    ("server", "target"),
    [({"UIDPLUS"}, ARCHIVE), ((), RECEIPTS)],
    ids=["without UIDPLUS", "into a folder the cache doesn't list"],
    indirect=["server"],
)


@NO_ROW_WHERE_IT_WENT
def test_a_sweep_a_move_overlaps_keeps_its_mark_for_a_sweep_begun_after_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
    target: MoveFolder,
) -> None:
    """A move made while a sweep runs, once its last round has read the STATUS of the folders
    the mail leaves and goes to, leaves the message with no present row, and the round sees
    nothing move. The sweep completes, but it began before the move, so it keeps the dirty
    mark the move set: the vault copy reads as server copy unknown, never only copy, and
    nothing is recorded gone (D9, invariant 3). Before #265 it cleared the mark, and the copy
    read as only copy, and was recorded gone, while the server had the mail. The next sweep
    began after the move: it finds the mail where it went, and clears the mark."""
    archive(server, cache, vault, vault_db)
    moving = copies(cache)

    def move(writing: sqlite3.Connection) -> object:
        if target is RECEIPTS:
            server.add_folder(RECEIPTS.name)  # After the sweep's LIST.
        return move_messages(writer, writing, moving, target)

    assert overlapped_sweep(server, cache, tmp_path / "cache.db", monkeypatch, move).swept
    assert present_uids(cache, "INBOX") == [2, 3]
    assert sweep(cache) == (1, 1)  # Begun before the move, the sweep kept the move's mark.
    assert vault_states(cache, (1, 2, 3)) == {
        1: MessageState(Place.IN_VAULT, Detail.SERVER_COPY_UNKNOWN),
        2: MessageState(Place.IN_VAULT),
        3: MessageState(Place.IN_VAULT),
    }
    assert record_server_gone(cache, vault_db, ACCOUNT) == ServerGone()
    sync(server, cache)
    assert sweep(cache) == (1, 0)
    assert present_uids(cache, target.name) == [1]
    assert vault_states(cache, (1, 2, 3)) == {
        uid: MessageState(Place.IN_VAULT) for uid in (1, 2, 3)
    }
    assert record_server_gone(cache, vault_db, ACCOUNT) == ServerGone()


# --- Undo ---------------------------------------------------------------------------------------


def test_undo_reverses_a_flag_change(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
) -> None:
    """The flag goes back on the server, in the cache and in the file's name."""
    archive(server, cache, vault, vault_db)
    before = files(vault)
    done = change_flags(
        writer, cache, copies(cache), add={"\\Seen"}, vault=vault, vault_db=vault_db
    )
    said = undo(writer, cache, done.undo, vault=vault, vault_db=vault_db)
    assert "unread" in said
    assert flags_in_cache(cache, 1) == frozenset()
    with server.connect() as reader:
        reader.examine("INBOX")
        assert reader.fetch_flags([1])[0].flags == frozenset()
    assert files(vault) == before


def test_undo_reverses_a_move(
    cache: sqlite3.Connection, server: FakeImapServer, writer: FakeWritableImapSession
) -> None:
    """The mail goes back to the folder it was moved out of, by its COPYUID."""
    done = move_messages(writer, cache, copies(cache), ARCHIVE)
    said = undo(writer, cache, done.undo)
    assert "back to INBOX" in said
    with server.connect() as reader:
        reader.examine("Archive")
        assert reader.search_all_uids() == []
        reader.examine("INBOX")
        assert len(reader.search_all_uids()) == 3


def test_undo_reverses_a_delete_and_marks_the_record(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
) -> None:
    """Deleted mail comes back from Trash by its COPYUID, and the record says it was undone."""
    done = plain_delete(writer, cache, vault, vault_db, copies(cache), TRASH)
    undo(writer, cache, done.undo, vault=vault, vault_db=vault_db)
    assert deleted_rows(vault_db)[0][9] is not None  # undone_at
    with server.connect() as reader:
        reader.examine("Trash")
        assert reader.search_all_uids() == []
        reader.examine("INBOX")
        assert len(reader.search_all_uids()) == 3


def test_undo_is_refused_when_the_mail_isnt_in_trash_any_more(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
) -> None:
    """Trash was emptied in webmail between the ``#`` and the ``u``, so the move back names no
    message. A UID MOVE like that is a tagged OK with no COPYUID, so the reply alone would read
    as success: the user would be told the mail is back, the row would return to the list under
    a UID that names nothing, and the record of the delete -- its only trace -- would be marked
    undone. Instead the undo says so and leaves all three alone."""
    done = plain_delete(writer, cache, vault, vault_db, copies(cache), TRASH)
    (reversal,) = done.undo.reversals
    server.expunge("Trash", [reversal.uid])
    with pytest.raises(WriteRefused, match="moved nothing"):
        undo(writer, cache, done.undo, vault=vault, vault_db=vault_db)
    assert deleted_rows(vault_db)[0][9] is None  # undone_at: the record still stands.
    assert present_uids(cache, "INBOX") == [2, 3]
    with server.connect() as reader:
        reader.examine("INBOX")
        assert reader.search_all_uids() == [2, 3]


def test_undo_gives_the_row_the_uid_the_server_gave_it_back(
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
) -> None:
    """Mail put back out of Trash gets a new UID where it returns, so the row takes it from the
    undo's own COPYUID; listing the row under the UID it had before would point the next write
    on it at a UID that names nothing. The row the delete wrote in Trash goes out of that
    folder's list in the same step, and the vault copy reads as the server's again."""
    archive(server, cache, vault, vault_db)
    done = plain_delete(writer, cache, vault, vault_db, copies(cache), TRASH)
    assert present_uids(cache, "Trash") == [1]
    undo(writer, cache, done.undo, vault=vault, vault_db=vault_db)
    with server.connect() as reader:
        reader.examine("INBOX")
        assert reader.search_all_uids() == [2, 3, 4]
    assert present_uids(cache, "INBOX") == [2, 3, 4]
    assert present_uids(cache, "Trash") == []
    # Matched by identity, which the move didn't change: no longer in Trash, and not only copy.
    assert vault_states(cache, (1,)) == {1: MessageState(Place.IN_VAULT)}


def test_an_undo_the_server_names_no_uid_for_marks_the_account_dirty(
    monkeypatch: pytest.MonkeyPatch,
    cache: sqlite3.Connection,
    server: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    writer: FakeWritableImapSession,
) -> None:
    """Undo moves mail back, and lists its row again under the UID its own COPYUID names. A
    server that no longer offers UIDPLUS, as one whose configuration changed since the move,
    names none: the row the move wrote where the mail went leaves that folder's list, and the
    one it had stays out of its own rather than be listed under a UID that names nothing, so
    the message has no present row. So the undo marks the account dirty, as the move did
    (#265): until a sweep begun after it finds the mail, its vault copy reads as server copy
    unknown, never only copy, and nothing is recorded gone (D9, invariant 3)."""
    archive(server, cache, vault, vault_db)
    done = move_messages(writer, cache, copies(cache), ARCHIVE)
    sync(server, cache)  # Begun after the move, so it clears the move's mark.
    assert sweep(cache) == (1, 0)
    monkeypatch.setattr(server, "_capabilities", server.capabilities - {"UIDPLUS"})
    assert undo(writer, cache, done.undo) == "Moved it back to INBOX."
    assert present_uids(cache, "INBOX") == [2, 3]
    assert present_uids(cache, "Archive") == []
    assert sweep(cache) == (1, 1)
    assert vault_states(cache, (1,)) == {
        1: MessageState(Place.IN_VAULT, Detail.SERVER_COPY_UNKNOWN)
    }
    assert record_server_gone(cache, vault_db, ACCOUNT) == ServerGone()
    sync(server, cache)
    assert sweep(cache) == (1, 0)
    assert present_uids(cache, "INBOX") == [2, 3, 4]
    assert vault_states(cache, (1,)) == {1: MessageState(Place.IN_VAULT)}


def test_undo_refuses_a_renumbered_folder(
    cache: sqlite3.Connection, server: FakeImapServer, writer: FakeWritableImapSession
) -> None:
    """A folder the server renumbered since the write makes the UID another message's."""
    done = move_messages(writer, cache, copies(cache), ARCHIVE)
    server.reset_uidvalidity("Archive")
    with server.connect_writable() as fresh:
        with pytest.raises(WriteRefused, match="renumbered"):
            undo(fresh, cache, done.undo)


def test_undo_refuses_what_it_cant_put_back(
    cache: sqlite3.Connection, writer: FakeWritableImapSession
) -> None:
    """A move the server gave no COPYUID for can't be undone, and says why."""
    server = FakeImapServer(without={"UIDPLUS"})
    server.add_folder("Archive", special_use="\\Archive")
    done = move_messages(writer, cache, copies(cache), ARCHIVE)
    broken = type(done.undo)(
        kind="move", account=ACCOUNT, words="Moved it", undo_words="back", reversals=()
    )
    with pytest.raises(WriteRefused, match="nothing to undo"):
        undo(writer, cache, broken)


def test_the_undo_stack_keeps_the_newest(cache: sqlite3.Connection) -> None:
    """It is a stack with a limit: pushing past it drops the oldest."""
    stack = UndoStack(limit=2)
    assert stack.last is None
    assert stack.pop() is None
    for number in range(3):
        stack.push(
            type(
                "Step",
                (),
                {},
            )
            if False
            else _step(f"{number}")
        )
    assert len(stack) == 2
    assert stack.last is not None
    assert stack.last.words == "2"
    stack.clear()
    assert len(stack) == 0
    with pytest.raises(ValueError, match="at least one write"):
        UndoStack(limit=0)


def test_a_write_pushed_beneath_the_newest_is_undone_after_them() -> None:
    """A write pushed beneath the newest steps, as the TUI's read mark that a change of the
    user's to its message kept from starting goes under that change (#407), comes off after
    them; beneath more steps than the stack holds is its bottom; and the limit still drops the
    oldest."""
    stack = UndoStack(limit=3)
    stack.push(_step("star"))
    stack.push(_step("read mark"), beneath=1)
    assert [stack.pop().words, stack.pop().words] == ["star", "read mark"]  # type: ignore[union-attr]
    stack.push(_step("first"))
    stack.push(_step("bottom"), beneath=5)
    stack.push(_step("top"))
    stack.push(_step("newest"), beneath=0)
    assert len(stack) == 3
    assert [stack.pop().words for _ in range(3)] == ["newest", "top", "first"]  # type: ignore[union-attr]


def _step(words: str):
    """One write for the stack's own tests."""
    from mail_archive.core.writes import Reversal, Undoable

    return Undoable(
        kind="flags",
        account=ACCOUNT,
        words=words,
        undo_words=words,
        reversals=(Reversal(account=ACCOUNT, folder="INBOX", uidvalidity=1, uid=1),),
    )


# --- APPEND -------------------------------------------------------------------------------------


def test_append_adds_a_message_and_reports_its_uid(writer: FakeWritableImapSession) -> None:
    """What the outbox, drafts and restore need: the bytes as they are, and the new UID."""
    result = append_message(writer, "Archive", PLAIN, flags=["\\Seen"], internal_date=WHEN)
    assert result.uid is not None
    with writer._server.connect() as reader:
        reader.examine("Archive")
        assert reader.fetch_messages([result.uid])[0].data == PLAIN
        assert reader.fetch_flags([result.uid])[0].flags == {"\\Seen"}


def test_append_to_a_folder_that_isnt_there_is_refused(
    writer: FakeWritableImapSession,
) -> None:
    """A folder the server doesn't have gives a reason, not a traceback."""
    with pytest.raises(WriteRefused, match="refused to add"):
        append_message(writer, "No/Such", PLAIN, internal_date=WHEN)
