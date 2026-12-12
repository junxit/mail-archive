"""Bulk Delete killed, or its connection dropped, at each of its steps, then resumed (#15; D9,
invariants 1 and 6; #15's review, 2026-12-12).

A first run of a plain delete job counts its durable steps, as the archive & delete fault harness
counts its own (``test_archive_delete_faults.py``): each transaction of ``vault.db`` and
``cache.db``, before it and after its commit, the journal's and the vault bin's among them; each
full flush; and each command the fake server serves, before the server carries it out and after,
its reply lost. Then, for every step, a fresh mailbox runs the same job and dies there: killed,
as a kill stops a process, by an exception nothing in the engine catches; or, at a command, cut
off by a lost connection, which the run catches and stops on. The job is then resumed, as the
recovery banner and ``mail-archive jobs resume`` resume it, with nothing in the way, until it
ends.

The mailbox: three messages in INBOX, the first archived, the other two cached by the reader and
never archived; the job takes them two at a time. In both modes, whatever the step:

- right after it, no message is left nowhere: each one that has left INBOX is in Trash, in the
  vault, or in the vault bin, with its bytes;
- once the job ends, it is done; every message has left INBOX, and has one deleted-mail row; the
  two never archived link a copy of their bytes in the vault bin, which holds no other copy; and
  in trash mode Trash holds each message once.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mail_archive.core import bin as vault_bin
from mail_archive.core import clearing, db
from mail_archive.core.body_cache import BodyCache
from mail_archive.core.clearing import Remover, run_plain_delete
from mail_archive.core.db import CACHE, connect
from mail_archive.core.imap import ImapConnectionError
from mail_archive.core.jobs import (
    EXPUNGE,
    TRASH,
    JobState,
    PlainDeletePlan,
    job_summary,
    resume_job,
    selected_rows,
    start_plain_delete,
)
from mail_archive.core.state import attach_vault
from mail_archive.core.vault import MAILDIR, open_vault
from mail_archive.demo.fake_server import FakeImapServer
from tests.archiving import ACCOUNT, archive, sync
from tests.core.test_archive_delete import contents
from tests.core.test_archive_delete_faults import Crash, Faults, faulty
from tests.messages import note

WHEN = datetime(2026, 5, 4, 9, tzinfo=UTC)

#: Where the account points, which the job records.
HOST, PORT, USERNAME = "imap.example.com", 993, "me@example.com"

#: How many messages INBOX holds, and how many the job takes at a time.
MESSAGES, BATCH = 3, 2

#: The most runs one example's job takes to end once nothing is in the way.
RUNS = 3

#: What the names of the steps that aren't server commands hold.
_NOT_COMMANDS = ("transaction", "commit", "file is placed", "flush")


class Steps(Faults):
    """Counts the steps as :class:`Faults` does, keeping their names; at the chosen step, cuts
    the connection rather than kill the run, when told to.

    Attributes:
        names: The steps counted, in order.
        drop: Whether the chosen step drops the connection.
    """

    def __init__(self, *, drop: bool = False) -> None:
        super().__init__()
        self.names: list[str] = []
        self.drop = drop

    def step(self, name: str) -> None:
        """Count a step, and die there, or drop the connection there, if it is the chosen one.

        Raises:
            Crash: At the chosen step, killed.
            ImapConnectionError: At the chosen step, when it drops the connection.
        """
        if self.armed:
            self.names.append(name)
        try:
            super().step(name)
        except Crash:
            if self.drop:
                raise ImapConnectionError(f"the connection was lost: {name}") from None
            raise


def command(name: str) -> bool:
    """Whether a step is a server command's, before it or after it."""
    return not any(word in name for word in _NOT_COMMANDS)


@contextmanager
def plain_faulty(faults: Faults) -> Iterator[None]:
    """:func:`faulty`'s steps, and those of the plain delete's run and of the vault bin: their
    transactions, and the bin's full flushes, each counted rather than made.

    Yields:
        Nothing.
    """
    real_transaction = db.transaction

    @contextmanager
    def transaction(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        faults.step("before a transaction")
        with real_transaction(connection) as inside:
            yield inside
        faults.step("after a commit")

    def full_fsync(descriptor: int) -> None:
        faults.step("a flush")

    with faulty(faults), pytest.MonkeyPatch.context() as patch:
        patch.setattr(clearing, "transaction", transaction)
        patch.setattr(vault_bin, "transaction", transaction)
        patch.setattr(vault_bin, "full_fsync", full_fsync)
        yield


class World:
    """A fake server, its header cache, a vault and the On Demand cache, with a plain delete of
    INBOX journaled.

    Attributes:
        mode: TRASH or EXPUNGE.
        server: The server: INBOX, and a Trash folder.
        originals: Each INBOX message's bytes, by UID.
        job: The job.
    """

    def __init__(self, root: Path, mode: str) -> None:
        """Fill the server, sync it, archive its first message, cache the others' bytes, and
        journal the job."""
        self.mode = mode
        self.server = FakeImapServer()
        self.server.add_folder("Trash", special_use="\\Trash")
        self.originals = {
            self.server.add_message("INBOX", note(number), internal_date=WHEN): note(number)
            for number in range(MESSAGES)
        }
        self.vault = open_vault(root / "vault", create=True)
        self.bodies = BodyCache(root / "bodies", limit=2**20)
        self._root = root
        self.open()
        sync(self.server, self.cache)
        first = self.cache.execute("SELECT id FROM server_messages WHERE uid = 1").fetchone()[0]
        archive(self.server, self.cache, self.vault, self.vault_db, select={"ids": [first]})
        with self.server.connect() as session:
            uidvalidity = session.examine("INBOX").uidvalidity
        for uid, data in self.originals.items():
            if uid != 1:
                self.bodies.put(ACCOUNT, "INBOX", uidvalidity, uid, data)
        plan = start_plain_delete(
            self.vault,
            self.vault_db,
            self.cache,
            ACCOUNT,
            selected_rows(self.cache, ACCOUNT, folder="INBOX"),
            host=HOST,
            port=PORT,
            username=USERNAME,
            server_delete=mode,
            trash="Trash" if mode == TRASH else None,
        )
        assert plan.job is not None and plan.messages == MESSAGES
        self.job = plan.job.id

    def open(self) -> None:
        """Open the databases, as a new process would."""
        self.cache = connect(self._root / "cache.db", CACHE)
        self.vault_db = self.vault.open_db()
        for connection in (self.cache, self.vault_db):
            # A kill loses nothing the system holds, so only a power cut would need the flushes.
            connection.execute("PRAGMA synchronous = OFF")

    def restart(self) -> None:
        """Close the databases, as a process that dies leaves them, and open them again."""
        self.cache.close()
        self.vault_db.close()
        self.open()

    def run(self, steps: Steps | None = None, crash_at: int | None = None) -> None:
        """Run the job once, as the TUI or ``mail-archive jobs resume`` does, its steps counted
        and maybe cut short at one."""
        plan = resume_job(
            self.vault, self.vault_db, self.cache, self.job, host=HOST, port=PORT, username=USERNAME
        )
        assert isinstance(plan, PlainDeletePlan)
        if plan.job is None:
            return
        with self.server.connect_writable() as writer, attach_vault(self.cache, self.vault):
            remover = Remover(
                writer,
                self.cache,
                ACCOUNT,
                server_delete=self.mode,
                trash="Trash" if self.mode == TRASH else None,
            )
            if steps is not None:
                steps.arm(crash_at)
            try:
                run_plain_delete(
                    remover,
                    self.cache,
                    self.vault,
                    self.vault_db,
                    plan,
                    bodies=self.bodies,
                    batch_size=BATCH,
                )
            finally:
                if steps is not None:
                    steps.armed = False  # The logout as the block ends isn't a step.

    def state(self) -> JobState:
        """Where the job is."""
        return job_summary(self.vault_db, self.job).job.state

    def kept_bytes(self) -> set[bytes]:
        """The bytes of every copy the vault bin holds."""
        return {
            path.read_bytes()
            for path in (self.vault.root / ".bin").rglob("*.eml")
            if path.is_file()
        }

    def nowhere(self) -> list[int]:
        """The UIDs of the messages that have left INBOX and are in neither Trash, the vault nor
        the vault bin."""
        inbox = contents(self.server, "INBOX")
        found = set(contents(self.server, "Trash").values()) | self.kept_bytes()
        found |= {
            path.read_bytes()
            for path in (self.vault.root / MAILDIR).rglob("*")
            if path.is_file() and path.parent.name == "cur"
        }
        return [
            uid for uid, data in self.originals.items() if uid not in inbox and data not in found
        ]

    def check_the_end(self) -> None:
        """What every job must end with, whatever stopped its runs."""
        assert self.state() is JobState.DONE
        assert job_summary(self.vault_db, self.job).items == {"done": MESSAGES}
        assert contents(self.server, "INBOX") == {}
        rows = self.vault_db.execute(
            "SELECT uid, bin_entry FROM deleted_mail ORDER BY uid"
        ).fetchall()
        assert [uid for uid, _ in rows] == sorted(self.originals)
        linked = {uid: entry for uid, entry in rows if entry is not None}
        assert sorted(linked) == [uid for uid in sorted(self.originals) if uid != 1]
        entries = {entry.id: entry for entry in vault_bin.entries(self.vault_db)}
        assert sorted(entries) == sorted(linked.values())  # No other copy.
        assert self.kept_bytes() == {self.originals[uid] for uid in linked}
        if self.mode == TRASH:
            assert sorted(contents(self.server, "Trash").values()) == sorted(
                self.originals.values()
            )

    def close(self) -> None:
        """Close the databases."""
        self.cache.close()
        self.vault_db.close()


@contextmanager
def world_in(tmp_path: Path, name: str, mode: str) -> Iterator[World]:
    """A fresh world in a directory of its own."""
    root = tmp_path / name
    root.mkdir()
    made = World(root, mode)
    try:
        yield made
    finally:
        made.close()


def counted(tmp_path: Path, mode: str) -> list[str]:
    """Run the job once, with nothing in the way, and name each of its steps."""
    steps = Steps()
    with world_in(tmp_path, "count", mode) as world, plain_faulty(steps):
        world.run(steps)
        assert world.state() is JobState.DONE
    return steps.names


@pytest.mark.parametrize("mode", [TRASH, EXPUNGE])
@pytest.mark.parametrize("drop", [False, True], ids=["killed", "connection-lost"])
def test_a_bulk_delete_stopped_at_any_step_leaves_no_mail_nowhere_and_resumes_to_the_end(
    tmp_path: Path, mode: str, drop: bool
) -> None:
    """Killed at each of its steps, or its connection lost at each of its commands, a plain
    delete job leaves no message nowhere, and its resumed runs end it with each message written
    down once, its copy linked, and no copy over (see the module's docstring)."""
    names = counted(tmp_path, mode)
    chosen = [index for index, name in enumerate(names, 1) if command(name) or not drop]
    assert any("EXPUNGE" in name or "MOVE" in name for name in names)
    for index in chosen:
        steps = Steps(drop=drop)
        with world_in(tmp_path, f"step-{index}", mode) as world:
            with plain_faulty(steps):
                try:
                    world.run(steps, crash_at=index)
                except Crash:
                    pass
            assert steps.count == index, f"no step {index}: {names[index - 1]}"
            world.restart()
            assert world.nowhere() == [], f"left nowhere at step {index}: {names[index - 1]}"
            for _ in range(RUNS):
                if world.state() is not JobState.ACTIVE:
                    break
                world.run()
            try:
                world.check_the_end()
            except AssertionError as error:
                raise AssertionError(f"stopped at step {index}, {names[index - 1]}") from error


def test_the_steps_counted_reach_every_part_of_a_run(tmp_path: Path) -> None:
    """The steps a run takes, in expunge mode, include the vault bin's copies, the journal's
    marks, the server's commands and the deleted-mail rows: so the sweep above stops a run
    between each of them."""
    names = counted(tmp_path, EXPUNGE)
    assert "a flush" in names
    for verb in ("SELECT", "UID SEARCH", "UID STORE", "UID EXPUNGE"):
        assert f"before {verb}" in names and f"after {verb}, its reply lost" in names
