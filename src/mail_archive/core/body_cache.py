"""The On Demand cache: messages the reader fetched from a server, kept in ``bodies/`` (D7).

A message that isn't in the vault is fetched when it is opened
(:mod:`mail_archive.core.opening`), and its bytes are kept here, in the app data dir, so that
opening it again needs no server.

**Never a vault copy.** Nothing that works out where mail lives reads this directory:
:mod:`~mail_archive.core.state`, the vault and the jobs know nothing of it, and evicting a
file loses nothing that the server doesn't have. A message only here is server only (☁).

**Eviction.** Least recently used first, once the files hold more than the limit: 500 MB by
default, the ``body_cache_mb`` setting. Opening a cached message counts as a use, which sets
its file's modification time to now. A message bigger than the limit isn't kept.

**Files.** One per message, named by the sha256 of its account, folder, UIDVALIDITY and UID,
so a name says nothing about the mail. Each is written under a temporary name, then renamed
into place, readable by the user alone, in a directory only the user can enter.

Typical usage example:

    bodies = BodyCache(data_dir / BODIES_DIR, limit=config.body_cache_bytes)
    raw = bodies.get("work", "INBOX", 7, 42)
    if raw is None:
        raw = fetch(...)
        bodies.put("work", "INBOX", 7, 42, raw)
"""

import hashlib
import logging
import os
import re
import secrets
import threading
from pathlib import Path

from mail_archive.core.vault import read_file

logger = logging.getLogger(__name__)

#: The cache's directory, in the app data dir.
BODIES_DIR = "bodies"

#: How much the cache holds by default, in bytes: 500 MB.
DEFAULT_LIMIT = 500 * 1000 * 1000

#: A cached message's file name, and one being written.
_NAME = re.compile(r"[0-9a-f]{64}\.eml")
_TEMPORARY = re.compile(r"\.tmp-[0-9a-f]{16}")


class BodyCache:
    """The On Demand cache, in one directory.

    One object may be used from several threads: writes and evictions take turns.

    Attributes:
        directory: The cache's directory, made when the first message is kept.
        limit: The most bytes its files hold; 0 keeps nothing.
    """

    def __init__(self, directory: Path, *, limit: int = DEFAULT_LIMIT) -> None:
        """Describe the cache. Nothing is read or made until it is used.

        Args:
            directory: Its directory, ``<data dir>/bodies``.
            limit: The most bytes its files hold.
        """
        self.directory = directory
        self.limit = limit
        self._lock = threading.Lock()
        self._total: int | None = None

    def path(self, account: str, folder: str, uidvalidity: int, uid: int) -> Path:
        """Name a message's file: the sha256 of where it was fetched from.

        Args:
            account: The account id.
            folder: The server folder, as sync lists it.
            uidvalidity: The folder's UIDVALIDITY.
            uid: The message's UID.

        Returns:
            The file's path, whether it exists or not.
        """
        key = "\0".join((account, folder, str(uidvalidity), str(uid)))
        digest = hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()
        return self.directory / f"{digest}.eml"

    def get(self, account: str, folder: str, uidvalidity: int, uid: int) -> bytes | None:
        """Read a cached message, and count it as used.

        Args:
            account: The account id.
            folder: The server folder.
            uidvalidity: The folder's UIDVALIDITY.
            uid: The message's UID.

        Returns:
            Its bytes, or None when it isn't cached or can't be read.
        """
        path = self.path(account, folder, uidvalidity, uid)
        try:
            data = read_file(path)
        except FileNotFoundError:
            return None
        except OSError as error:
            logger.warning("a cached message couldn't be read: %s", error.strerror or error)
            return None
        try:
            os.utime(path)
        except OSError:  # Evicted meanwhile, or read-only: it was read all the same.
            pass
        return data

    def put(self, account: str, folder: str, uidvalidity: int, uid: int, data: bytes) -> bool:
        """Keep a fetched message, then evict the least recently used past the limit.

        Args:
            account: The account id.
            folder: The server folder.
            uidvalidity: The folder's UIDVALIDITY.
            uid: The message's UID.
            data: Its bytes, as the server sent them.

        Returns:
            Whether it was kept: not when it is bigger than the limit, or can't be written.
        """
        if len(data) > self.limit:
            return False
        path = self.path(account, folder, uidvalidity, uid)
        with self._lock:
            temporary = self.directory / f".tmp-{secrets.token_hex(8)}"
            try:
                self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                with os.fdopen(os.open(temporary, flags, 0o600), "wb") as file:
                    file.write(data)
                os.replace(temporary, path)
            except OSError as error:
                temporary.unlink(missing_ok=True)
                logger.warning("a fetched message couldn't be cached: %s", error.strerror or error)
                return False
            self._total = None if self._total is None else self._total + len(data)
            self._evict()
        return True

    def size(self) -> int:
        """Add up the cache's files, in bytes."""
        return sum(size for _, size, _ in self._entries())

    def _entries(self) -> list[tuple[Path, int, float]]:
        """List the cache's files: each one's path, size and last use. Nothing else in the
        directory is listed, so nothing else is ever evicted."""
        found = []
        try:
            entries = list(os.scandir(self.directory))
        except FileNotFoundError:
            return []
        for entry in entries:
            if not (_NAME.fullmatch(entry.name) or _TEMPORARY.fullmatch(entry.name)):
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                info = entry.stat(follow_symlinks=False)
            except OSError:  # Gone meanwhile.
                continue
            found.append((Path(entry.path), info.st_size, info.st_mtime))
        return found

    def _evict(self) -> None:
        """Remove the least recently used files until the rest fit the limit. Called with the
        lock held; the total is counted again from the files whenever it isn't known, or past
        the limit, so another process's files count too."""
        if self._total is not None and self._total <= self.limit:
            return
        entries = sorted(self._entries(), key=lambda entry: entry[2])
        total = sum(size for _, size, _ in entries)
        for path, size, _ in entries:
            if total <= self.limit:
                break
            try:
                path.unlink()
            except FileNotFoundError:  # Another process evicted it.
                pass
            except OSError as error:
                logger.warning("a cached message couldn't be evicted: %s", error.strerror or error)
                continue
            total -= size
        self._total = total
