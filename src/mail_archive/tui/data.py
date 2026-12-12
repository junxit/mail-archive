"""The TUI's reads of the header cache and the vault, on a thread of their own (D6).

The UI thread never touches the disk. :class:`MailData` owns one connection to ``cache.db``,
with ``vault.db`` attached (:func:`~mail_archive.core.state.attach_vault`), which only its
thread uses: :meth:`MailData.serve` runs in a Textual thread worker, opens both databases, then
runs each function the UI hands it with :meth:`MailData.call`, one at a time, and hands back
the result. A function is a core one, such as :func:`mail_archive.core.listing.page`, that takes
the connection first.

``vault.db`` is in rollback-journal mode, so a writer's commit, such as an archive job's
(#29), can make a reader wait; on this thread that delays a page, never a key press.

**Checkpoints.** The thread's own writes, the UI state and the index of each message opened,
never checkpoint ``cache.db``'s log: SQLite has the commit that takes the log past 1,000 pages
copy it into the database and flush both before it returns, which kept an opened message's
indexing, and whatever the UI handed the thread next, waiting up to 590 ms on a slow disk
(#439). A thread of its own checkpoints the log every :data:`CHECKPOINT_SECONDS` instead, on a
connection of its own, which holds up neither the thread's reads nor its writes; other
connections, such as a sync's, still checkpoint it as their commits fill it.

**Changes from elsewhere.** :meth:`MailData.changed` tells whether another connection has
committed to either database since it last looked, by ``PRAGMA data_version``: another
process, such as a ``mail-archive sync``, or the TUI's own jobs, which have connections of
their own. The app asks every two seconds, and reads the screen's mail again when it has. A
vault made since the thread opened, as by the TUI's first archive, is attached in place of the
empty stand-in, which counts as a change.

Typical usage example:

    data = MailData(backends.data_dir, config.vault, check_mounts=backends.check_mounts)
    app.run_worker(data.serve, thread=True, exit_on_error=False)
    rows = await data.call(listing.page, source, Scope.ALL)
"""

import asyncio
import concurrent.futures
import contextlib
import queue
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from textual.worker import NoActiveWorker, get_current_worker

from mail_archive.core.db import CACHE, CACHE_FILE, DatabaseError
from mail_archive.core.db import connect as connect_database
from mail_archive.core.state import VAULT_SCHEMA, attach_vault
from mail_archive.core.vault import MARKER, VaultError, _unreachable, archived_accounts, open_vault

#: How often the thread looks up from an empty queue, to see whether it was cancelled.
_POLL_SECONDS = 0.25

#: How often a thread of its own checkpoints ``cache.db``'s log, in seconds: the data thread's
#: writes add about 60 KiB to it for each message opened and indexed (#439).
CHECKPOINT_SECONDS = 30.0


class DataUnavailable(Exception):
    """The mail can't be read: the vault is unreachable, or a database can't be opened."""


class _Request:
    """One function for the thread to run.

    Attributes:
        function: What to run, given the connection first.
        args: Its other arguments.
        future: Where its result goes.
        wanted: Asked just before it runs: False skips it, as when the UI has moved on.
    """

    __slots__ = ("args", "function", "future", "wanted")

    def __init__(
        self,
        function: Callable[..., Any],
        args: tuple[Any, ...],
        wanted: Callable[[], bool] | None,
    ) -> None:
        self.function = function
        self.args = args
        self.future: concurrent.futures.Future[Any] = concurrent.futures.Future()
        self.wanted = wanted


class MailData:
    """The header cache and the vault, read on one thread.

    Attributes:
        data_dir: The app data dir, which holds ``cache.db``.
        vault_root: The vault's directory, from the config file.
        check_mounts: Whether opening the vault reads ``/etc/fstab``, as search does: the run's
            :attr:`~mail_archive.backends.Backends.check_mounts`.
    """

    def __init__(self, data_dir: Path, vault_root: Path, *, check_mounts: bool = True) -> None:
        """Describe what to read. Nothing is opened until :meth:`serve` runs.

        Args:
            data_dir: The app data dir.
            vault_root: The vault's directory.
            check_mounts: Read ``/etc/fstab`` as the vault is opened; False only for the
                demo's own vault (#89).
        """
        self.data_dir = data_dir
        self.vault_root = vault_root
        self.check_mounts = check_mounts
        self._queue: queue.Queue[_Request | None] = queue.Queue()
        self._ready: concurrent.futures.Future[None] = concurrent.futures.Future()
        self._stopped = threading.Event()
        self._busy = threading.Event()
        self._connection: sqlite3.Connection | None = None
        # The vault's attachment, which a vault made since replaces; only the thread uses it.
        self._attachment = ExitStack()
        self._stand_in = True
        self._versions: tuple[int, int] | None = None

    def serve(self) -> None:
        """Open both databases, then run what :meth:`call` hands over until :meth:`stop`.

        This is the thread worker's body. Whatever goes wrong opening the mail goes to
        :meth:`ready`'s waiter, as :class:`DataUnavailable`; whatever a function raises goes
        to its caller. It also ends once its worker is cancelled, as Textual cancels every
        worker when the app stops, however it stops, so that nothing waits on this thread.
        """
        try:
            worker = get_current_worker()
        except NoActiveWorker:  # Run on a thread of its own, as by a test.
            worker = None
        with ExitStack() as stack:
            try:
                cache = self._open(stack)
            except Exception as error:  # Every reason the mail can't be read reaches the UI.
                self._ready.set_exception(DataUnavailable(_why(error)))
                self._fail_waiting()
                return
            stack.enter_context(self._checkpointing())  # Stopped before the connection closes.
            self._ready.set_result(None)
            while not self._stopped.is_set() and not (worker is not None and worker.is_cancelled):
                try:
                    request = self._queue.get(timeout=_POLL_SECONDS)
                except queue.Empty:
                    continue
                if request is None:
                    break
                self._run(cache, request)
        self._fail_waiting()

    def _open(self, stack: ExitStack) -> sqlite3.Connection:
        """Open the cache and attach the vault, as ``mail-archive search`` does.

        Returns:
            The cache's connection, with ``vault.db`` attached.

        Raises:
            VaultError: If the vault can't be reached, or holds mail it has no records of.
        """
        mounts = self.check_mounts
        why = _unreachable(self.vault_root, check_mounts=mounts)
        if why is not None:
            raise VaultError(f"can't read the vault at {self.vault_root}: {why}")
        # As for a vault with mail but no records.
        archived_accounts(self.vault_root, strict=True, check_mounts=mounts)
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        cache = stack.enter_context(
            contextlib.closing(
                connect_database(self.data_dir / CACHE_FILE, CACHE, checkpoints=False)
            )
        )
        stack.enter_context(self._attachment)
        self._attach(cache)
        self._connection = cache
        stack.callback(self._forget_connection)
        return cache

    def _attach(self, cache: sqlite3.Connection) -> None:
        """Attach the vault's ``vault.db``, or the empty stand-in while there is no vault."""
        marked = (self.vault_root / MARKER).is_file()
        vault = open_vault(self.vault_root, check_mounts=self.check_mounts) if marked else None
        self._attachment.enter_context(attach_vault(cache, vault))
        self._stand_in = vault is None
        self._versions = _versions(cache)

    def changed(self, cache: sqlite3.Connection) -> bool:
        """Say whether another connection has written either database since the last look, or
        since they were opened.

        It runs on the thread, through :meth:`call`. A vault made since the thread opened is
        attached in place of the stand-in.

        Args:
            cache: The thread's connection.

        Returns:
            Whether the screen's mail should be read again.

        Raises:
            VaultError: If a vault made since can't be opened.
            sqlite3.Error: If the databases can't be read.
        """
        if self._stand_in and (self.vault_root / MARKER).is_file():
            self._attachment.close()  # Detaches the stand-in.
            try:
                self._attach(cache)
            except Exception:
                # The stand-in again, so that the list reads on; the next look tries again.
                self._attachment.enter_context(attach_vault(cache, None))
                raise
            return True
        versions = _versions(cache)
        before, self._versions = self._versions, versions
        return versions != before

    def _forget_connection(self) -> None:
        """Stop :meth:`stop` interrupting a connection that is closing."""
        self._connection = None

    @contextlib.contextmanager
    def _checkpointing(self) -> Iterator[None]:
        """Checkpoint ``cache.db``'s log on a thread of its own while the block runs, since the
        data thread's commits don't (#439).

        Yields:
            Nothing; the thread stops, and is joined, as the block ends.
        """
        done = threading.Event()
        thread = threading.Thread(
            target=self._checkpoint, args=(done,), name="cache-checkpoints", daemon=True
        )
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join()

    def _checkpoint(self, done: threading.Event) -> None:
        """Checkpoint ``cache.db``'s log every :data:`CHECKPOINT_SECONDS` until told to stop, on
        a connection of its own: a passive checkpoint, which waits for no reader or writer, and
        does nothing when the log holds nothing new. One that fails costs only a longer log, which
        the next, another connection's commit or the last connection's close checkpoints.

        Args:
            done: Set to stop.
        """
        try:
            connection = connect_database(self.data_dir / CACHE_FILE, CACHE)
        except sqlite3.Error, DatabaseError:  # The data thread's own connection reads on.
            return
        with contextlib.closing(connection):
            while not done.wait(CHECKPOINT_SECONDS):
                with contextlib.suppress(sqlite3.Error):
                    connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()

    def _run(self, cache: sqlite3.Connection, request: _Request) -> None:
        """Run one request, unless its caller no longer wants it."""
        if request.wanted is not None and not request.wanted():
            request.future.cancel()
            return
        if not request.future.set_running_or_notify_cancel():
            return
        self._busy.set()
        try:
            result = request.function(cache, *request.args)
        except BaseException as error:  # The caller gets whatever it raised.
            request.future.set_exception(error)
        else:
            request.future.set_result(result)
        finally:
            self._busy.clear()

    def _fail_waiting(self) -> None:
        """Cancel whatever is still queued, once nothing more will run."""
        while True:
            try:
                request = self._queue.get_nowait()
            except queue.Empty:
                return
            if request is not None:
                request.future.cancel()

    async def ready(self) -> None:
        """Wait until the mail is open.

        Raises:
            DataUnavailable: If it can't be opened, saying why.
        """
        await asyncio.wrap_future(self._ready)

    async def call[T](
        self,
        function: Callable[..., T],
        *args: Any,
        wanted: Callable[[], bool] | None = None,
    ) -> T:
        """Run a function on the thread, with the connection first, and wait for its result.

        Args:
            function: What to run, such as :func:`mail_archive.core.listing.page`.
            *args: Its other arguments.
            wanted: Asked on the thread just before it runs: False skips it, and the call
                raises ``asyncio.CancelledError``.

        Returns:
            What it returned.

        Raises:
            DataUnavailable: If the mail couldn't be opened.
            asyncio.CancelledError: If it was skipped, or the thread stopped first.
            Exception: Whatever the function raised.
        """
        await self.ready()
        if self._stopped.is_set():
            raise asyncio.CancelledError
        request = _Request(function, args, wanted)
        self._queue.put(request)
        return await asyncio.wrap_future(request.future)

    @property
    def idle(self) -> bool:
        """Whether nothing is running or waiting to run, as tests wait for."""
        return self._queue.empty() and not self._busy.is_set()

    def stop(self) -> None:
        """Have the thread finish what it is running, interrupting a long query, and close."""
        self._stopped.set()
        self._queue.put(None)
        connection = self._connection
        if connection is not None:
            connection.interrupt()


def _versions(cache: sqlite3.Connection) -> tuple[int, int]:
    """Read both databases' ``data_version``, which changes once another connection commits."""
    return (
        cache.execute("PRAGMA main.data_version").fetchone()[0],
        cache.execute(f"PRAGMA {VAULT_SCHEMA}.data_version").fetchone()[0],
    )


def _why(error: Exception) -> str:
    """Say why the mail couldn't be opened, on one line."""
    if isinstance(error, sqlite3.Error):
        return f"the header cache or vault.db can't be read: {error}"
    return str(error) or type(error).__name__
