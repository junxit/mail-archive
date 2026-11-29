"""An archive plan, in a process of its own, for the benchmark in
:mod:`tests.bench.test_locks_bench` (#166).

It plans as ``mail-archive archive`` plans beside the TUI: an archive of every message of the
account that the vault lacks, through :func:`~mail_archive.core.jobs.start_archive`, whose one
transaction holds ``vault.db``'s write lock from its ``BEGIN IMMEDIATE`` to its ``COMMIT``. In a
process of its own, the plan never takes the GIL from the benchmark's opens, so what they wait
for is the lock.

Usage: ``python -m tests.bench.planning ROOT``, where ROOT holds ``cache.db`` and the vault at
``vault/``. It prints one line of JSON: when the plan began and ended, by :func:`now`, and how
many messages it planned.
"""

import json
import sys
import time
from contextlib import closing
from pathlib import Path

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


def main(argv: list[str]) -> int:
    """Plan the archive, and print when it began and ended, and how many messages it planned.

    Args:
        argv: The directory that holds ``cache.db`` and the vault.

    Returns:
        0 once it has printed them.
    """
    root = Path(argv[0])
    vault = open_vault(root / "vault")
    with closing(connect(root / CACHE_FILE, CACHE)) as cache, closing(vault.open_db()) as db:
        began = now()
        plan = start_archive(vault, db, cache, ACCOUNT)
        ended = now()
    print(json.dumps({"began": began, "ended": ended, "planned": plan.pending}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
