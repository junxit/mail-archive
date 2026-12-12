"""Bulk Delete against the fake server (#15): a plain delete by UID, in the account's mode,
written down in the deleted-mail bin (D9, invariant 1), and journaled before any delete is sent,
as a job of its own kind (invariant 6); and its dry run, which counts what it takes.

What a kill or a lost connection at each step leaves, and what the next run makes of it, is in
``test_plain_delete_faults.py``; here are the steps one by one.
"""

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mail_archive.core import bin as vault_bin
from mail_archive.core.body_cache import BodyCache
from mail_archive.core.clearing import PlainDeleteResult, Remover, run_plain_delete, trash_folder
from mail_archive.core.db import CACHE, connect
from mail_archive.core.imap import ImapCommandError, ImapConnectionError
from mail_archive.core.jobs import (
    EXPUNGE,
    PLAIN_DELETE,
    TRASH,
    JobState,
    PlainDeletePlan,
    job_summary,
    plan_plain_delete,
    resume_job,
    selected_rows,
    start_plain_delete,
    unsettled,
)
from mail_archive.core.state import Place, attach_vault
from mail_archive.core.vault import Vault, open_vault
from mail_archive.demo.fake_server import FakeImapServer, FakeWritableImapSession
from tests.archiving import ACCOUNT, archive, sync
from tests.core.test_archive_delete import contents, vault_states, written_by_writers
from tests.messages import note

WHEN = datetime(2026, 9, 24, 7, 30, tzinfo=UTC)
NOW = datetime(2026, 10, 1, 12, tzinfo=UTC)

#: Where the account points, which the job records.
HOST, PORT, USERNAME = "imap.example.com", 993, "me@example.com"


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


def start(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    *,
    mode: str = TRASH,
    **select: object,
) -> PlainDeletePlan:
    """Journal a plain delete of INBOX's mail the dates select, as its review counted it."""
    rows = selected_rows(cache, ACCOUNT, folder="INBOX", **select)  # type: ignore[arg-type]
    return start_plain_delete(
        vault,
        vault_db,
        cache,
        ACCOUNT,
        rows,
        host=HOST,
        port=PORT,
        username=USERNAME,
        server_delete=mode,
        trash="Trash" if mode == TRASH else None,
        folder="INBOX",
        clock=lambda: NOW,
    )


def run(
    server: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    plan: PlainDeletePlan,
    *,
    bodies: BodyCache | None = None,
) -> PlainDeleteResult:
    """Run a plain delete job on a writable session of its own, as the TUI does."""
    assert plan.server_delete is not None
    with server.connect_writable() as writer, attach_vault(cache, vault):
        remover = Remover(
            writer, cache, ACCOUNT, server_delete=plan.server_delete, trash=plan.trash
        )
        return run_plain_delete(
            remover, cache, vault, vault_db, plan, bodies=bodies, clock=lambda: NOW
        )


def resumed(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection, job: int
) -> PlainDeletePlan:
    """Plan the rest of a plain delete job, as ``mail-archive jobs resume`` does."""
    plan = resume_job(vault, vault_db, cache, job, host=HOST, port=PORT, username=USERNAME)
    assert isinstance(plan, PlainDeletePlan)
    return plan


def deleted_rows(vault_db: sqlite3.Connection) -> list[tuple[object, ...]]:
    """Each deleted-mail row: its folder, UID, Trash folder and UID, and whether in the vault."""
    return vault_db.execute(
        "SELECT folder, uid, trash_folder, trash_uid IS NOT NULL, in_vault FROM deleted_mail "
        "ORDER BY uid"
    ).fetchall()


def cached(tmp_path: Path, server: FakeImapServer) -> BodyCache:
    """The On Demand cache, holding each INBOX message's bytes, as when the reader opened each."""
    bodies = BodyCache(tmp_path / "bodies", limit=2**20)
    with server.connect() as session:
        uidvalidity = session.examine("INBOX").uidvalidity
        for raw in session.fetch_messages(session.search_all_uids()):
            bodies.put(ACCOUNT, "INBOX", uidvalidity, raw.uid, raw.data)
    return bodies


def test_trash_mode_journals_then_moves_the_mail_to_trash_and_writes_each_down(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """With one of three messages archived, all three are journaled as a plain delete job, then
    go to Trash by one UID MOVE, confirmed by UID SEARCH, each with a deleted-mail row naming its
    Trash UID; the job is done, and the archived one reads "server copy in Trash"."""
    server = server_with(3)
    sync(server, cache)
    archive(server, cache, vault, vault_db, select={"ids": [1]})
    plan = start(cache, vault, vault_db)
    assert plan.job is not None and plan.job.kind == PLAIN_DELETE
    assert (plan.messages, plan.gone, plan.server_delete, plan.trash) == (3, 0, TRASH, "Trash")
    assert plan.job.params["host"] == HOST and plan.job.params["folder"] == "INBOX"
    server.calls.clear()
    done = run(server, cache, vault, vault_db, plan)
    assert (done.deleted, done.in_vault, done.absent, done.unsettled) == (3, 1, 0, 0)
    assert not done.failed and done.state is JobState.DONE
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
    assert job_summary(vault_db, plan.job.id).items == {"done": 3}
    (state,) = vault_states(cache, vault)
    assert state.place is Place.IN_VAULT and state.detail.value == "server copy in Trash"
    present = cache.execute("SELECT count(*) FROM server_messages WHERE present = 1 AND uid < 9")
    assert present.fetchone() == (3,)  # Trash's three rows, which the header cache now lists.


def test_expunge_mode_takes_only_the_batch_off_and_its_vault_copy_reads_only_copy(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """UID STORE \\Deleted then UID EXPUNGE of the job's UIDs alone: another client's message
    flagged \\Deleted stays, nothing goes to Trash, the rows name no Trash, and the archived
    message reads only copy at once (D9, invariant 3)."""
    server = server_with(2)
    other = server.add_message(
        "INBOX", note(9), flags={"\\Deleted"}, internal_date=WHEN + timedelta(days=30)
    )
    sync(server, cache)
    archive(server, cache, vault, vault_db, select={"ids": [1]})
    plan = start(cache, vault, vault_db, mode=EXPUNGE, before=WHEN + timedelta(days=5))
    server.calls.clear()
    done = run(server, cache, vault, vault_db, plan)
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


def test_mail_a_sync_brings_in_after_the_review_isnt_journaled(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The job takes the rows the review counted, never mail a sync brought in since, though its
    dates match; and a row the review counted that left the server since is counted gone."""
    server = server_with(3)
    sync(server, cache)
    rows = selected_rows(cache, ACCOUNT, folder="INBOX", after=WHEN)
    server.add_message("INBOX", note(7), internal_date=WHEN + timedelta(days=9))
    with server.connect_writable() as writer:
        writer.select("INBOX")
        writer.expunge([1])  # Another client's delete.
    sync(server, cache)
    plan = start_plain_delete(
        vault, vault_db, cache, ACCOUNT, rows, host=HOST, port=PORT, username=USERNAME,
        server_delete=TRASH, trash="Trash", clock=lambda: NOW,
    )  # fmt: skip
    assert (plan.messages, plan.gone) == (2, 1)
    run(server, cache, vault, vault_db, plan)
    assert list(contents(server, "INBOX").values()) == [note(7)]


def test_a_folder_renumbered_since_the_review_has_nothing_deleted(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A job journaled under another UIDVALIDITY than the folder's now sends no delete, and
    nothing is written down, since its UIDs may name other mail (D9, invariant 4); the items fail
    with a plain delete's reason, not archive & delete's."""
    server = server_with(2)
    sync(server, cache)
    plan = start(cache, vault, vault_db)
    server.reset_uidvalidity("INBOX")
    server.calls.clear()
    done = run(server, cache, vault, vault_db, plan)
    assert done.deleted == 0 and done.state is JobState.DONE
    ((why, number),) = done.failed.items()
    assert number == 2 and "renumbered" in why and "delete it again" in why
    assert "archive & delete" not in why and "vault copy" not in why
    assert written_by_writers(server) == ["SELECT", "LOGOUT"]
    assert deleted_rows(vault_db) == []
    assert len(contents(server, "INBOX")) == 2


@pytest.mark.parametrize("mode", [TRASH, EXPUNGE])
def test_cached_mail_never_archived_is_kept_in_the_vault_bin_before_its_delete_is_sent(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """The bytes of a message the On Demand cache holds, never archived, are in the vault bin,
    and the journal links them, before its delete is sent; its deleted-mail row links them."""
    server = server_with(1)
    sync(server, cache)
    bodies = cached(tmp_path, server)
    plan = start(cache, vault, vault_db, mode=mode)
    assert plan.job is not None
    seen: list[tuple[int, list[tuple[object, ...]]]] = []
    real = FakeWritableImapSession.move if mode == TRASH else FakeWritableImapSession.expunge

    def look_first(self: FakeWritableImapSession, uids: object, *args: object) -> object:
        with closing(vault.open_db()) as peek:
            kept = len(vault_bin.entries(peek))
            seen.append((kept, peek.execute("SELECT bin_entry, sent_at FROM job_items").fetchall()))
        return real(self, uids, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(FakeWritableImapSession, "move" if mode == TRASH else "expunge", look_first)
    done = run(server, cache, vault, vault_db, plan, bodies=bodies)
    ((kept, journal),) = seen
    ((entry, sent),) = journal
    assert kept == 1 and entry is not None and sent is not None
    assert (done.deleted, done.kept) == (1, 1)
    (linked,) = vault_db.execute("SELECT bin_entry FROM deleted_mail").fetchone()
    assert linked == entry
    assert [each.id for each in vault_bin.entries(vault_db)] == [entry]


def test_a_message_the_server_keeps_has_its_bin_copy_dropped(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A message still in its folder after the delete fails, with why, is never written down,
    and the copy of its bytes made for the delete is dropped from the vault bin."""
    server = server_with(2)
    sync(server, cache)
    bodies = cached(tmp_path, server)
    plan = start(cache, vault, vault_db, mode=EXPUNGE)
    monkeypatch.setattr(FakeWritableImapSession, "expunge", lambda self, uids: None)
    done = run(server, cache, vault, vault_db, plan, bodies=bodies)
    assert done.deleted == 0 and sum(done.failed.values()) == 2
    assert len(contents(server, "INBOX")) == 2
    assert deleted_rows(vault_db) == []
    assert vault_bin.entries(vault_db) == []
    assert not list((vault.root / ".bin").glob("*/*"))


def test_a_lost_connection_after_the_expunge_leaves_the_journal_for_the_next_run(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server takes the UID EXPUNGE, and the connection drops before it answers: the run
    stops with the job active, every message's copy in the vault bin and each marked sent, so
    none is left nowhere; the next run asks the server, finds them gone, and writes each down,
    linked to its copy (#15's review, 2026-12-12)."""
    server = server_with(3)
    sync(server, cache)
    bodies = cached(tmp_path, server)
    plan = start(cache, vault, vault_db, mode=EXPUNGE)
    assert plan.job is not None
    real = FakeWritableImapSession.expunge

    def expunge_then_drop(self: FakeWritableImapSession, uids: list[int]) -> None:
        real(self, uids)  # The server took it...
        raise ImapConnectionError("connection reset")  # ...and the answer never came.

    with monkeypatch.context() as patch:
        patch.setattr(FakeWritableImapSession, "expunge", expunge_then_drop)
        stopped = run(server, cache, vault, vault_db, plan, bodies=bodies)
    assert stopped.error is not None and stopped.unsettled == 3
    assert contents(server, "INBOX") == {}
    assert deleted_rows(vault_db) == []
    assert len(vault_bin.entries(vault_db)) == 3  # Each one's bytes, kept before the expunge.
    assert job_summary(vault_db, plan.job.id).job.state is JobState.ACTIVE
    assert unsettled(vault_db, plan.job.id) == 3
    done = run(server, cache, vault, vault_db, resumed(cache, vault, vault_db, plan.job.id))
    assert (done.deleted, done.kept, done.state) == (3, 3, JobState.DONE)
    rows = vault_db.execute("SELECT bin_entry FROM deleted_mail ORDER BY uid").fetchall()
    assert len(rows) == 3 and all(entry is not None for (entry,) in rows)
    assert len(vault_bin.entries(vault_db)) == 3


def test_an_unanswered_search_after_the_delete_leaves_the_items_for_the_next_run(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the UID SEARCH after the delete fails, whether the server took the mail isn't known:
    the items stay open, the job active, and the next run settles them from the server."""
    server = server_with(2)
    sync(server, cache)
    plan = start(cache, vault, vault_db)
    assert plan.job is not None
    searches: list[int] = []
    real = FakeWritableImapSession.search_uids

    def second_fails(self: FakeWritableImapSession, uids: object) -> list[int]:
        searches.append(1)
        if len(searches) == 2:
            raise ImapCommandError("NO server busy")
        return real(self, uids)  # type: ignore[arg-type]

    with monkeypatch.context() as patch:
        patch.setattr(FakeWritableImapSession, "search_uids", second_fails)
        first = run(server, cache, vault, vault_db, plan)
    assert (first.deleted, first.unsettled, first.state) == (0, 2, JobState.ACTIVE)
    assert not first.failed and deleted_rows(vault_db) == []
    done = run(server, cache, vault, vault_db, resumed(cache, vault, vault_db, plan.job.id))
    assert (done.deleted, done.state) == (2, JobState.DONE)
    assert [row[2] for row in deleted_rows(vault_db)] == ["Trash", "Trash"]


def test_a_cancel_stops_between_batches_and_sends_nothing_more(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A cancel set after the first batch stops the run: the job is cancelled, the rest stays on
    the server, never marked sent."""
    server = server_with(3)
    sync(server, cache)
    plan = start(cache, vault, vault_db)
    assert plan.job is not None and plan.server_delete is not None
    stop = threading.Event()
    with server.connect_writable() as writer, attach_vault(cache, vault):
        remover = Remover(writer, cache, ACCOUNT, server_delete=plan.server_delete, trash="Trash")
        done = run_plain_delete(
            remover, cache, vault, vault_db, plan, bodies=None, batch_size=1,
            progress=lambda done, total: stop.set(), cancel=stop, clock=lambda: NOW,
        )  # fmt: skip
    assert (done.deleted, done.state) == (1, JobState.CANCELLED)
    assert len(contents(server, "INBOX")) == 2
    assert unsettled(vault_db, plan.job.id) == 0


def test_the_journal_holds_a_plain_deletes_steps(vault_db: sqlite3.Connection) -> None:
    """vault.db's triggers (vault migration 0017): an item is never journaled sent; it is marked
    sent once, only while pending, only in a plain delete job; it is deleted only once sent, and
    done only once deleted; never fetched, written or verified; and only an archive & delete or a
    plain delete job deletes."""
    for kind in ("archive", PLAIN_DELETE):
        vault_db.execute(
            "INSERT INTO jobs (kind, account, params, created_at, updated_at) "
            "VALUES (?, 'work', '{}', 1, 1)",
            (kind,),
        )
    vault_db.execute(
        "INSERT INTO job_items (job_id, folder, uidvalidity, uid, size) VALUES "
        "(1, 'INBOX', 1, 1, 10), (2, 'INBOX', 1, 1, 10), (2, 'INBOX', 1, 2, 10)"
    )
    with pytest.raises(sqlite3.IntegrityError, match="journaled before its delete is sent"):
        vault_db.execute(
            "INSERT INTO job_items (job_id, folder, uidvalidity, uid, size, sent_at) "
            "VALUES (2, 'INBOX', 1, 3, 10, 5)"
        )
    with pytest.raises(sqlite3.IntegrityError, match="marked sent once"):
        vault_db.execute("UPDATE job_items SET sent_at = 5 WHERE id = 1")  # An archive job's.
    with pytest.raises(sqlite3.IntegrityError, match="only an archive & delete or a plain delete"):
        vault_db.execute("UPDATE job_items SET state = 'deleted' WHERE id = 1")
    for state in ("fetched", "written", "verified", "deleted", "done"):
        with pytest.raises(sqlite3.IntegrityError, match="plain delete's item"):
            vault_db.execute("UPDATE job_items SET state = ? WHERE id = 2", (state,))
    with pytest.raises(sqlite3.IntegrityError, match="only an archive & delete job verifies"):
        vault_db.execute("UPDATE job_items SET state = 'verified' WHERE id = 1")
    vault_db.execute("UPDATE job_items SET sent_at = 5 WHERE id = 2")
    for again in (6, None):
        with pytest.raises(sqlite3.IntegrityError, match="marked sent once"):
            vault_db.execute("UPDATE job_items SET sent_at = ? WHERE id = 2", (again,))
    with pytest.raises(sqlite3.IntegrityError, match="plain delete's item"):
        vault_db.execute("UPDATE job_items SET state = 'done' WHERE id = 2")
    vault_db.execute("UPDATE job_items SET state = 'deleted' WHERE id = 2")
    vault_db.execute("UPDATE job_items SET state = 'done' WHERE id = 2")
    vault_db.execute("UPDATE job_items SET state = 'failed', error = 'kept' WHERE id = 3")
    with pytest.raises(sqlite3.IntegrityError, match="marked sent once"):
        vault_db.execute("UPDATE job_items SET sent_at = 5 WHERE id = 3")  # Ended already.


def test_the_dry_run_counts_what_the_delete_takes(
    cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The dry run counts every message the selection matches, mail removed from the vault
    among them, which a plain delete takes too, with its size on the server, and how many the
    vault holds, by the List's own test; it changes nothing."""
    server = server_with(4)
    sync(server, cache)
    archive(server, cache, vault, vault_db, select={"ids": [1, 2]})
    removed = vault_db.execute("SELECT id FROM messages WHERE uid = 2").fetchone()[0]
    vault_bin.remove(vault, vault_db, removed, now=NOW)
    sizes = cache.execute("SELECT sum(size) FROM server_messages").fetchone()[0]
    with attach_vault(cache, vault):
        plan = plan_plain_delete(cache, ACCOUNT, folder="INBOX")
        later = plan_plain_delete(cache, ACCOUNT, folder="INBOX", after=WHEN + timedelta(days=2))
    assert (plan.messages, plan.size, plan.in_vault, plan.not_in_vault) == (4, sizes, 1, 3)
    assert (later.messages, later.in_vault) == (2, 0)
    assert plan.job is None and plan.server_delete is None
    assert plan_plain_delete(cache, ACCOUNT, folder="INBOX").in_vault == 0  # No vault attached.
    assert trash_folder(cache, ACCOUNT) == "Trash"
    assert contents(server, "INBOX") and deleted_rows(vault_db) == []
    assert (
        vault_db.execute("SELECT count(*) FROM jobs WHERE kind = ?", (PLAIN_DELETE,)).fetchone()[0]
        == 0
    )
