"""Lock files that keep two runs of the same work apart, across threads and processes.

Sync holds one per account (:func:`mail_archive.core.sync.account_lock`), and the commands that
write to the vault hold one per vault (:func:`mail_archive.core.vault.vault_lock`). Both live in
the app data dir's ``locks/``, which is always on a local disk, even when the vault isn't.

Typical usage example:

    with hold_lock(lock_dir / "work.lock", SyncAlreadyRunning("a sync is running")):
        ...
"""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import filelock


@contextmanager
def hold_lock(path: Path, busy: Exception) -> Iterator[None]:
    """Hold a lock file for a block, or fail at once if someone else holds it.

    The file is locked with ``flock`` through filelock, so the lock holds across processes and
    threads, and the system releases it if the process dies. The file itself stays, empty, for
    the next holder. Where the file system has no ``flock``, taking the lock fails: filelock's
    fallback, a soft lock, would outlive a crash and block every later run.

    Args:
        path: The lock file. Its directory is created, for this user only, if it doesn't exist.
        busy: What to raise when someone else holds the lock.

    Yields:
        Nothing; the lock is held until the block ends.

    Raises:
        Exception: ``busy``, if the lock is held.
        OSError: If the lock can't be taken, as where the file system has no ``flock``.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = filelock.FileLock(path, mode=0o600, fallback_to_soft=False)
    try:
        lock.acquire(blocking=False)
    except filelock.Timeout:
        raise busy from None
    try:
        yield
    finally:
        lock.release()
