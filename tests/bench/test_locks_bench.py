"""Benchmarks for the locks that opening mail can wait on (#166): an archive plan's hold of
``vault.db``, and a sync batch's of ``cache.db``.

The TUI's data thread opens mail on a connection to ``cache.db`` with ``vault.db`` attached
(PLAN §5.7): it looks the message up in both, reads and lays it out, and the first time indexes
it for search, which writes ``cache.db`` alone (#113). The two lock differently (D8):

- ``vault.db`` keeps a rollback journal. A writer's ``BEGIN IMMEDIATE`` takes its RESERVED lock,
  which keeps other writers out but not readers. To commit it takes the EXCLUSIVE lock, which
  keeps readers out too; so it does as soon as what it has written outgrows its page cache, and
  from then to its commit.
- ``cache.db`` keeps a write-ahead log: readers never wait for a writer, but writers take turns,
  each holding the write lock from its ``BEGIN IMMEDIATE`` to its ``COMMIT``.

The mailbox is the generator's work account, :data:`SIZE` messages on a plain IMAP fake server,
synced into a header cache; :data:`ARCHIVED` of them are archived through core, and
:data:`CACHED` fetched into the On Demand cache, as the reader would have.

- **An archive plan.** :func:`~mail_archive.core.jobs.start_archive` plans an archive of all the
  vault lacks: the selection in one transaction, with the first of the items it journals, then
  the rest a batch at a time, each batch in a transaction of its own (#241). It runs in a process
  of its own (:mod:`tests.bench.planning`), as ``mail-archive archive`` runs beside the TUI, so
  that what an open waits for is the lock, not the plan's turn at the GIL. Meanwhile mail is
  opened as the reader bench opens it, and each open's lookup and indexing are timed apart.
- **A sync batch.** The mailbox's sync is timed as it is made, on a connection of its own: how
  long each write transaction holds ``cache.db``'s write lock (:class:`Holds`), which is as long
  as an opened message's indexing can wait behind it. The batches of new header rows are
  bounded, and so are those of :func:`~mail_archive.core.conversations.update`, which threads
  each folder's new mail once the folder is synced, a batch of rows a transaction (#241); the
  sync's other transactions are reported by what began them.

CI's bench job runs them (``uv run pytest -m bench``).
"""

import asyncio
import contextlib
import gc
import os
import shutil
import sqlite3
import statistics
import sys
import threading
import time
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from mail_archive.core import conversations
from mail_archive.core import db as db_module
from mail_archive.core.body_cache import BodyCache
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.listing import SERVER, VAULT
from mail_archive.core.mime import render
from mail_archive.core.opening import Foreground, Origin, index_opened, locate, open_message
from mail_archive.core.state import VAULT_SCHEMA, attach_vault
from mail_archive.core.sync import DEFAULT_BATCH_SIZE, sync_account
from mail_archive.core.vault import Vault, open_vault
from mail_archive.demo.generator import AccountShape
from tests.archiving import ACCOUNT, archive, generated_server
from tests.bench.planning import WAYS, now
from tests.bench.tooling import run_apart, versions

pytestmark = pytest.mark.bench

#: EXPERIMENT (#241), removed before review: each garbage collection during the mailbox's sync,
#: its generation, start and end by time.perf_counter().
COLLECTIONS: list[tuple[int, float, float]] = []
_COLLECTING: list[float] = []

#: EXPERIMENT (#241): each of the mailbox's sync's write transactions: who began it, when it
#: took the lock, when its COMMIT began, and when another connection could take the lock.
SYNC_SPANS: list[tuple[str, float, float, float]] = []


def _note_collection(phase: str, info: dict[str, Any]) -> None:
    """EXPERIMENT (#241): note a garbage collection."""
    if phase == "start":
        _COLLECTING.append(time.perf_counter())
    elif _COLLECTING:
        COLLECTIONS.append((info["generation"], _COLLECTING.pop(), time.perf_counter()))


def _collecting_in(start: float, end: float) -> tuple[float, int]:
    """EXPERIMENT (#241): the collection time inside a span, and its deepest generation."""
    total, deepest = 0.0, -1
    for generation, begun, ended in COLLECTIONS:
        overlap = min(end, ended) - max(start, begun)
        if overlap > 0:
            total, deepest = total + overlap, max(deepest, generation)
    return total, deepest


#: How many messages the mailbox holds.
SIZE = 50_000

#: How many are archived before the plan, and how many fetched into the On Demand cache.
ARCHIVED = 300
CACHED = 100

#: The reader's bound on an open (#8), here on the median open while the plan runs, which took
#: 3.5 to 3.6 ms on CI's runners.
TARGET = 0.100

#: The bound on the longest an open's indexing takes while the plan runs: on CI's runners 5 to
#: 15 ms. An indexing that waited for the plan, as before #113, takes what is left of it: 1.48 s
#: on a Mac with ``index_body()`` back in ``transaction()``, and 1.76 s with the plan in batches
#: too (#241), each of which takes the lock before the waiting indexing tries for it again.
INDEX_LIMIT = 0.100

#: The bound on the longest an open's lookup takes while the plan runs: the reader's bound on an
#: open (:data:`TARGET`). A lookup reads ``vault.db``, so it waits while the plan holds its
#: EXCLUSIVE lock, then until SQLite's busy handler tries again, 1, 3, 8, 18, 33, 53, 78, 103,
#: 128 and 178 ms into a wait. Before #241 the plan journaled every item in one transaction,
#: which outgrew its page cache and took that lock from then to its commit: 179 ms on CI's
#: runners in each of three bench jobs, holds of 0.5 to 0.6 s. Journaled a batch at a time,
#: no transaction outgrows it, and a lookup waits only for a commit.
LOOKUP_LIMIT = TARGET

#: The bound on the longest a batch of new header rows holds ``cache.db``'s write lock: on CI's
#: runners 112 to 139 ms at the longest, 45 to 53 ms at the median, in three bench jobs. On a
#: Mac, batches ten times as big, 5,000 rows, held it for 0.53 s at the median and 1.24 s at
#: the longest. A transaction of the sync's threading is bounded alike (#241): one per folder,
#: before it, held the lock 1.36 to 1.67 s at the longest on CI's runners.
BATCH_LIMIT = 0.500

#: The function whose transactions thread a sync's new mail, as :func:`caller` names it.
THREADING = f"{conversations.update.__module__}.{conversations.update.__qualname__}"

#: How long the plan's process of its own may run, in seconds, before it is killed and the
#: bench fails saying so (:func:`~tests.bench.tooling.run_apart`). It ran 0.6 s on a Mac and
#: on a typical CI runner, the plan holding the lock for 0.48 and 0.51 s of it, and on CI's
#: runners the plan holds it 0.41 to 0.78 s. A plan that hangs fails the bench well within its
#: job's 30 minutes, rather than after run_apart()'s 600 s (#240).
PLAN_TIMEOUT = 30.0

#: Where the functions that run a transaction for its caller live, which :func:`caller` skips.
HELPERS = frozenset({db_module.__file__, contextlib.__file__})


def caller() -> str:
    """Name the function that began the transaction being begun: the first one up the stack
    outside :mod:`mail_archive.core.db` and :mod:`contextlib`, and outside this module."""
    frame = sys._getframe(1)
    while frame.f_back is not None and (
        frame.f_code.co_filename in HELPERS or frame.f_code.co_filename == __file__
    ):
        frame = frame.f_back
    return f"{frame.f_globals['__name__']}.{frame.f_code.co_qualname}"


@dataclass(frozen=True)
class Held:
    """One write transaction's hold of the write lock.

    Attributes:
        by: The function that began it.
        seconds: How long it held the lock.
        headers: How many new header rows it wrote.
    """

    by: str
    seconds: float
    headers: int


class Holds:
    """A connection to ``cache.db`` for a sync to write through, which times how long each write
    transaction on it holds the write lock: from its ``BEGIN IMMEDIATE`` returning, the lock
    taken, to when another connection can take the lock, which it tries from the moment the
    transaction's ``COMMIT`` begins. Once the lock is let go, a ``COMMIT`` can go on to
    checkpoint the log, which no longer holds anyone up, so that isn't counted. Everything else
    passes through to the connection.

    Attributes:
        held: Each write transaction, in order.
    """

    def __init__(self, connection: sqlite3.Connection, path: Path) -> None:
        """Time the transactions on a connection.

        Args:
            connection: The connection, from :func:`~mail_archive.core.db.connect`.
            path: Its database, for another connection to try its lock.
        """
        self._connection = connection
        self._other = sqlite3.connect(path, timeout=0, autocommit=True, check_same_thread=False)
        self._began: float | None = None
        self._by = ""
        self._headers = 0
        self.held: list[Held] = []
        self.spans: list[tuple[str, float, float, float]] = []  # EXPERIMENT (#241)
        self._committing = 0.0  # EXPERIMENT (#241)

    def close(self) -> None:
        """Close the other connection; the timed one is the caller's."""
        self._other.close()

    def __getattr__(self, name: str) -> Any:
        """Pass anything else through to the connection."""
        return getattr(self._connection, name)

    def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
        """Run a statement, noting when a transaction takes the lock and when it lets it go."""
        if sql == "COMMIT" and self._began is not None:
            return self._commit(sql, *args)
        cursor = self._connection.execute(sql, *args)
        if sql == "BEGIN IMMEDIATE":
            self._began, self._by, self._headers = time.perf_counter(), caller(), 0
        elif sql == "ROLLBACK" and self._began is not None:
            self._end(time.perf_counter())
        return cursor

    def executemany(self, sql: str, rows: Iterable[Any]) -> sqlite3.Cursor:
        """Run a statement for each row, counting the new header rows it writes."""
        cursor = self._connection.executemany(sql, rows)
        if sql.lstrip().startswith("INSERT INTO server_messages"):
            self._headers += cursor.rowcount
        return cursor

    def _commit(self, sql: str, *args: Any) -> sqlite3.Cursor:
        """Commit, while another connection takes the lock as soon as it is free."""
        freed: list[float] = []
        failed = threading.Event()

        def take() -> None:
            while not failed.is_set():
                try:
                    self._other.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as error:
                    if error.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY:
                        continue  # Still held.
                    raise
                freed.append(time.perf_counter())
                self._other.execute("ROLLBACK")
                return

        taker = threading.Thread(target=take, name="lock-taker")
        taker.start()
        self._committing = time.perf_counter()  # EXPERIMENT (#241)
        try:
            cursor = self._connection.execute(sql, *args)
        except BaseException:
            failed.set()  # Its ROLLBACK ends the hold.
            raise
        finally:
            taker.join()
        self._end(freed[0])
        return cursor

    def _end(self, at: float) -> None:
        """Note the transaction's hold, which ended at a moment."""
        assert self._began is not None
        self.held.append(Held(self._by, at - self._began, self._headers))
        self.spans.append((self._by, self._began, self._committing or at, at))  # EXPERIMENT
        self._began, self._committing = None, 0.0


@dataclass(frozen=True)
class Mailbox:
    """The benchmarks' mailbox.

    Attributes:
        root: Its directory: ``cache.db``, the vault at ``vault/``, and the On Demand cache.
        vault: The vault.
        bodies: The On Demand cache.
        archived: The vault's rows, to open.
        cached: The rows of the messages in the On Demand cache, to open.
        synced: How many messages its sync added to the cache.
        held: Its sync's write transactions, as :attr:`Holds.held` has them.
    """

    root: Path
    vault: Vault
    bodies: BodyCache
    archived: list[int]
    cached: list[int]
    synced: int
    held: list[Held]


@pytest.fixture(scope="module")
def mailbox(tmp_path_factory: pytest.TempPathFactory) -> Mailbox:
    """Make the mailbox once for the module, timing its sync's write transactions.

    Returns:
        The mailbox.
    """
    root = tmp_path_factory.mktemp("locks-bench")
    server, _ = generated_server(AccountShape.IMAP, seed=166, size=SIZE)
    vault = open_vault(root / "vault", create=True)
    bodies = BodyCache(root / "bodies")
    with closing(connect(root / CACHE_FILE, CACHE)) as cache, closing(vault.open_db()) as db:
        gc.callbacks.append(_note_collection)  # EXPERIMENT (#241)
        with closing(Holds(cache, root / CACHE_FILE)) as holds, server.connect() as session:
            synced = sync_account(session, holds, ACCOUNT)  # type: ignore[arg-type]
        gc.callbacks.remove(_note_collection)  # EXPERIMENT (#241)
        SYNC_SPANS[:] = holds.spans  # EXPERIMENT (#241)
        assert synced.swept
        ids = [
            row_id
            for (row_id,) in cache.execute(
                "SELECT s.id FROM server_messages s JOIN folders f ON f.id = s.folder_id "
                "WHERE s.present = 1 AND f.special_use IS NOT '\\Trash' "
                "AND f.special_use IS NOT '\\Junk' ORDER BY s.id"
            )
        ]
        archive(server, cache, vault, db, select={"ids": ids[:ARCHIVED]})
        foreground = Foreground(lambda account: server.connect())
        with attach_vault(cache, vault):
            for row_id in ids[ARCHIVED : ARCHIVED + CACHED]:
                where = locate(cache, SERVER, row_id)
                assert where is not None
                opened = open_message(
                    where, maildir=vault.maildir, bodies=bodies, fetch=foreground.fetch
                )
                assert opened.origin is Origin.SERVER
            archived = [
                row_id
                for (row_id,) in cache.execute(
                    f"SELECT id FROM {VAULT_SCHEMA}.messages ORDER BY id"  # noqa: S608 - a constant
                )
            ]
        foreground.close()
    assert len(archived) == ARCHIVED
    return Mailbox(
        root,
        vault,
        bodies,
        archived,
        ids[ARCHIVED : ARCHIVED + CACHED],
        sum(folder.new for folder in synced.folders),
        holds.held,
    )


@dataclass(frozen=True)
class Open:
    """One open, its moments by :func:`~tests.bench.planning.now`.

    Attributes:
        origin: Where its bytes came from.
        indexed: Whether it indexed the message, as only its first open does.
        began: As it began.
        looked_up: Once the message was looked up.
        read: Once it was read and laid out.
        ended: Once it was indexed, if it was.
    """

    origin: Origin
    indexed: bool
    began: int
    looked_up: int
    read: int
    ended: int

    @property
    def lookup(self) -> float:
        """How long the lookup took, in seconds."""
        return (self.looked_up - self.began) / 1e9

    @property
    def indexing(self) -> float:
        """How long the indexing took, in seconds."""
        return (self.ended - self.read) / 1e9

    @property
    def seconds(self) -> float:
        """How long the whole open took, in seconds."""
        return (self.ended - self.began) / 1e9


def open_until(stop: threading.Event, mailbox: Mailbox) -> list[Open]:
    """Open mail as the data thread does, an archived message and a cached one in turn, until
    told to stop: each looked up on a connection to ``cache.db`` with ``vault.db`` attached,
    read and laid out, and the first time indexed for search on that connection.

    Args:
        stop: Set to stop.
        mailbox: The mailbox.

    Returns:
        Each open.
    """
    opens = []
    rows = [(VAULT, Origin.VAULT, mailbox.archived), (SERVER, Origin.CACHE, mailbox.cached)]
    with closing(connect(mailbox.root / CACHE_FILE, CACHE)) as cache:
        with attach_vault(cache, mailbox.vault):
            rounds = 0
            while not stop.is_set():
                for kind, origin, ids in rows:
                    began = now()
                    where = locate(cache, kind, ids[rounds % len(ids)])
                    looked_up = now()
                    assert where is not None
                    opened = open_message(
                        where, maildir=mailbox.vault.maildir, bodies=mailbox.bodies, fetch=None
                    )
                    render(opened.raw)
                    read = now()
                    indexed = index_opened(cache, where, opened.raw)
                    assert opened.origin is origin
                    opens.append(Open(origin, indexed, began, looked_up, read, now()))
                rounds += 1
                time.sleep(0.001)
    return opens


def p95(runs: list[float]) -> float:
    """The 95th percentile of some timings."""
    ordered = sorted(runs)
    return ordered[round(len(ordered) * 0.95) - 1]


def spread(runs: list[float]) -> str:
    """Some timings' median, p95 and longest, to print."""
    if not runs:
        return "none"
    return (
        f"median {statistics.median(runs) * 1000:6.2f} ms, p95 {p95(runs) * 1000:6.2f} ms,"
        f" longest {max(runs) * 1000:7.2f} ms"
    )


@pytest.mark.parametrize("way", list(WAYS))
async def test_experiment_241_ways_to_plan(
    way: str, mailbox: Mailbox, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """EXPERIMENT (#241), removed before review: one way to plan, on a copy of the mailbox whose
    log is checkpointed and whose writes are flushed to the disk first, as for each way."""
    copy = tmp_path / "copy"
    shutil.copytree(mailbox.root, copy)
    with closing(sqlite3.connect(copy / CACHE_FILE)) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    os.sync()
    gc.collect()
    copied = Mailbox(
        copy,
        open_vault(copy / "vault"),
        BodyCache(copy / "bodies"),
        mailbox.archived,
        mailbox.cached,
        mailbox.synced,
        [],
    )
    log = copy / f"{CACHE_FILE}-wal"
    before = log.stat().st_size if log.exists() else 0
    stop = threading.Event()
    opening = asyncio.create_task(asyncio.to_thread(open_until, stop, copied))
    try:
        plan = await run_apart("-m", "tests.bench.planning", str(copy), way, timeout=PLAN_TIMEOUT)
        after = log.stat().st_size if log.exists() else 0  # Before the last close takes it.
    finally:
        stop.set()
        opens = await opening
    began, ended = plan["began"], plan["ended"]
    held = [(end - start) / 1e9 for start, _, end in plan["held"]]
    commits = [(end - committing) / 1e9 for _, committing, end in plan["held"]]
    during = [each for each in opens if each.began < ended and each.ended > began]
    lookups = [each.lookup for each in during]
    indexing = [each.indexing for each in during if each.indexed]
    with capsys.disabled():
        print(
            f"\n  EXPERIMENT {way}: {(ended - began) / 1e9:.2f} s in {len(held)} transactions,"
            f" the longest {max(held) * 1000:.0f} ms; commits {spread(commits)};"
            f" cache.db's log {before // 1024} to {after // 1024} KiB"
        )
        print(f"    {len(lookups):4} lookups:           {spread(lookups)}")
        print(f"    {len(indexing):4} of them indexed:  {spread(indexing)}")


async def test_an_opened_messages_indexing_never_waits_for_an_archive_plan(
    mailbox: Mailbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """While a plan of all the vault lacks holds ``vault.db``'s write lock, a transaction at a
    time, in a process of its own, mail opens in under 100 ms at the median; an open's indexing,
    which locks ``cache.db`` alone, never waits for the plan, taking under :data:`INDEX_LIMIT` at
    the longest; and its lookup, which reads ``vault.db``, waits only while one of the plan's
    transactions commits, taking under :data:`LOOKUP_LIMIT`."""
    stop = threading.Event()
    opening = asyncio.create_task(asyncio.to_thread(open_until, stop, mailbox))
    try:
        started = time.monotonic()
        plan = await run_apart(
            "-m", "tests.bench.planning", str(mailbox.root), timeout=PLAN_TIMEOUT
        )
        took = time.monotonic() - started
    finally:
        stop.set()
        opens = await opening
    began, ended = plan["began"], plan["ended"]
    held = [(end - start) / 1e9 for start, _, end in plan["held"]]
    commits = [(end - committing) / 1e9 for _, committing, end in plan["held"]]
    during = [each for each in opens if each.began < ended and each.ended > began]
    lookups = [each.lookup for each in during]
    indexing = [each.indexing for each in during if each.indexed]
    with capsys.disabled():
        print(f"\n  opening mail while an archive of {plan['planned']:,} messages is planned:")
        print(
            f"    the plan took {(ended - began) / 1e9:.2f} s, in {len(held)} transactions that"
            f" held vault.db's write lock for {held[0]:.2f} s, the first, and"
            f" {max(held[1:], default=0):.2f} s at the longest after it, its commits"
            f" {max(commits) * 1000:.0f} ms at the longest, in a process of its own that ran"
            f" {took:.1f} s of the {PLAN_TIMEOUT:g} it may; {versions()}"
        )
        for origin in (Origin.VAULT, Origin.CACHE):
            runs = [each.seconds for each in during if each.origin is origin]
            print(f"    {origin.value:<6} {len(runs):4} opens:     {spread(runs)}")
        print(f"    {len(lookups):4} lookups:           {spread(lookups)}")
        print(f"    {len(indexing):4} of them indexed:  {spread(indexing)}")
    assert plan["planned"] > SIZE * 0.9
    assert indexing, "no open indexed a message while the plan ran"
    assert max(indexing) < INDEX_LIMIT
    assert max(lookups) < LOOKUP_LIMIT
    assert statistics.median(each.seconds for each in during) < TARGET
    assert len(during) >= 50 and len(indexing) >= 10  # Enough of each while the plan ran.
    # A hold long enough that an indexing that waited for the plan would miss INDEX_LIMIT.
    assert max(held) > 2 * INDEX_LIMIT


def test_one_sync_batch_holds_cache_dbs_write_lock_under_500_ms(
    mailbox: Mailbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each batch of new header rows that a sync writes holds ``cache.db``'s write lock for
    under :data:`BATCH_LIMIT`, and so does each transaction of its threading, a batch of rows at
    a time (#241). The sync's other write transactions are reported, by what began them."""
    batches = [each.seconds for each in mailbox.held if each.headers]
    others: dict[str, list[float]] = {}
    for each in mailbox.held:
        if not each.headers:
            others.setdefault(each.by, []).append(each.seconds)
    threads = others.pop(THREADING, [])
    with capsys.disabled():
        print(
            f"\n  a sync of {mailbox.synced:,} messages: how long each write transaction held"
            f" cache.db's write lock; {versions()}"
        )
        print(
            f"    {len(batches):4} batches of up to {DEFAULT_BATCH_SIZE} new header rows:"
            f" {spread(batches)}"
        )
        print(
            f"    {len(threads):4} of threading, up to {conversations.THREAD_BATCH} rows each:"
            f" {spread(threads)}"
        )
        for by, runs in sorted(others.items(), key=lambda item: -max(item[1])):
            print(f"    {len(runs):4} by {by}: longest {max(runs) * 1000:7.2f} ms")
        full = [end - start for generation, start, end in COLLECTIONS if generation == 2]
        print(  # EXPERIMENT (#241)
            f"    EXPERIMENT: {len(COLLECTIONS)} collections in the sync, {len(full)} full,"
            f" the longest full {max(full, default=0) * 1000:.0f} ms"
        )
        for by, start, committing, end in sorted(SYNC_SPANS, key=lambda span: span[1] - span[3])[
            :5
        ]:
            collected, deepest = _collecting_in(start, end)
            print(
                f"    EXPERIMENT: {(end - start) * 1000:7.1f} ms by {by.rsplit('.', 1)[-1]}:"
                f" {(committing - start) * 1000:7.1f} before its COMMIT,"
                f" {(end - committing) * 1000:7.1f} in it; {collected * 1000:6.1f} collecting"
                f" (generation {deepest})"
            )
    assert sum(each.headers for each in mailbox.held) == mailbox.synced  # Each batch was timed.
    assert max(batches) < BATCH_LIMIT
    assert threads, "the sync threaded nothing"
    assert max(threads) < BATCH_LIMIT
