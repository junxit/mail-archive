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
  opened as the reader bench opens it, on a connection that, as the TUI's data thread's, leaves
  checkpointing ``cache.db``'s log to another (#439), and each open's lookup and indexing are
  timed apart. Each of the plan's commits flushes ``vault.db`` to the disk, which on a slow disk
  keeps a lookup, or an indexing's commit, waiting as long: the bounds allow for that time,
  which is the disk's (#439).
- **A sync batch.** The mailbox's sync is timed as it is made, on a connection of its own: how
  long each write transaction holds ``cache.db``'s write lock (:class:`Holds`), which is as long
  as an opened message's indexing can wait behind it. The batches of new header rows are
  bounded, and so are those of :func:`~mail_archive.core.conversations.update`, which threads
  each folder's new mail once the folder is synced, a batch of rows a transaction (#241); the
  sync's other transactions are reported by what began them.

The benches time locks, not the process they run in. The mailbox's sync runs with the garbage
collector off: a full collection walked the bench session and the fake server's mail, which no
real sync's process holds, for 0.54 to 0.66 s on CI, and inside one of the sync's transactions it
took that transaction past :data:`BATCH_LIMIT`; with only the session frozen, the server's mail,
parsed as the sync fetches it, still made one of them 0.3 s. Then what the process holds is
frozen out of the collector's way until the module ends, as the app's is (#115), so that no
collection of it pauses an open, and the mailbox's writes are flushed to the disk, so that the
plan's commits don't wait for them.

CI's bench job runs them (``uv run pytest -m bench``).
"""

import asyncio
import contextlib
import gc
import os
import sqlite3
import statistics
import sys
import threading
import time
from collections.abc import Iterable, Iterator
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
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.generator import AccountShape
from tests.archiving import ACCOUNT, archive, generated_server
from tests.bench.planning import now
from tests.bench.tooling import run_apart, versions

pytestmark = pytest.mark.bench

#: How many messages the mailbox holds.
SIZE = 50_000

#: How many are archived before the plan, and how many fetched into the On Demand cache.
ARCHIVED = 300
CACHED = 100

#: The reader's bound on an open (#8), here on the median open while the plan runs, which took
#: 3.5 to 3.6 ms on CI's runners.
TARGET = 0.100

#: The bound on the longest an open's indexing takes while the plan runs, but for any time one of
#: the plan's commits was under way: on CI's runners 5 to 25 ms at the longest in all but four
#: of 73 bench jobs (#439). An indexing that waited for the plan, as before #113, takes what is
#: left of it: with ``index_body()`` back in ``transaction()``, 531 ms on CI and 0.73 to 1.03 s on
#: a slow disk (#439's probes), and 1.48 s on a Mac, 1.76 s with the plan in batches too (#241),
#: each of which takes the lock before the waiting indexing tries for it again.
#:
#: Those four, 104 to 134 ms, came of the runner's disk, as #439's probes found. The commit that
#: took ``cache.db``'s log past 1,000 pages checkpointed it, flushing the log and the database to
#: the disk: up to 15 ms on most runners, and up to 590 ms on a slow disk, which the TUI's data
#: thread paid too, so neither checkpoints now (:func:`open_until`). And on a slow disk an
#: indexing's commit waits while one of the plan's commits flushes ``vault.db``, as long as it
#: does, 54 to 286 ms beside commits of 57 to 390 ms: time that isn't counted.
INDEX_LIMIT = 0.100

#: The bound on the longest an open's lookup takes while the plan runs: the reader's bound on an
#: open (:data:`TARGET`). A lookup reads ``vault.db``, so it waits while the plan holds its
#: EXCLUSIVE lock, then until SQLite's busy handler tries again, 1, 3, 8, 18, 33, 53, 78, 103,
#: 128 and 178 ms into a wait. Before #241 the plan journaled every item in one transaction,
#: which outgrew its page cache and took that lock from then to its commit: 179 ms on CI's
#: runners in each of three bench jobs, holds of 0.5 to 0.6 s. Journaled a batch at a time,
#: no transaction outgrows it, and a lookup waits only for a commit: on CI, 1.2 to 8.4 ms at
#: the longest, the commits 1 to 6 ms each, where the plan in one transaction kept one waiting
#: 229 ms on the same runner.
#:
#: On a slow disk the plan's commits take up to 400 ms, and the lookups waiting for them up to
#: 730 ms, spending 57 to 99% of it while one of them was under way, of each over this bound
#: (#439's probes). A lookup kept waiting by a transaction that holds the lock outside its
#: commit, as before #241, waits while none is: 1 to 28% of it inside one, 179 to 329 ms in all.
#: So a lookup over this bound passes if more than :data:`STALLED` of it was spent while one of
#: the plan's commits was under way.
LOOKUP_LIMIT = TARGET

#: The share of a lookup over :data:`LOOKUP_LIMIT` that must have been spent while one of the
#: plan's commits was under way for the lookup to pass, as waiting for the disk, not the lock.
STALLED = 0.5

#: The bound on the longest a batch of new header rows holds ``cache.db``'s write lock: on CI's
#: runners 112 to 139 ms at the longest, 45 to 53 ms at the median, in three bench jobs. On a
#: Mac, batches ten times as big, 5,000 rows, held it for 0.53 s at the median and 1.24 s at
#: the longest. A transaction of the sync's threading is bounded alike (#241): one per folder,
#: before it, held the lock 1.36 to 1.67 s at the longest on CI's runners; one per 500 rows,
#: 18 to 22 ms at the median, 53 to 61 ms at p95, and 96 ms at the longest on a slow runner.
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
        self._began = None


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
def mailbox(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Mailbox]:
    """Make the mailbox once for the module, timing its sync's write transactions; then freeze
    what the process holds out of the garbage collector's way until the module ends, as the app
    freezes what it holds once it has started (#115). The module docstring says why.

    Yields:
        The mailbox.
    """
    root = tmp_path_factory.mktemp("locks-bench")
    server, _ = generated_server(AccountShape.IMAP, seed=166, size=SIZE)
    made = _make_mailbox(root, server)
    gc.collect()
    gc.freeze()
    try:
        yield made
    finally:
        gc.unfreeze()


def _make_mailbox(root: Path, server: FakeImapServer) -> Mailbox:
    """Make the mailbox in a directory, from the fake server that holds its mail: its sync with
    the garbage collector off, and its writes flushed to the disk at the end.

    Args:
        root: The directory.
        server: The fake server.

    Returns:
        The mailbox.
    """
    vault = open_vault(root / "vault", create=True)
    bodies = BodyCache(root / "bodies")
    with closing(connect(root / CACHE_FILE, CACHE)) as cache, closing(vault.open_db()) as db:
        gc.disable()
        try:
            with closing(Holds(cache, root / CACHE_FILE)) as holds, server.connect() as session:
                synced = sync_account(session, holds, ACCOUNT)  # type: ignore[arg-type]
        finally:
            gc.enable()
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
    os.sync()  # The last connection's close has checkpointed cache.db's log.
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
    read and laid out, and the first time indexed for search on that connection, which, as the
    data thread's, leaves checkpointing ``cache.db``'s log to another connection (#439).

    Args:
        stop: Set to stop.
        mailbox: The mailbox.

    Returns:
        Each open.
    """
    opens = []
    rows = [(VAULT, Origin.VAULT, mailbox.archived), (SERVER, Origin.CACHE, mailbox.cached)]
    with closing(connect(mailbox.root / CACHE_FILE, CACHE, checkpoints=False)) as cache:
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


def committing(began: int, ended: int, commits: list[tuple[int, int]]) -> float:
    """How long one of the plan's commits was under way between two moments.

    Args:
        began: The first moment, by :func:`~tests.bench.planning.now`.
        ended: The second.
        commits: When each of the plan's commits began and ended, by the same clock, one after
            another.

    Returns:
        The time, in seconds.
    """
    return sum(max(0, min(ended, end) - max(began, start)) for start, end in commits) / 1e9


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


async def test_an_opened_messages_indexing_never_waits_for_an_archive_plan(
    mailbox: Mailbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """While a plan of all the vault lacks holds ``vault.db``'s write lock, a transaction at a
    time, in a process of its own, mail opens in under 100 ms at the median; an open's indexing,
    which locks ``cache.db`` alone, never waits for the plan, taking under :data:`INDEX_LIMIT` at
    the longest but for any time one of the plan's commits was under way; and its lookup, which
    reads ``vault.db``, waits only while one of the plan's transactions commits, taking under
    :data:`LOOKUP_LIMIT`, or longer only if most of it was spent while one did, as on a slow
    disk (#439)."""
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
    windows = [(start, end) for _, start, end in plan["held"]]
    commits = [(end - start) / 1e9 for start, end in windows]
    during = [each for each in opens if each.began < ended and each.ended > began]
    lookups = [each.lookup for each in during]
    indexed = [each for each in during if each.indexed]
    indexing = [each.indexing for each in indexed]
    outside = [each.indexing - committing(each.read, each.ended, windows) for each in indexed]
    long = [
        (each.lookup, committing(each.began, each.looked_up, windows) / each.lookup)
        for each in during
        if each.lookup >= LOOKUP_LIMIT
    ]
    said = ", ".join(f"{spent * 1000:.1f} ms ({share:.0%})" for spent, share in long)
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
        if long:
            print(
                f"         over {LOOKUP_LIMIT * 1000:g} ms, with the share spent while one of"
                f" the plan's commits was under way: {said}"
            )
        print(f"    {len(indexing):4} of them indexed:  {spread(indexing)}")
        print(f"         but for the plan's commits: {spread(outside)}")
    assert plan["planned"] > SIZE * 0.9
    assert indexing, "no open indexed a message while the plan ran"
    assert max(outside) < INDEX_LIMIT
    assert all(share > STALLED for _, share in long), said
    assert statistics.median(each.seconds for each in during) < TARGET
    assert len(during) >= 50 and len(indexing) >= 10  # Enough of each while the plan ran.
    # Long enough that an indexing that waited for the plan would miss INDEX_LIMIT: one that
    # wants vault.db's write lock waits through all its batches (INDEX_LIMIT's comment).
    assert ended - began > 2 * INDEX_LIMIT * 1e9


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
    assert sum(each.headers for each in mailbox.held) == mailbox.synced  # Each batch was timed.
    assert max(batches) < BATCH_LIMIT
    assert threads, "the sync threaded nothing"
    assert max(threads) < BATCH_LIMIT
