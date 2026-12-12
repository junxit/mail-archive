"""Archive & delete against the fake server (#14): archive, verify on the disk, then delete.

The fault injection is ``test_archive_delete_faults.py``'s; these pin each rule down on its own:
the commands each mode sends, a renumbered folder, a server that can't delete, a copy that
fails its check, mail removed from the vault, state after the job, a cancel, and Gmail.
"""

import hashlib
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mail_archive.core import bin as vault_bin
from mail_archive.core import jobs as jobs_module
from mail_archive.core.clearing import (
    NO_TRASH,
    Remover,
    deletes_by,
    no_trash,
    trash_folder,
    why_no_delete,
)
from mail_archive.core.db import CACHE, connect
from mail_archive.core.imap import (
    NO_UID_EXPUNGE,
    NO_UIDPLUS,
    ImapCommandError,
    ImapConnectionError,
)
from mail_archive.core.jobs import (
    ARCHIVE_DELETE,
    EXPUNGE,
    HASH,
    REFETCH,
    TRASH,
    ArchiveProgress,
    DeleteResult,
    ItemState,
    JobState,
    cancel_job,
    job_summaries,
    load_job,
    plan_archive_delete,
    resume_job,
    run_archive,
    run_archive_delete,
    start_archive,
    start_archive_delete,
)
from mail_archive.core.models import RawMessage
from mail_archive.core.state import (
    Detail,
    MessageState,
    Place,
    attach_vault,
    record_server_gone,
    vault_row_states,
)
from mail_archive.core.vault import DB_FILE, MAILDIR, Vault, doctor, open_vault, rebuild_index
from mail_archive.demo.fake_server import FakeImapServer, FakeImapSession
from tests.archiving import ACCOUNT, archive, sync
from tests.messages import note

WHEN = datetime(2026, 9, 24, 7, 30, tzinfo=UTC)

#: What a writable session may send for archive & delete, and nothing else (D9, invariant 2).
WRITES = {"SELECT", "UID SEARCH", "UID MOVE", "UID COPY", "UID STORE", "UID EXPUNGE", "LOGOUT"}

#: Where the account points, as the config file says: a job records it, and runs only there.
HOST = "imap.example.com"
PORT = 993
USERNAME = "me@example.com"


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


def plain_server(messages: int = 3, *, without: frozenset[str] = frozenset()) -> FakeImapServer:
    """A plain server: notes in INBOX, and a Trash folder."""
    server = FakeImapServer(without=without)
    server.add_folder("Trash", special_use="\\Trash")
    for number in range(messages):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    return server


def clear(
    server: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    *,
    mode: str = TRASH,
    verify: str = HASH,
    folder: str = "INBOX",
    cancel: threading.Event | None = None,
    progress: object = None,
    **select: object,
) -> DeleteResult | None:
    """Plan an archive & delete from the cache and run it, as the command line does."""
    trash = trash_folder(cache, ACCOUNT) if mode == TRASH else None
    plan = start_archive_delete(
        vault,
        vault_db,
        cache,
        ACCOUNT,
        host=HOST,
        port=PORT,
        username=USERNAME,
        folder=folder,
        verify=verify,
        server_delete=mode,
        trash=trash,
        **select,  # type: ignore[arg-type]
    )
    if plan.job is None:
        return None
    with server.connect() as session, server.connect_writable() as writer:
        remover = Remover(writer, cache, ACCOUNT, server_delete=mode, trash=trash)
        return run_archive_delete(
            session,
            vault,
            vault_db,
            plan,
            remover,
            cancel=cancel,
            progress=progress,  # type: ignore[arg-type]
        )


def contents(server: FakeImapServer, folder: str) -> dict[int, bytes]:
    """Every message of a folder, by UID."""
    with server.connect() as session:
        session.examine(folder)
        return {raw.uid: raw.data for raw in session.fetch_messages(session.search_all_uids())}


def written_by_writers(server: FakeImapServer) -> list[str]:
    """The commands the writable sessions sent, oldest first."""
    writers = {call.session for call in server.calls if call.method == "select"}
    return [call.command for call in server.calls if call.session in writers and call.command]


def digests(vault: Vault) -> set[str]:
    """The sha256 of every vault file, as it is on the disk."""
    return {
        hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (vault.root / MAILDIR).rglob("*")
        if path.is_file() and path.parent.name == "cur"
    }


def item_states(vault_db: sqlite3.Connection) -> list[tuple[int, str]]:
    """Each archive & delete item's UID and state."""
    return vault_db.execute(
        "SELECT i.uid, i.state FROM job_items i JOIN jobs j ON j.id = i.job_id "
        "WHERE j.kind = ? ORDER BY i.uid",
        (ARCHIVE_DELETE,),
    ).fetchall()


def vault_states(cache: sqlite3.Connection, vault: Vault) -> list[MessageState]:
    """Where state says each vault copy lives, in the order of its rows."""
    with attach_vault(cache, vault):
        ids = [row for (row,) in cache.execute("SELECT id FROM vault.messages ORDER BY id")]
        found = vault_row_states(cache, ids)
        return [found[row] for row in ids]


def test_trash_mode_archives_verifies_then_moves_each_message_to_trash(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Mail not in the vault is archived, mail already there is checked, and all of it goes to
    Trash by one UID MOVE, confirmed by UID SEARCH: never a STORE or an EXPUNGE."""
    server = plain_server(3)
    originals = contents(server, "INBOX")
    sync(server, cache)
    archive(server, cache, vault, vault_db, select={"ids": [1]})  # Row 1 is UID 1's.
    server.calls.clear()

    result = clear(server, cache, vault, vault_db)

    assert result is not None
    assert (result.archived, result.already, result.deleted, result.failed) == (2, 1, 3, 0)
    assert result.state is JobState.DONE
    assert contents(server, "INBOX") == {}
    assert sorted(contents(server, "Trash").values()) == sorted(originals.values())
    assert {hashlib.sha256(raw).hexdigest() for raw in originals.values()} <= digests(vault)
    sent = written_by_writers(server)
    assert sent == ["SELECT", "UID SEARCH", "UID MOVE", "UID SEARCH", "LOGOUT"]
    assert item_states(vault_db) == [(1, "done"), (2, "done"), (3, "done")]


def test_expunge_mode_stores_deleted_then_uid_expunges_only_those_uids(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """``UID STORE +FLAGS.SILENT (\\Deleted)`` then ``UID EXPUNGE`` of the job's UIDs alone: a
    message another client flagged ``\\Deleted`` stays, and Trash gets nothing."""
    server = plain_server(2)
    other = server.add_message(
        "INBOX", note(9), flags={"\\Deleted"}, internal_date=WHEN + timedelta(days=30)
    )
    sync(server, cache)

    result = clear(server, cache, vault, vault_db, mode=EXPUNGE, before=WHEN + timedelta(days=1))

    assert result is not None and result.deleted == 2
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
    gone = vault_db.execute("SELECT count(*) FROM messages WHERE server_gone_at IS NOT NULL")
    assert gone.fetchone() == (2,)


def test_no_plain_expunge_is_sent_in_any_mode(tmp_path: Path) -> None:
    """Trash mode with MOVE, trash mode by the copy fallback without it, and expunge mode: every
    command a writable session sends is one of the UID-scoped few, and EXPUNGE comes only as
    ``UID EXPUNGE`` (D9, invariant 2). The real adapter's wire is checked against Dovecot."""
    for mode, without in ((TRASH, frozenset()), (TRASH, {"MOVE"}), (EXPUNGE, frozenset())):
        root = tmp_path / f"{mode}-{len(without)}"
        root.mkdir()
        with closing(connect(root / "cache.db", CACHE)) as cache:
            server = plain_server(2, without=frozenset(without))
            sync(server, cache)
            vault = open_vault(root / "vault", create=True)
            with closing(vault.open_db()) as vault_db:
                assert clear(server, cache, vault, vault_db, mode=mode) is not None
            sent = written_by_writers(server)
            assert set(sent) <= WRITES, sent
            assert contents(server, "INBOX") == {}


@pytest.mark.parametrize(
    ("mode", "refused", "flagged"), [(EXPUNGE, "UID EXPUNGE", True), (TRASH, "UID MOVE", False)]
)
def test_a_refused_delete_says_when_its_mail_may_be_left_flagged_deleted(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    mode: str,
    refused: str,
    flagged: bool,
) -> None:
    """A UID EXPUNGE refused after its UID STORE leaves the messages in the folder, flagged
    \\Deleted, where another client's expunge could still remove them: their failure says so. A
    refused UID MOVE flags nothing, and says nothing of it."""
    server = plain_server(2)
    sync(server, cache)
    server.fail(refused, error=ImapCommandError)

    result = clear(server, cache, vault, vault_db, mode=mode)

    assert result is not None and (result.deleted, result.failed) == (0, 2)
    assert sorted(contents(server, "INBOX")) == [1, 2]
    with server.connect() as session:
        session.examine("INBOX")
        rows = session.fetch_flags(session.search_all_uids())
    assert all(("\\Deleted" in row.flags) is flagged for row in rows)
    assert all(("flagged \\Deleted" in why) is flagged for _, _, why in result.problems)


def test_a_uidvalidity_change_between_verify_and_delete_deletes_nothing(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The folder renumbered just before the delete step's SELECT: the batch aborts with nothing
    sent past the SELECT, every message stays on the server, and each vault copy stays."""
    server = plain_server(3)
    sync(server, cache)
    server.before("select", lambda: server.reset_uidvalidity("INBOX"))

    result = clear(server, cache, vault, vault_db)

    assert result is not None
    assert (result.deleted, result.failed) == (0, 3)
    assert written_by_writers(server) == ["SELECT", "LOGOUT"]
    assert len(contents(server, "INBOX")) == 3
    assert len(digests(vault)) == 3
    assert all("renumbered" in reason for _, _, reason in result.problems)


def test_without_move_or_uidplus_delete_is_refused_and_archiving_still_works(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Without MOVE and UIDPLUS nothing can be deleted by UID, so the step refuses, saying why,
    with nothing sent; expunge mode needs UIDPLUS alone. Archiving the same server works."""
    bare = plain_server(2, without=frozenset({"MOVE", "UIDPLUS"}))
    assert why_no_delete(bare.capabilities, TRASH) == NO_UIDPLUS
    assert why_no_delete({"MOVE"}, EXPUNGE) == NO_UID_EXPUNGE
    assert why_no_delete(plain_server(0).capabilities, EXPUNGE) is None
    sync(bare, cache)
    with bare.connect_writable() as writer:
        removal = Remover(writer, cache, ACCOUNT, server_delete=TRASH, trash="Trash").remove(
            "INBOX", 1, [1, 2]
        )
    assert removal.refused == NO_UIDPLUS
    assert not any(call.method == "select" for call in bare.calls)  # Nothing was sent.
    assert len(contents(bare, "INBOX")) == 2

    result = archive(bare, cache, vault, vault_db)

    assert result is not None and result.archived == 2


def test_trash_mode_reads_server_copy_in_trash_until_trash_is_emptied_and_swept(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """After the job each copy reads "server copy in Trash" (D9, invariant 3), through a sweep
    too; only once Trash is emptied and a complete sweep runs does it read only copy."""
    server = plain_server(2)
    sync(server, cache)
    clear(server, cache, vault, vault_db)
    in_trash = MessageState(Place.IN_VAULT, Detail.SERVER_COPY_IN_TRASH)

    assert vault_states(cache, vault) == [in_trash, in_trash]
    sync(server, cache)
    with attach_vault(cache, vault):
        record_server_gone(cache, vault_db, ACCOUNT)
    assert vault_states(cache, vault) == [in_trash, in_trash]

    server.expunge("Trash", list(contents(server, "Trash")))
    assert vault_states(cache, vault) == [in_trash, in_trash]  # Not until a sweep finds it.
    sync(server, cache)
    with attach_vault(cache, vault):
        record_server_gone(cache, vault_db, ACCOUNT)
    assert vault_states(cache, vault) == [MessageState(Place.ONLY_COPY)] * 2


def test_expunge_mode_reads_only_copy_at_once(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Expunged and confirmed by UID SEARCH, each copy is only copy at once (D9, invariant 3)."""
    server = plain_server(2)
    sync(server, cache)

    clear(server, cache, vault, vault_db, mode=EXPUNGE)

    assert vault_states(cache, vault) == [MessageState(Place.ONLY_COPY)] * 2


def test_every_directory_down_to_cur_is_flushed_before_the_delete(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The levels a folder's writer found rather than made were never flushed by it (#302), so
    before the server's copy goes, each directory from the vault's down to ``cur/`` is, once."""
    server = plain_server(2)
    sync(server, cache)
    archive(server, cache, vault, vault_db)  # The directories exist: this run finds them.
    events: list[object] = []
    real = jobs_module.fsync_directory
    monkeypatch.setattr(
        jobs_module, "fsync_directory", lambda path: (events.append(path), real(path))
    )
    server.before("move", lambda: events.append("UID MOVE"))

    clear(server, cache, vault, vault_db)

    inbox = vault.root / MAILDIR / ACCOUNT / "INBOX"
    levels = [inbox / "cur", inbox, inbox.parent, vault.root / MAILDIR, vault.root]
    assert events == [*levels, "UID MOVE"]


def test_a_vault_file_changed_on_disk_keeps_its_message_on_the_server(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A copy whose file no longer holds the bytes archived fails its check, and its message
    isn't deleted; the others are."""
    server = plain_server(2)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    (name,) = [
        path
        for path in (vault.root / MAILDIR).rglob("*")
        if path.parent.name == "cur" and "-1:2," in path.name
    ]
    name.write_bytes(name.read_bytes() + b"tampered\r\n")

    result = clear(server, cache, vault, vault_db)

    assert result is not None and (result.deleted, result.failed) == (1, 1)
    assert list(contents(server, "INBOX")) == [1]
    assert item_states(vault_db) == [(1, "failed"), (2, "done")]


def test_refetch_mode_keeps_a_message_the_server_wont_send_again(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """With --verify refetch each message is fetched again and compared; one the server refuses
    to send again isn't deleted."""
    server = plain_server(2)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    # Refused, the fetch of both is split in halves: UID 1's is refused again, UID 2's sent.
    server.fail("UID FETCH", error=ImapCommandError)
    server.fail("UID FETCH", error=ImapCommandError, nth=2)

    result = clear(server, cache, vault, vault_db, verify=REFETCH)

    assert result is not None and (result.deleted, result.failed) == (1, 1)
    assert list(contents(server, "INBOX")) == [1]


def test_mail_removed_from_the_vault_is_never_deleted(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Mail the user removed from the vault gets no copy in the job, so it stays on the server
    (#124; D9, invariant 1), and the plan says so."""
    server = plain_server(2)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    ((row,),) = vault_db.execute("SELECT id FROM messages WHERE uid = 2").fetchall()
    vault_bin.remove(vault, vault_db, row)

    dry = plan_archive_delete(vault_db, cache, ACCOUNT, folder="INBOX", trash="Trash")
    result = clear(server, cache, vault, vault_db)

    assert (dry.pending, dry.removed) == (1, 1)
    assert result is not None and result.deleted == 1
    assert list(contents(server, "INBOX")) == [2]


def test_a_dry_run_counts_by_state_and_journals_nothing(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The dry run counts what isn't in the vault and what is, and the size on the server, from
    the cache and vault.db alone; with no vault at all, everything is server only."""
    server = plain_server(3)
    sync(server, cache)
    archive(server, cache, vault, vault_db, select={"ids": [1]})
    sizes = sum(len(raw) for raw in contents(server, "INBOX").values())
    server.calls.clear()

    plan = plan_archive_delete(vault_db, cache, ACCOUNT, folder="INBOX", trash="Trash")
    nothing = plan_archive_delete(None, cache, ACCOUNT, folder="INBOX", trash="Trash")

    assert (plan.job, plan.pending, plan.server_only, plan.in_vault) == (None, 3, 2, 1)
    assert plan.pending_bytes == sizes
    assert (nothing.server_only, nothing.in_vault) == (3, 0)
    journaled = vault_db.execute("SELECT count(*) FROM jobs WHERE kind = ?", (ARCHIVE_DELETE,))
    assert journaled.fetchone() == (0,)
    assert len(server.calls) == 0  # The server isn't asked anything.


def test_a_cancel_sends_no_delete_and_keeps_what_was_archived(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Set after the first batch, a cancel stops the run before the next: the first batch's
    messages are gone, the rest stay on the server, and the job never runs again."""
    server = plain_server(4)
    sync(server, cache)
    cancel = threading.Event()

    def stop(event: ArchiveProgress) -> None:
        cancel.set()

    trash = trash_folder(cache, ACCOUNT)
    plan = start_archive_delete(
        vault,
        vault_db,
        cache,
        ACCOUNT,
        host=HOST,
        port=PORT,
        username=USERNAME,
        folder="INBOX",
        trash=trash,
    )
    with server.connect() as session, server.connect_writable() as writer:
        remover = Remover(writer, cache, ACCOUNT, server_delete=TRASH, trash=trash)
        result = run_archive_delete(
            session, vault, vault_db, plan, remover, progress=stop, cancel=cancel, batch_size=2
        )

    assert result.state is JobState.CANCELLED
    assert sorted(contents(server, "INBOX")) == [3, 4]
    assert plan.job is not None
    with pytest.raises(ValueError, match="cancelled"):
        resume_job(vault, vault_db, cache, plan.job.id, host=HOST, port=PORT, username=USERNAME)


def test_a_job_resumes_from_its_journal_after_a_lost_connection(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A connection lost at the delete leaves the job active with its items verified; resumed,
    it checks them again and finishes."""
    server = plain_server(2)
    sync(server, cache)
    server.fail("UID MOVE")

    result = clear(server, cache, vault, vault_db)

    assert result is not None and result.error is not None
    assert item_states(vault_db) == [(1, "verified"), (2, "verified")]
    (summary,) = job_summaries(vault_db)
    assert summary.items == {ItemState.VERIFIED.value: 2}
    plan = resume_job(
        vault, vault_db, cache, summary.job.id, host=HOST, port=PORT, username=USERNAME
    )
    with server.connect() as session, server.connect_writable() as writer:
        remover = Remover(writer, cache, ACCOUNT, server_delete=TRASH, trash="Trash")
        again = run_archive_delete(session, vault, vault_db, plan, remover)  # type: ignore[arg-type]
    assert (again.deleted, again.state) == (2, JobState.DONE)
    assert contents(server, "INBOX") == {}
    assert load_job(vault_db, summary.job.id).state is JobState.DONE


def test_an_item_a_dead_run_verified_is_checked_on_the_disk_again_before_its_delete(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A run verified both copies and lost its connection at the delete; one file changed before
    the next run. Verified is no pass for the next run: it reads each file from the disk again,
    so the changed copy's message stays on the server."""
    server = plain_server(2)
    sync(server, cache)
    server.fail("UID MOVE")
    stopped = clear(server, cache, vault, vault_db)
    assert stopped is not None and stopped.error is not None
    assert item_states(vault_db) == [(1, "verified"), (2, "verified")]
    changed = vault_file(vault, 1)
    changed.write_bytes(changed.read_bytes() + b"changed between the runs\r\n")

    (summary,) = job_summaries(vault_db)
    plan = resume_job(
        vault, vault_db, cache, summary.job.id, host=HOST, port=PORT, username=USERNAME
    )
    with server.connect() as session, server.connect_writable() as writer:
        remover = Remover(writer, cache, ACCOUNT, server_delete=TRASH, trash="Trash")
        again = run_archive_delete(session, vault, vault_db, plan, remover)  # type: ignore[arg-type]

    assert (again.deleted, again.failed) == (1, 1)
    assert list(contents(server, "INBOX")) == [1]
    assert item_states(vault_db) == [(1, "failed"), (2, "done")]


def test_on_gmail_deleting_moves_mail_from_all_mail_to_trash(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """On Gmail, deleting is a move from All Mail to Trash, whatever server_delete says (D2)."""
    server = FakeImapServer(gmail=True)
    for number in range(2):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    sync(server, cache)
    all_mail = server.special_folder("\\All")
    assert deletes_by(EXPUNGE, server.capabilities) == TRASH

    result = clear(server, cache, vault, vault_db, folder=all_mail)

    assert result is not None and result.deleted == 2
    assert contents(server, all_mail) == {}
    assert len(contents(server, server.special_folder("\\Trash"))) == 2


def test_trash_mode_needs_a_trash_folder(cache: sqlite3.Connection) -> None:
    """A server that names no Trash folder can't delete to it, and says so; on Gmail without
    advising server_delete = "expunge", which can't apply there (D2)."""
    server = FakeImapServer()
    server.add_message("INBOX", note(1), internal_date=WHEN)
    sync(server, cache)

    assert trash_folder(cache, ACCOUNT) is None
    assert no_trash(server.capabilities) == NO_TRASH
    assert "Trash" in NO_TRASH and "expunge" in NO_TRASH
    gmail = no_trash(FakeImapServer(gmail=True).capabilities)
    assert "Trash" in gmail and "expunge" not in gmail


def test_the_journal_lets_only_a_verified_item_be_deleted(vault_db: sqlite3.Connection) -> None:
    """vault.db's triggers: deleted only from verified, while its vault row still records its
    server_sha256; verified only with a server_sha256, which its vault row records; verified and
    deleted only in an archive & delete job, and never journaled so; an item's job and message
    never change, nor a job's kind (vault migration 0016)."""
    for kind in ("archive", ARCHIVE_DELETE):
        vault_db.execute(
            "INSERT INTO jobs (kind, account, params, created_at, updated_at) "
            "VALUES (?, 'work', '{}', 1, 1)",
            (kind,),
        )
    vault_db.execute(
        "INSERT INTO folders (account, segments, name, path, path_key) "
        """VALUES ('work', '["INBOX"]', 'INBOX', 'INBOX', 'inbox')"""
    )
    vault_db.execute(
        "INSERT INTO messages (account, folder_id, uidvalidity, uid, size, sha256, file_name, "
        "archived_at) VALUES ('work', 1, 1, 1, 10, 'ab', '1-1:2,.eml', 1)"
    )
    vault_db.execute(
        "INSERT INTO job_items (job_id, folder, uidvalidity, uid, size, message) VALUES "
        "(1, 'INBOX', 1, 1, 10, 1), (2, 'INBOX', 1, 1, 10, 1), (2, 'INBOX', 1, 2, 10, 1)"
    )
    for state in ("verified", "deleted"):
        with pytest.raises(sqlite3.IntegrityError, match="journaled before"):
            vault_db.execute(
                "INSERT INTO job_items (job_id, folder, uidvalidity, uid, size, state) "
                "VALUES (2, 'INBOX', 1, 3, 10, ?)",
                (state,),
            )
    with pytest.raises(sqlite3.IntegrityError, match="only an archive & delete job"):
        vault_db.execute(
            "UPDATE job_items SET state = 'verified', server_sha256 = 'ab' WHERE job_id = 1"
        )
    for state in ("pending", "written"):
        vault_db.execute("UPDATE job_items SET state = ? WHERE id = 2", (state,))
        with pytest.raises(sqlite3.IntegrityError, match="only once verified"):
            vault_db.execute("UPDATE job_items SET state = 'deleted' WHERE id = 2")
    for server in (None, "cd"):  # None fetched in its job, or other bytes than the copy's.
        with pytest.raises(sqlite3.IntegrityError, match="bytes the server sent"):
            vault_db.execute(
                "UPDATE job_items SET state = 'verified', server_sha256 = ? WHERE id = 2",
                (server,),
            )
    vault_db.execute("UPDATE job_items SET state = 'verified', server_sha256 = 'ab' WHERE id = 2")
    vault_db.execute("UPDATE job_items SET state = 'deleted' WHERE id = 2")
    for change in (
        "UPDATE job_items SET uidvalidity = 2 WHERE id = 2",
        "UPDATE job_items SET uid = 9 WHERE id = 2",
        "UPDATE job_items SET job_id = 1 WHERE id = 2",
        "UPDATE job_items SET delimiter = '/' WHERE id = 2",
        "UPDATE job_items SET folder = 'Archive' WHERE id = 2",
        "UPDATE job_items SET server_sha256 = 'cd' WHERE id = 2",
    ):
        with pytest.raises(sqlite3.IntegrityError, match="same message"):
            vault_db.execute(change)
    with pytest.raises(sqlite3.IntegrityError, match="keeps its kind"):
        vault_db.execute("UPDATE jobs SET kind = ? WHERE id = 1", (ARCHIVE_DELETE,))

    # Between verified and deleted, a re-pointed or changed vault row stops the delete.
    vault_db.execute(
        "INSERT INTO messages (account, folder_id, uidvalidity, uid, size, sha256, file_name, "
        "archived_at) VALUES ('work', 1, 1, 2, 10, 'cd', '1-2:2,.eml', 1)"
    )
    vault_db.execute("UPDATE job_items SET state = 'written' WHERE id = 3")
    vault_db.execute("UPDATE job_items SET state = 'verified', server_sha256 = 'ab' WHERE id = 3")
    for change, undo in (
        (
            "UPDATE job_items SET message = 2 WHERE id = 3",
            "UPDATE job_items SET message = 1 WHERE id = 3",
        ),
        (
            "UPDATE messages SET sha256 = 'ef' WHERE id = 1",
            "UPDATE messages SET sha256 = 'ab' WHERE id = 1",
        ),
        ("DELETE FROM messages WHERE id = 1", None),
    ):
        vault_db.execute(change)
        with pytest.raises(sqlite3.IntegrityError, match="only once verified, while its vault row"):
            vault_db.execute("UPDATE job_items SET state = 'deleted' WHERE id = 3")
        if undo is not None:
            vault_db.execute(undo)
    assert vault_db.execute("SELECT state FROM job_items WHERE id = 3").fetchone() == ("verified",)


def test_run_refuses_a_writable_session_for_its_archive_steps(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The archive and verify steps take only a read-only session (D9, invariant 7)."""
    server = plain_server(1)
    sync(server, cache)
    plan = start_archive_delete(
        vault,
        vault_db,
        cache,
        ACCOUNT,
        host=HOST,
        port=PORT,
        username=USERNAME,
        folder="INBOX",
        trash="Trash",
    )
    with server.connect_writable() as writer:
        remover = Remover(writer, cache, ACCOUNT, server_delete=TRASH, trash="Trash")
        with pytest.raises(TypeError, match="read-only"):
            run_archive_delete(writer, vault, vault_db, plan, remover)
    assert len(contents(server, "INBOX")) == 1


def test_an_archive_job_resumes_through_resume_job_and_cancels(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """``jobs resume`` plans an archive job again by its selection; ``jobs cancel`` ends one."""
    server = plain_server(2)
    sync(server, cache)
    plan = start_archive(vault, vault_db, cache, ACCOUNT, folder="INBOX")
    assert plan.job is not None

    again = resume_job(vault, vault_db, cache, plan.job.id, host=HOST, port=PORT, username=USERNAME)
    assert again.job is not None and again.job.id == plan.job.id
    with server.connect() as session:
        run_archive(session, vault, vault_db, again)  # type: ignore[arg-type]
    assert load_job(vault_db, plan.job.id).state is JobState.DONE

    other = start_archive_delete(
        vault,
        vault_db,
        cache,
        ACCOUNT,
        host=HOST,
        port=PORT,
        username=USERNAME,
        folder="INBOX",
        trash="Trash",
    )
    assert other.job is not None
    assert cancel_job(vault_db, other.job.id).state is JobState.CANCELLED
    with pytest.raises(ValueError, match="already"):
        cancel_job(vault_db, other.job.id)
    report = doctor(vault, vault_db)
    assert (report.missing, report.changed, report.orphans) == ([], [], [])


def vault_file(vault: Vault, uid: int) -> Path:
    """The vault file of INBOX's message with this UID."""
    (path,) = [
        path
        for path in (vault.root / MAILDIR).rglob("*")
        if path.parent.name == "cur" and f"-{uid}:2," in path.name
    ]
    return path


def test_a_copy_rebuild_index_recorded_is_compared_with_the_servers_bytes(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """rebuild-index records each file's own sha256, which was never compared with what the
    server sent. A file that changed before vault.db was rebuilt matches its row, so its message
    is fetched and compared before any delete, and stays on the server (D9, invariant 1)."""
    server = plain_server(2)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    vault_db.close()
    (vault.root / DB_FILE).unlink()
    changed = vault_file(vault, 1)
    data = bytearray(changed.read_bytes())
    data[-3] ^= 0x01  # One bit, as an unclean unmount of an exFAT drive can leave it.
    changed.write_bytes(bytes(data))
    rebuilt = open_vault(vault.root, rebuilding=True)
    with closing(rebuilt.open_db()) as again:
        rebuild_index(rebuilt, again)

        result = clear(server, cache, rebuilt, again)

        assert result is not None and (result.deleted, result.failed) == (1, 1)
        assert item_states(again) == [(1, "failed"), (2, "done")]
    assert list(contents(server, "INBOX")) == [1]


def test_a_file_a_dead_run_left_is_compared_with_the_servers_bytes(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that dies after placing a batch's files, before recording them, leaves files only
    their names tie to their messages. One that changed since is recorded from itself when the
    next run's fetch leaves its message out, but never stands for the server's bytes: its
    message is fetched to compare before any delete, and stays when it can't be."""
    server = plain_server(2)
    sync(server, cache)

    def dies(*args: object) -> None:
        raise ImapConnectionError("lost before the batch's rows were recorded")

    with monkeypatch.context() as patch:
        patch.setattr(jobs_module._ArchiveRun, "_record", dies)
        first = clear(server, cache, vault, vault_db)
    assert first is not None and first.error is not None
    left = vault_file(vault, 1)
    left.write_bytes(left.read_bytes() + b"not what the server sent\r\n")
    real = FakeImapSession.fetch_messages

    def leaves_out_uid_1(self: FakeImapSession, uids: Iterable[int]) -> list[RawMessage]:
        return [raw for raw in real(self, uids) if raw.uid != 1]

    (summary,) = job_summaries(vault_db)
    plan = resume_job(
        vault, vault_db, cache, summary.job.id, host=HOST, port=PORT, username=USERNAME
    )
    with monkeypatch.context() as patch:
        patch.setattr(FakeImapSession, "fetch_messages", leaves_out_uid_1)
        with server.connect() as session, server.connect_writable() as writer:
            remover = Remover(writer, cache, ACCOUNT, server_delete=TRASH, trash="Trash")
            again = run_archive_delete(session, vault, vault_db, plan, remover)  # type: ignore[arg-type]

    assert (again.deleted, again.failed) == (1, 1)
    assert list(contents(server, "INBOX")) == [1]
    assert item_states(vault_db) == [(1, "failed"), (2, "done")]


def test_mail_whose_server_copy_changed_since_it_was_archived_stays_on_the_server(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mail archived earlier, whose server copy has other bytes now, as from a server that
    rebuilds a message's MIME: its vault copy doesn't hold them, so it stays on the server, and
    the failure says so plainly."""
    server = plain_server(2)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    real = FakeImapSession.fetch_messages

    def rebuilt(self: FakeImapSession, uids: Iterable[int]) -> list[RawMessage]:
        sent = []
        for raw in real(self, uids):
            if raw.uid == 1:
                data = raw.data.replace(b"\r\n\r\n", b"\r\nX-Rebuilt: yes\r\n\r\n", 1)
                raw = RawMessage(raw.uid, raw.flags, len(data), data)
            sent.append(raw)
        return sent

    monkeypatch.setattr(FakeImapSession, "fetch_messages", rebuilt)
    result = clear(server, cache, vault, vault_db)

    assert result is not None and (result.deleted, result.failed) == (1, 1)
    assert list(contents(server, "INBOX")) == [1]
    ((_, uid, why),) = result.problems
    assert uid == 1
    assert why.startswith("the server's copy has other bytes than your vault's, as when a server")
    assert why.endswith("so it wasn't deleted: it stays on the server")


def test_mail_removed_from_the_vault_after_its_job_was_journaled_is_never_deleted(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A job journaled, its run stopped before it began (as when the writable session's login
    fails), then a message removed from the vault: the resumed run skips it, writes nothing
    back, and leaves it on the server (#124; D9, invariant 1)."""
    server = plain_server(2)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    plan = start_archive_delete(
        vault,
        vault_db,
        cache,
        ACCOUNT,
        host=HOST,
        port=PORT,
        username=USERNAME,
        folder="INBOX",
        trash="Trash",
    )
    assert plan.job is not None
    ((row,),) = vault_db.execute("SELECT id FROM messages WHERE uid = 1").fetchall()
    vault_bin.remove(vault, vault_db, row)
    kept = digests(vault)

    again = resume_job(vault, vault_db, cache, plan.job.id, host=HOST, port=PORT, username=USERNAME)
    with server.connect() as session, server.connect_writable() as writer:
        remover = Remover(writer, cache, ACCOUNT, server_delete=TRASH, trash="Trash")
        result = run_archive_delete(session, vault, vault_db, again, remover)  # type: ignore[arg-type]

    assert (result.archived, result.deleted, result.skipped) == (0, 1, 1)
    assert list(contents(server, "INBOX")) == [1]
    assert digests(vault) == kept  # Nothing was written back.
    assert item_states(vault_db) == [(1, "skipped"), (2, "done")]
    assert "removed it from your vault" in result.problems[0][2]


def test_mail_of_an_account_pointed_at_another_server_is_compared_with_its_bytes(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """An account pointed at another server, whose INBOX has the same UIDVALIDITY: the vault's
    copies of the first server's mail, under the same UIDs, don't stand for the new server's.
    Each message is compared with the bytes the new server sends, and nothing whose bytes the
    vault doesn't hold is deleted (D9, invariant 1)."""
    first = plain_server(2)
    sync(first, cache)
    archive(first, cache, vault, vault_db)
    other = FakeImapServer()
    other.add_folder("Trash", special_use="\\Trash")
    for number in (7, 8):
        other.add_message("INBOX", note(number), internal_date=WHEN)
    sync(other, cache)

    result = clear(other, cache, vault, vault_db)

    assert result is not None and result.deleted == 0
    assert sorted(contents(other, "INBOX")) == [1, 2]
    assert contents(other, "Trash") == {}


@pytest.mark.parametrize(
    ("host", "port", "username"),
    [
        ("imap.example.net", PORT, USERNAME),
        (HOST, 1993, USERNAME),  # One host, another server: a tunnel or a bridge on localhost.
        (HOST, PORT, "you@example.com"),
    ],
)
def test_a_job_resumes_only_on_the_server_it_was_started_on(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    host: str,
    port: int,
    username: str,
) -> None:
    """A job records the host and port its account pointed to, and the username it logged in
    as. Pointed elsewhere since, the account's job isn't resumed, since its UIDs may name other
    mail there, nor journaled again; the same command starts a job of its own on the new server.
    Once the account points back, the job carries on."""
    server = plain_server(2)
    sync(server, cache)
    server.fail("UID MOVE")
    stopped = clear(server, cache, vault, vault_db)
    assert stopped is not None and stopped.error is not None
    (summary,) = job_summaries(vault_db)
    params = summary.job.params
    assert (params["host"], params["port"], params["username"]) == (HOST, PORT, USERNAME)
    assert item_states(vault_db) == [(1, "verified"), (2, "verified")]

    with pytest.raises(ValueError, match="now logs in as .* nothing was archived or deleted"):
        resume_job(vault, vault_db, cache, summary.job.id, host=host, port=port, username=username)
    other = start_archive_delete(
        vault,
        vault_db,
        cache,
        ACCOUNT,
        host=host,
        port=port,
        username=username,
        folder="INBOX",
        trash="Trash",
    )

    assert other.job is not None and other.job.id != summary.job.id and not other.resumed
    assert load_job(vault_db, summary.job.id).state is JobState.ACTIVE
    assert vault_db.execute(
        "SELECT uid, state FROM job_items WHERE job_id = ? ORDER BY uid", (summary.job.id,)
    ).fetchall() == [(1, "verified"), (2, "verified")]
    assert len(contents(server, "INBOX")) == 2
    plan = resume_job(
        vault, vault_db, cache, summary.job.id, host=HOST.upper(), port=PORT, username=USERNAME
    )
    assert plan.job is not None and plan.job.id == summary.job.id  # A host's case is DNS's.


@pytest.mark.parametrize("left", [ItemState.WRITTEN, ItemState.VERIFIED])
def test_a_resumed_run_deletes_only_what_it_fetched_itself(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    left: ItemState,
) -> None:
    """A run cut off after its archive or verify step; then the same host, port and login reach
    another mailbox, the config unchanged (a tunnel, or a DNS name pointed elsewhere), whose INBOX
    has the same UIDVALIDITY. The digests the first run recorded stand for nothing there: the
    resumed run fetches each message again, and deletes only one whose bytes it fetched and found
    in the vault (D9, invariant 1)."""
    first = plain_server(3)
    sync(first, cache)

    def cut_off(*args: object) -> list[object]:
        raise ImapConnectionError("lost before the check")

    with monkeypatch.context() as patch:
        if left is ItemState.WRITTEN:
            patch.setattr(jobs_module._DeleteRun, "_verify", cut_off)
        else:
            first.fail("UID MOVE")
        stopped = clear(first, cache, vault, vault_db)
    assert stopped is not None and stopped.error is not None
    assert item_states(vault_db) == [(uid, left.value) for uid in (1, 2, 3)]
    other = FakeImapServer()
    other.add_folder("Trash", special_use="\\Trash")
    for number in (7, 1, 9):  # UID 2 holds the bytes of the first server's UID 2.
        other.add_message("INBOX", note(number), internal_date=WHEN)

    (summary,) = job_summaries(vault_db)
    plan = resume_job(
        vault, vault_db, cache, summary.job.id, host=HOST, port=PORT, username=USERNAME
    )
    with other.connect() as session, other.connect_writable() as writer:
        remover = Remover(writer, cache, ACCOUNT, server_delete=TRASH, trash="Trash")
        again = run_archive_delete(session, vault, vault_db, plan, remover)  # type: ignore[arg-type]

    assert sorted(contents(other, "INBOX")) == [1, 3]
    assert (again.deleted, again.failed) == (1, 2)
    assert item_states(vault_db) == [(1, "failed"), (2, "done"), (3, "failed")]
    assert [why for _, _, why in again.problems] == [jobs_module._SENT_OTHER] * 2
