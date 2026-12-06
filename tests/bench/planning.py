"""An archive plan, in a process of its own, for the benchmark in
:mod:`tests.bench.test_locks_bench` (#166).

It plans as ``mail-archive archive`` plans beside the TUI: an archive of every message of the
account that the vault lacks, through :func:`~mail_archive.core.jobs.start_archive`, whose
transactions each hold ``vault.db``'s write lock from their ``BEGIN IMMEDIATE`` to their
``COMMIT``: the selection and the first of the items it journals, then the rest of them a batch
at a time (#241). In a process of its own, the plan never takes the GIL from the benchmark's
opens, so what they wait for is the lock.

Usage: ``python -m tests.bench.planning ROOT``, where ROOT holds ``cache.db`` and the vault at
``vault/``. It prints one line of JSON: when the plan began and ended, and each of its
transactions' hold of the write lock, by :func:`now`; and how many messages it planned.
"""

import json
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.jobs import start_archive
from mail_archive.core.vault import open_vault
from tests.archiving import ACCOUNT


def now() -> int:
    """Read the system's monotonic clock, which every process reads alike.

    Returns:
        Nanoseconds since some moment before the system started.
    """
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC)


class Holds:
    """``vault.db``'s connection, for the plan to write through, which notes each write
    transaction's hold of the write lock: from its ``BEGIN IMMEDIATE`` returning, the lock taken,
    to its ``COMMIT`` or ``ROLLBACK`` returning, which lets a rollback journal's lock go, and
    when that ``COMMIT`` began, since a rollback journal's commit keeps readers out too.
    Everything else passes through to the connection.

    Attributes:
        held: Each transaction's hold: when it took the lock, when its ``COMMIT`` began, and
            when it let the lock go, by :func:`now`, in order.
    """

    def __init__(self, connection: sqlite3.Connection) -> None:
        """Time the transactions on a connection.

        Args:
            connection: The connection, from :meth:`~mail_archive.core.vault.Vault.open_db`.
        """
        self._connection = connection
        self._began: int | None = None
        self.held: list[tuple[int, int, int]] = []

    def __getattr__(self, name: str) -> Any:
        """Pass anything else through to the connection."""
        return getattr(self._connection, name)

    def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
        """Run a statement, noting when a transaction takes the lock and when it lets it go."""
        ending = now()
        cursor = self._connection.execute(sql, *args)
        if sql == "BEGIN IMMEDIATE":
            self._began = now()
        elif sql in {"COMMIT", "ROLLBACK"} and self._began is not None:
            self.held.append((self._began, ending, now()))
            self._began = None
        return cursor


#: EXPERIMENT (#241), removed before review: each way to plan, by name, as JOURNAL_BATCH and
#: the PRAGMAs set on vault.db's connection first.
WAYS = {
    "batches-of-5000": (5_000, ()),
    "batches-of-25000-cache-32m": (25_000, ("PRAGMA cache_size = -32768",)),
    "one-without-spill": (10**9, ("PRAGMA cache_spill = OFF",)),
    "one-as-before": (10**9, ()),
}


def main(argv: list[str]) -> int:
    """Plan the archive, and print when it and each of its transactions began and ended, and
    how many messages it planned.

    Args:
        argv: The directory that holds ``cache.db`` and the vault.

    Returns:
        0 once it has printed them.
    """
    root = Path(argv[0])
    vault = open_vault(root / "vault")
    with closing(connect(root / CACHE_FILE, CACHE)) as cache, closing(vault.open_db()) as db:
        if len(argv) > 1:  # EXPERIMENT (#241)
            from mail_archive.core import jobs

            jobs.JOURNAL_BATCH, pragmas = WAYS[argv[1]]
            for pragma in pragmas:
                db.execute(pragma)
        holds = Holds(db)
        began = now()
        plan = start_archive(vault, holds, cache, ACCOUNT)  # type: ignore[arg-type]
        ended = now()
    print(json.dumps({"began": began, "ended": ended, "held": holds.held, "planned": plan.pending}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
