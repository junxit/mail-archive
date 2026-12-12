"""Archive & delete, killed at random step boundaries, then resumed (#14; PLAN §7, Phase 3's first
exit criterion).

Hypothesis picks where each run of an archive & delete job dies: before or after any durable step
it takes. Those are each transaction of ``vault.db`` or ``cache.db`` (the journal's writes among
them), each flush of a file or a directory, each placing of a vault file in ``cur/``, and each
command the fake server serves, before the server carries it out or after, with its reply lost:
the ``UID MOVE``, the ``UID STORE`` and ``UID EXPUNGE``, and the ``UID SEARCH`` that confirms them.
So a crash can land between any two of them: journal write, file write, flush, rename, server
command and confirmation. A crash is an exception nothing in the engine catches (:class:`Crash`,
a ``BaseException``, as a kill is to the code it stops), and the restart after it opens the
databases and the sessions again, as a new process would; sometimes a sync runs first, as the
TUI's would. Then the job is resumed, and may die again, until a run ends it.

Whatever the crashes, every message that left its folder has a vault file, on the disk, whose
sha256 equals the bytes the server held, and none left without one (D9, invariant 1); in trash
mode each is in the server's Trash, once. The job always ends, with every message off the folder,
and ``doctor`` finds the vault whole.

The default run tries a few examples, derandomized so that every run tries the same ones; the
sweep of 1,000 runs is a benchmark (D14), run by CI's bench job.
"""

import hashlib
import sqlite3
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from mail_archive.core import db, jobs, writes
from mail_archive.core import vault as vault_module
from mail_archive.core.clearing import Remover
from mail_archive.core.db import CACHE, connect
from mail_archive.core.jobs import (
    ARCHIVE_DELETE,
    ItemState,
    JobState,
    resume_job,
    run_archive_delete,
    start_archive_delete,
)
from mail_archive.core.vault import MAILDIR, Vault, doctor, open_vault
from mail_archive.demo.fake_server import Call, FakeImapServer, FakeImapSession
from tests.archiving import ACCOUNT, archive, sync
from tests.messages import note

WHEN = datetime(2026, 3, 14, 9, 26, tzinfo=UTC)

#: How many examples the default run tries: enough to reach each kind of step, few enough to
#: keep the fast suite fast (D14).
EXAMPLES = 25

#: The sweep's examples, Phase 3's exit criterion.
SWEEP = 1_000

#: The most times one example's runs die before one is let finish.
CRASHES = 3

#: The states an item hasn't ended in.
OPEN = (ItemState.PENDING, ItemState.WRITTEN, ItemState.VERIFIED, ItemState.DELETED)

#: Where the account points, which the job records.
HOST, PORT, USERNAME = "imap.example.com", 993, "me@example.com"


class Crash(BaseException):
    """A run killed at a chosen step: nothing in the engine catches it, as nothing catches a
    kill."""


class Faults:
    """Counts the durable steps of a run, and kills it at a chosen one.

    Attributes:
        count: The steps counted since the run was armed.
        crash_at: The step to die at, or None to let the run finish.
        armed: Whether steps are counted: only while a run of the job is under way, and never
            once it has died, so that what a dying run's ``with`` blocks do on the way out, such
            as a session's logout, isn't counted or killed again.
    """

    def __init__(self) -> None:
        self.count = 0
        self.crash_at: int | None = None
        self.armed = False

    def arm(self, crash_at: int | None) -> None:
        """Start counting a run's steps from nothing.

        Args:
            crash_at: The step to die at, from 1; None to let the run finish.
        """
        self.count, self.crash_at, self.armed = 0, crash_at, True

    def step(self, name: str) -> None:
        """Count a step, and die if it is the chosen one.

        Args:
            name: What the step is, for the message.

        Raises:
            Crash: At the chosen step.
        """
        if not self.armed:
            return
        self.count += 1
        if self.count == self.crash_at:
            self.armed = False
            raise Crash(f"killed at step {self.count}: {name}")


@contextmanager
def faulty(faults: Faults) -> Iterator[None]:
    """Put a step before and after each durable step of the engine, while the block runs.

    Each flush is counted rather than made, since a kill of the process, unlike a power cut,
    loses nothing the system already holds; that keeps the sweep quick.

    Args:
        faults: What counts the steps and kills the run.

    Yields:
        Nothing.
    """
    real_transaction = db.transaction
    real_place = vault_module._place
    real_serve = FakeImapServer._serve

    @contextmanager
    def transaction(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        faults.step("before a transaction")
        with real_transaction(connection) as inside:
            yield inside
        faults.step("after a commit")

    def place(*args: object, **kwargs: object) -> bool:
        faults.step("before a file is placed in cur/")
        placed = real_place(*args, **kwargs)
        faults.step("after a file is placed in cur/")
        return placed

    def full_fsync(descriptor: int) -> None:
        faults.step("a flush")

    def serve[T](
        self: FakeImapServer, session: FakeImapSession, call: Call, handler: Callable[[], T]
    ) -> T:
        faults.step(f"before {call.command or call.method}")
        result = real_serve(self, session, call, handler)
        faults.step(f"after {call.command or call.method}, its reply lost")
        return result

    with pytest.MonkeyPatch.context() as patch:
        for module in (jobs, writes):
            patch.setattr(module, "transaction", transaction)
        patch.setattr(vault_module, "_place", place)
        patch.setattr(vault_module, "full_fsync", full_fsync)
        patch.setattr(FakeImapServer, "_serve", serve)
        yield


@dataclass(frozen=True, slots=True)
class Scenario:
    """One example's mailbox and job.

    Attributes:
        messages: How many different notes INBOX holds.
        twin: Whether INBOX holds one more message, with the first one's bytes, which the vault
            keeps in one file with it (D2).
        archived: The UIDs archived before the job, whose vault copies it must check on the disk.
        server_delete: ``"trash"`` or ``"expunge"``.
        verify: ``"hash"`` or ``"refetch"``.
        batch_size: The most messages in one of the job's batches.
        sync_between: For each restart, whether a sync runs before the job resumes.
    """

    messages: int
    twin: bool
    archived: frozenset[int]
    server_delete: str
    verify: str
    batch_size: int
    sync_between: tuple[bool, ...]


@st.composite
def scenarios(draw: st.DrawFn) -> Scenario:
    """Draw a mailbox and a job.

    Args:
        draw: Hypothesis's draw.

    Returns:
        The scenario.
    """
    messages = draw(st.integers(2, 6))
    twin = draw(st.booleans())
    uids = range(1, messages + (2 if twin else 1))
    return Scenario(
        messages=messages,
        twin=twin,
        archived=frozenset(draw(st.sets(st.sampled_from(list(uids))))),
        server_delete=draw(st.sampled_from(["trash", "expunge"])),
        verify=draw(st.sampled_from(["hash", "refetch"])),
        batch_size=draw(st.integers(1, 4)),
        sync_between=tuple(draw(st.lists(st.booleans(), min_size=CRASHES, max_size=CRASHES))),
    )


class World:
    """A fake server, its header cache and a vault, as one example sets them up.

    Attributes:
        server: The server: INBOX, and a Trash folder.
        originals: Each INBOX message's bytes, by UID, as the server first held them.
        vault: The vault.
        cache: The header cache, open while the world is.
        vault_db: ``vault.db``, open while the world is.
    """

    def __init__(self, root: Path, scenario: Scenario) -> None:
        """Fill the server, sync it, and archive what the scenario says was archived first.

        Args:
            root: An empty directory for the cache and the vault.
            scenario: The scenario.
        """
        self._root = root
        self.server = FakeImapServer()
        self.server.add_folder("Trash", special_use="\\Trash")
        self.originals: dict[int, bytes] = {}
        for number in range(scenario.messages):
            raw = note(number)
            self.originals[self.server.add_message("INBOX", raw, internal_date=WHEN)] = raw
        if scenario.twin:
            raw = note(0)
            self.originals[self.server.add_message("INBOX", raw, internal_date=WHEN)] = raw
        self.vault = open_vault(root / "vault", create=True)
        self.open()
        sync(self.server, self.cache)
        if scenario.archived:
            rows = [
                row
                for (row,) in self.cache.execute(
                    "SELECT s.id FROM server_messages s JOIN folders f ON f.id = s.folder_id "
                    "WHERE f.name = 'INBOX' AND s.uid IN (SELECT value FROM json_each(?))",
                    (f"[{','.join(map(str, sorted(scenario.archived)))}]",),
                )
            ]
            archive(self.server, self.cache, self.vault, self.vault_db, select={"ids": rows})

    def open(self) -> None:
        """Open the databases, as a new process would."""
        self.cache = connect(self._root / "cache.db", CACHE)
        self.vault_db = self.vault.open_db()
        for connection in (self.cache, self.vault_db):
            # A kill of the process loses nothing the system holds, so only a power cut would
            # need the flushes; off, each example runs in a fraction of the time.
            connection.execute("PRAGMA synchronous = OFF")

    def close(self) -> None:
        """Close the databases, as a process that dies leaves them."""
        self.cache.close()
        self.vault_db.close()

    def next_run(self) -> tuple[bool, int | None]:
        """Say what the next run does: plan the job, resume it, or nothing, once it has ended.

        Returns:
            Whether to run, and the job to resume: None when no run has journaled one yet.
        """
        row = self.vault_db.execute(
            "SELECT id, state FROM jobs WHERE kind = ? ORDER BY id DESC LIMIT 1",
            (ARCHIVE_DELETE,),
        ).fetchone()
        if row is None:
            return True, None
        return row[1] == JobState.ACTIVE.value, row[0]


def clear(world: World, scenario: Scenario, job: int | None) -> None:
    """Run the job once, as ``archive-delete`` does, or ``jobs resume`` once one is journaled.

    Args:
        world: The world.
        scenario: The scenario.
        job: The job to resume, or None to plan one.
    """
    with world.server.connect() as session, world.server.connect_writable() as writer:
        if job is None:
            plan = start_archive_delete(
                world.vault,
                world.vault_db,
                world.cache,
                ACCOUNT,
                host=HOST,
                port=PORT,
                username=USERNAME,
                folder="INBOX",
                verify=scenario.verify,
                server_delete=scenario.server_delete,
                trash="Trash",
            )
        else:
            plan = resume_job(
                world.vault,
                world.vault_db,
                world.cache,
                job,
                host=HOST,
                port=PORT,
                username=USERNAME,
            )
        if plan.job is None:
            return
        remover = Remover(
            writer, world.cache, ACCOUNT, server_delete=scenario.server_delete, trash="Trash"
        )
        run_archive_delete(
            session, world.vault, world.vault_db, plan, remover, batch_size=scenario.batch_size
        )


def steps_of_a_whole_run(base: Path, scenario: Scenario) -> int:
    """Count the durable steps of a run that nothing kills, in a world of its own.

    Args:
        base: Where to make the world.
        scenario: The scenario.

    Returns:
        How many steps it took.
    """
    faults = Faults()
    with tempfile.TemporaryDirectory(dir=base) as root, faulty(faults):
        world = World(Path(root), scenario)
        try:
            faults.arm(None)
            clear(world, scenario, None)
            faults.armed = False
        finally:
            world.close()
    return faults.count


def folder_bytes(server: FakeImapServer, folder: str) -> dict[int, bytes]:
    """Read every message of a folder, as ``BODY.PEEK[]`` returns it.

    Args:
        server: The server.
        folder: The folder.

    Returns:
        Each message's bytes, by UID.
    """
    with server.connect() as session:
        session.examine(folder)
        return {raw.uid: raw.data for raw in session.fetch_messages(session.search_all_uids())}


def vault_digests(vault: Vault) -> set[str]:
    """Hash every message file of the vault, as it is on the disk.

    Args:
        vault: The vault.

    Returns:
        Their sha256s.
    """
    return {
        hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (vault.root / MAILDIR).rglob("*")
        if path.is_file() and path.parent.name == "cur"
    }


def check(world: World, scenario: Scenario) -> None:
    """Check what the job left, once a run has ended it.

    Args:
        world: The world.
        scenario: The scenario.
    """
    inbox = folder_bytes(world.server, "INBOX")
    trash = Counter(folder_bytes(world.server, "Trash").values())
    on_disk = vault_digests(world.vault)
    removed: Counter[bytes] = Counter()
    for uid, raw in world.originals.items():
        if uid in inbox:
            continue
        # D9, invariant 1: off the server only with a vault copy of the server's own bytes.
        assert hashlib.sha256(raw).hexdigest() in on_disk, f"UID {uid} left without a copy"
        removed[raw] += 1
    if scenario.server_delete == "trash":
        assert trash == removed  # Each in Trash, once: still on the server (invariant 3).
    else:
        assert not trash
    assert not inbox, "the job ended with mail still in the folder"
    open_items = world.vault_db.execute(
        "SELECT count(*) FROM job_items WHERE state IN (SELECT value FROM json_each(?))",
        (f"[{','.join(f'"{state}"' for state in OPEN)}]",),
    ).fetchone()[0]
    assert open_items == 0
    states = {state for (state,) in world.vault_db.execute("SELECT state FROM jobs")}
    assert states <= {JobState.DONE.value}
    report = doctor(world.vault, world.vault_db)
    assert (report.missing, report.changed, report.orphans) == ([], [], [])


def crash_and_resume(base: Path, scenario: Scenario, data: st.DataObject) -> None:
    """Run the job, killing runs where Hypothesis says, until one ends it; then check it.

    Args:
        base: Where to make the worlds.
        scenario: The scenario.
        data: Hypothesis's draws, for the steps to die at.
    """
    whole = steps_of_a_whole_run(base, scenario)
    crashes = data.draw(st.lists(st.integers(1, whole), min_size=1, max_size=CRASHES))
    faults = Faults()
    # The world is made inside too, so that its archive's flushes are counted out as well.
    with tempfile.TemporaryDirectory(dir=base) as root, faulty(faults):
        world = World(Path(root), scenario)
        try:
            # The last run is never killed, so it ends the job.
            for number, crash_at in enumerate([*crashes, None]):
                if number and scenario.sync_between[number - 1]:
                    sync(world.server, world.cache)
                go, job = world.next_run()
                if not go:
                    break  # A run ended the job before its crash came.
                faults.arm(crash_at)
                try:
                    clear(world, scenario, job)
                except Crash:
                    world.close()
                    world.open()
                finally:
                    faults.armed = False
            check(world, scenario)
        finally:
            world.close()


_SETTINGS = {
    "deadline": None,
    "derandomize": True,
    "database": None,
    "suppress_health_check": [HealthCheck.too_slow, HealthCheck.data_too_large],
}


@settings(max_examples=EXAMPLES, **_SETTINGS)
@given(scenario=scenarios(), data=st.data())
def test_a_crash_at_any_step_never_removes_mail_without_a_verified_copy(
    tmp_path_factory: pytest.TempPathFactory, scenario: Scenario, data: st.DataObject
) -> None:
    """A few runs killed at random steps, then resumed: nothing leaves the server unverified."""
    crash_and_resume(tmp_path_factory.getbasetemp(), scenario, data)


@pytest.mark.bench
@settings(max_examples=SWEEP, **_SETTINGS)
@given(scenario=scenarios(), data=st.data())
def test_a_thousand_crashes_never_remove_mail_without_a_verified_copy(
    tmp_path_factory: pytest.TempPathFactory, scenario: Scenario, data: st.DataObject
) -> None:
    """Phase 3's sweep: 1,000 randomized crash runs, each followed by a resume."""
    crash_and_resume(tmp_path_factory.getbasetemp(), scenario, data)


def test_every_kind_of_step_is_a_crash_point(tmp_path: Path) -> None:
    """A whole run passes through each kind of durable step, so the sweep can die at each."""
    seen: list[str] = []
    faults = Faults()
    real_step = faults.step

    def step(name: str) -> None:
        seen.append(name)
        real_step(name)

    faults.step = step  # type: ignore[method-assign]
    scenario = Scenario(3, True, frozenset({1}), "expunge", "refetch", 2, (False,) * CRASHES)
    world = World(tmp_path, scenario)
    try:
        with faulty(faults):
            faults.arm(None)
            clear(world, scenario, None)
            faults.armed = False
    finally:
        world.close()
    kinds = {name.split(",")[0] for name in seen}
    assert {
        "before a transaction",
        "after a commit",
        "a flush",
        "before a file is placed in cur/",
        "after a file is placed in cur/",
        "before SELECT",
        "before UID STORE",
        "after UID STORE",
        "before UID EXPUNGE",
        "after UID EXPUNGE",
        "before UID SEARCH",
        "after UID SEARCH",
        "before UID FETCH",
    } <= kinds
