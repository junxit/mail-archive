"""Syncing from the TUI: ``ctrl+r`` sweeps every account into the header cache, on a thread
worker (D6), as ``mail-archive sync`` does (:func:`mail_archive.cli._sync_account`).

Each account is swept while holding its sync lock, so the TUI's sync and another process's
never run at once for one account: when another holds it, the TUI says so and leaves that
account to it, whose writes reach the screen through the app's poll of ``data_version``.

With live updates (#13, :mod:`~mail_archive.tui.live`), the sweep borrows the account's
background connection from its watcher, which holds the lock as it lends it; without, it opens a
connection of its own (:func:`locked_session`). An automatic sync, the periodic one, is quiet:
it says nothing when all goes well, nor that another sync holds an account. The TUI's logins,
with live updates or without, also pass over an account whose login its server refused (#112,
#125), and say so themselves, so the sync says nothing of it either. Nor does an automatic sync,
which only live updates start, say a login its server failed only for now, with
``[UNAVAILABLE]``: they say that once a spell, not once a try (#154).

After a complete sweep, still holding the lock and the session, it does what the sync command
does (:func:`mail_archive.cli._after_sweep`), in the same order: it marks the rows of folders
the vault says were renumbered (:func:`~mail_archive.core.links.mark_renumbered`), links
archived mail to the server's by its bytes (:func:`~mail_archive.core.links.link_by_bytes`),
then records which archived messages the server no longer has
(:func:`~mail_archive.core.state.record_server_gone`), which only a complete sweep may do
(D9, invariant 3).

A flag change the sync found, such as one made in webmail, renames the vault file of the copy
whose flags it is, under the vault's lock, so the name follows the server's flags (D2, #9). The
bytes never change. So do the flag changes each account's watcher reads (#400): the live updates
hand it :func:`rename_for_watcher`, which renames as the sync does, on the watcher's thread,
before it lets the account's lock go. Each file takes the flags the header cache holds for its
message as it is renamed, not the flags the sync read (#420).

**Renames owed (#420).** No later sync finds a change the cache holds already, so a rename that
another command's hold on the vault turned away is noted in the cache as owed
(:func:`~mail_archive.core.writes.owe_renames`), and logged, rather than dropped; so is one that
a sync stopped as the app quits had read. Whoever finds the vault free next makes every rename
owed, of every account, never waiting for its lock: the next sync of any account, its sync job's
or its watcher's, each of which looks after every folder sync, or the end of any of the app's
jobs (:func:`rename_owed`), which may be the one that held the vault. Owed renames are kept in
``cache.db``, so they outlast a quit: the next run's first sync makes them.

Sync reads the server only through the read-only session (D9, invariant 7).
"""

import logging
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, closing, contextmanager
from functools import partial
from pathlib import Path

from mail_archive.backends import Backends
from mail_archive.config import Account
from mail_archive.core.db import CACHE, CACHE_FILE, DatabaseError
from mail_archive.core.db import connect as connect_database
from mail_archive.core.imap import ImapError, ImapLoginError, ImapSession
from mail_archive.core.links import Linked, LinkProgress, link_by_bytes, mark_renumbered
from mail_archive.core.logins import UNAVAILABLE, LoginRefused
from mail_archive.core.state import ServerGone, attach_vault, record_server_gone
from mail_archive.core.sync import (
    LOCK_DIR,
    AccountResult,
    FolderStarted,
    HeadersFetched,
    HeadersFetchedAgain,
    SyncAlreadyRunning,
    SyncEvent,
    account_lock,
    sync_account,
)
from mail_archive.core.vault import MARKER, Renamed, VaultBusy, VaultError, open_vault, vault_lock
from mail_archive.core.writes import flags_for_vault, owe_renames, renames_owed
from mail_archive.credentials import CredentialError
from mail_archive.tui.text import count, one_line
from mail_archive.tui.work import Reporter

logger = logging.getLogger(__name__)


class _Stopped(Exception):
    """Raised from sync's progress callback to stop it, as it allows: the cache stays
    consistent."""


#: Where a sync gets an account's session: a context manager that holds the account's sync
#: lock, and raises :class:`~mail_archive.core.sync.SyncAlreadyRunning` if another sync holds it,
#: or :class:`~mail_archive.core.logins.LoginRefused` if the login is refused, as it has said.
type Sessions = Callable[[Account], AbstractContextManager[ImapSession]]


@contextmanager
def locked_session(
    backends: Backends, account: Account, *, log_in: Callable[[], ImapSession] | None = None
) -> Iterator[ImapSession]:
    """Take an account's sync lock, then open a session of its own, to be logged out after.

    Args:
        backends: What the run works on.
        account: The account.
        log_in: How to log in; by default with the account's own password, as
            :attr:`~mail_archive.backends.Backends.open_session` does.

    Yields:
        The session.

    Raises:
        SyncAlreadyRunning: If another sync holds the lock, before anything connects.
        ImapError: If the server can't be reached or refuses the login.
        CredentialError: If the password can't be had.
    """
    with account_lock(backends.data_dir / LOCK_DIR, account.id):
        opened = backends.open_session(account) if log_in is None else log_in()
        with opened as session:
            yield session


def sync(
    reporter: Reporter,
    backends: Backends,
    vault_root: Path,
    accounts: Sequence[Account],
    *,
    sessions: Sessions | None = None,
    quiet: bool = False,
) -> None:
    """Sweep each account, one after another: a job's body.

    Every error it can expect becomes a notification that gives the reason; one account's
    doesn't stop the others.

    Args:
        reporter: The job's reporter.
        backends: What the run works on.
        vault_root: The vault's directory, from the config.
        accounts: The accounts, in the config file's order.
        sessions: Where each account's session comes from; by default
            :func:`locked_session`.
        quiet: Say only what went wrong, and not that another sync holds an account, nor a
            login failed only for now, which live updates say (#154): for an automatic sync.
    """
    if sessions is None:
        sessions = partial(locked_session, backends)
    with closing(connect_database(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        for account in accounts:
            if reporter.stopping:
                return
            name = one_line(account.name) or account.id
            found: list[str] = []
            changes: list[FlagChange] = []
            try:
                with sessions(account) as session:
                    result = sync_account(
                        session,
                        cache,
                        account.id,
                        progress=_shower(reporter, name),
                        flags_changed=partial(_collect, changes),
                    )
                    _rename_for_flags(
                        backends,
                        vault_root,
                        cache,
                        account.id,
                        changes,
                        stopping=partial(_asked_to_stop, reporter),
                    )
                    if result.swept:
                        found = _after_sweep(
                            reporter, backends, vault_root, cache, name, account.id, session
                        )
            except _Stopped:
                # What it read is in the cache, so the next sync won't read it again: the
                # renames it owes wait there, as a busy vault's do (#420).
                _owe(vault_root, cache, account.id, changes, why="the sync stopped")
                reporter.note(f"Sync of {name} stopped; what it found is kept.", "warning")
                return
            except SyncAlreadyRunning:
                if not quiet:
                    reporter.note(
                        f"A sync of {name} is running already, in another mail-archive; what "
                        "it finds shows here as it goes.",
                        "warning",
                    )
                continue
            except LoginRefused:  # Said where it was refused (#112), once.
                continue
            except (ImapError, CredentialError) as error:
                if quiet and isinstance(error, ImapLoginError) and UNAVAILABLE.search(str(error)):
                    continue  # Said by the live updates, once a spell (#154).
                reporter.note(f"Couldn't sync {name}: {error}", "error")
                continue
            _report(reporter, name, result, found, quiet=quiet)


def _shower(reporter: Reporter, name: str) -> Callable[[SyncEvent], None]:
    """Make sync's progress callback: the status bar shows the folder, and a stop raises."""

    def show(event: SyncEvent) -> None:
        if reporter.stopping:
            raise _Stopped
        if isinstance(event, FolderStarted):
            where = f"{event.folder} ({event.number:,} of {event.count:,})"
        elif isinstance(event, HeadersFetched):
            where = f"{event.folder}, {event.fetched:,} of {event.total:,} new"
        elif isinstance(event, HeadersFetchedAgain):
            where = f"{event.folder}, {event.fetched:,} of {event.total:,} headers again"
        else:
            return
        reporter.progress(f"Syncing {name}: {where}")

    return show


def _report(
    reporter: Reporter, name: str, result: AccountResult, found: list[str], *, quiet: bool
) -> None:
    """Say what a sync of an account found, and every failure, as the sync command does.

    Args:
        reporter: The job's reporter.
        name: The account's name, safe to draw.
        result: What the sync did.
        found: What linking and recording after its sweep changed.
        quiet: Say only what went wrong.
    """
    synced = [one for one in result.folders if one.error is None]
    totals = (
        (sum(one.new for one in synced), "new"),
        (sum(one.changed for one in synced), "changed"),
        (sum(one.removed for one in synced), "removed"),
    )
    said = [f"{number:,} {what}" for number, what in totals if number] or ["nothing changed"]
    for one in result.failed:
        reporter.note(f"Couldn't sync {name}'s {one.folder}: {one.error}", "error")
    if result.error is not None:
        reporter.note(f"Sync of {name} stopped: {result.error}; the next sync carries on.", "error")
        return
    if not quiet:
        reporter.note(f"Synced {name}: {'; '.join([', '.join(said), *found])}.")
    if not result.swept and result.incomplete is not None:
        reporter.note(f"{name}: {result.incomplete}", "warning")


#: One message whose flags a sync changed: its folder, UIDVALIDITY, UID and flags now.
type FlagChange = tuple[str, int, int, frozenset[str]]


def _collect(
    changes: list[FlagChange], folder: str, uidvalidity: int, uid: int, flags: frozenset[str]
) -> None:
    """Note a flag change the sync made, for the renames after it.

    Args:
        changes: Where to note it.
        folder: The folder, as the server lists it.
        uidvalidity: Its UIDVALIDITY.
        uid: The message's UID there.
        flags: Its flags now.
    """
    changes.append((folder, uidvalidity, uid, flags))


def _rename_for_flags(
    backends: Backends,
    vault_root: Path,
    cache: sqlite3.Connection,
    account: str,
    changes: Sequence[FlagChange],
    *,
    stopping: Callable[[], bool] | None = None,
) -> None:
    """Rename the vault files of the copies whose flags this sync found changed, and make the
    renames owed since the vault was busy, of every account, each to the flags the header cache
    holds for its message now (D2, #9, #420).

    Nothing is said about it: the names follow the flags, which the sync's own summary counts.
    With no change to rename and none owed, it takes no lock. While another command holds the
    vault, the changes are noted as owed, and logged, for whoever finds it free next; nothing
    waits for its lock. While the vault can't be written, they are logged and left. What is
    written down of each copy stays as it was either way.

    Args:
        backends: What the run works on.
        vault_root: The vault's directory, from the config.
        cache: The header cache.
        account: The account id of ``changes``.
        changes: ``(folder, uidvalidity, uid, flags)`` for each message whose flags changed;
            empty to make only the renames owed.
        stopping: Says whether to stop between two renames, leaving the rest owed; None never
            stops.
    """
    if not (vault_root / MARKER).is_file():
        return
    try:
        renamed = _renamed(backends, vault_root, cache, account, changes, stopping)
    except VaultBusy:
        if changes:
            _owe(vault_root, cache, account, changes)
        return
    except (VaultError, DatabaseError, OSError, sqlite3.Error) as error:
        logger.warning("couldn't write flags into the vault's file names: %s", error)
        return
    if renamed:
        logger.info("renamed %d vault files for their flags", len(renamed))


def _renamed(
    backends: Backends,
    vault_root: Path,
    cache: sqlite3.Connection,
    account: str,
    changes: Sequence[FlagChange],
    stopping: Callable[[], bool] | None,
) -> tuple[Renamed, ...]:
    """Take the vault's lock, failing at once if another command holds it, and rename as
    :func:`_rename_for_flags` says; take nothing when there is nothing to rename.

    Returns:
        What was renamed.

    Raises:
        VaultBusy: If another command holds the vault's lock.
        VaultError: If the vault can't be opened, or is gone.
        DatabaseError: If ``vault.db`` can't be used.
        OSError: If a lock or a file can't be reached.
        sqlite3.Error: If a database can't be read or written.
    """
    if not changes and not renames_owed(cache):
        return ()
    vault = open_vault(vault_root, check_mounts=backends.check_mounts)
    with (
        vault_lock(backends.data_dir / LOCK_DIR, vault),
        closing(vault.open_db()) as vault_db,
        attach_vault(cache, vault),
    ):
        return flags_for_vault(vault, vault_db, cache, account, changes, stopping=stopping)


def _owe(
    vault_root: Path,
    cache: sqlite3.Connection,
    account: str,
    changes: Sequence[FlagChange],
    *,
    why: str = "the vault is in use",
) -> None:
    """Note the renames that changes a sync read owe, for whoever finds the vault free next
    (#420), and log it; a cache that can't be written is logged too, and they are left.

    Args:
        vault_root: The vault's directory, from the config: with no vault, nothing is owed.
        cache: The header cache.
        account: The account id.
        changes: ``(folder, uidvalidity, uid, flags)`` for each message whose flags changed.
        why: Why they aren't made now, for the log.
    """
    if not changes or not (vault_root / MARKER).is_file():
        return
    try:
        owe_renames(cache, account, changes)
    except sqlite3.Error as error:
        logger.warning("couldn't write %s's flags into its vault file names: %s", account, error)
        return
    logger.info(
        "%s, so renaming %s's vault files for their flags waits for the next sync or job that "
        "finds it free",
        why,
        account,
    )


def _asked_to_stop(reporter: Reporter) -> bool:
    """Say whether a job was asked to stop, for renames to stop between two.

    Args:
        reporter: The job's reporter.

    Returns:
        Whether it was.
    """
    return reporter.stopping


def rename_for_watcher(
    backends: Backends, vault_root: Path, account: str, changes: Sequence[FlagChange]
) -> None:
    """Rename the vault files of the copies whose flags a watcher's folder sync found changed,
    as :func:`sync` renames those its sweep finds (D2, #400), and make the renames owed since
    the vault was busy (#420): what the live updates hand each
    :class:`~mail_archive.core.live.AccountWatcher` as ``flags_changed``, which it calls after
    each folder sync, with no changes too.

    The watcher calls it on its own thread (D6), still holding the account's sync lock. It
    reads through a connection to the cache of its own, closed after, rather than the
    watcher's, which lasts as long as the app: attaching the vault leaves a connection's page
    cache large (:func:`~mail_archive.core.state.attach_vault`). While another command holds
    the vault, the changes are owed, as the sync's are, and nothing waits for its lock.

    Args:
        backends: What the run works on.
        vault_root: The vault's directory, from the config.
        account: The account id.
        changes: ``(folder, uidvalidity, uid, flags)`` for each message whose flags changed,
            maybe none.
    """
    _with_a_cache_of_its_own(backends, vault_root, account, changes)


def rename_owed(reporter: Reporter, backends: Backends, vault_root: Path) -> None:
    """Make the renames owed since the vault was busy, if it is free now (#420): what each of
    the app's jobs does on its thread as it ends, since it may be the one that held the vault,
    as a write or an archive does. One asked to stop, as the app quits, leaves them owed, for
    the next run's first sync.

    Args:
        reporter: The job's reporter.
        backends: What the run works on.
        vault_root: The vault's directory, from the config.
    """
    if not reporter.stopping:
        stopping = partial(_asked_to_stop, reporter)
        _with_a_cache_of_its_own(backends, vault_root, "", (), stopping=stopping)


def _with_a_cache_of_its_own(
    backends: Backends,
    vault_root: Path,
    account: str,
    changes: Sequence[FlagChange],
    *,
    stopping: Callable[[], bool] | None = None,
) -> None:
    """Rename as :func:`_rename_for_flags` does, through a connection to the header cache of
    its own, closed after; with no vault, opening nothing.

    Args:
        backends: What the run works on.
        vault_root: The vault's directory, from the config.
        account: The account id of ``changes``.
        changes: ``(folder, uidvalidity, uid, flags)`` for each message whose flags changed.
        stopping: Says whether to stop between two renames; None never stops.
    """
    if not (vault_root / MARKER).is_file():
        return
    try:
        cache = connect_database(backends.data_dir / CACHE_FILE, CACHE)
    except (DatabaseError, sqlite3.Error) as error:
        logger.warning("couldn't write flags into the vault's file names: %s", error)
        return
    with closing(cache):
        _rename_for_flags(backends, vault_root, cache, account, changes, stopping=stopping)


def _after_sweep(
    reporter: Reporter,
    backends: Backends,
    vault_root: Path,
    cache: sqlite3.Connection,
    name: str,
    account: str,
    session: ImapSession,
) -> list[str]:
    """After a complete sweep, link archived mail by its bytes, then record which of the
    account's archived messages the server lacks, as :func:`mail_archive.cli._after_sweep`
    does: with no vault yet, nothing; while another command holds the vault, only the marks of
    renumbered folders, which only the cache holds, and the next sweep does the rest.

    Returns:
        What changed, for the account's summary; its warnings are notes of their own.
    """
    if not (vault_root / MARKER).is_file():
        return []
    linked: Linked | None = None
    gone: ServerGone | None = None

    def show(event: LinkProgress) -> None:
        done, total = event.done, event.total
        reporter.progress(
            f"Syncing {name}: matching archived mail by its bytes, {done:,}/{total:,}"
        )

    try:
        vault = open_vault(vault_root, check_mounts=backends.check_mounts)
        with attach_vault(cache, vault):
            # Before the vault's lock, which another command may hold: it writes only the
            # cache, and keeps mail that only the vault can tell was renumbered unknown.
            mark_renumbered(cache, account)
        with vault_lock(backends.data_dir / LOCK_DIR, vault), closing(vault.open_db()) as vault_db:
            with attach_vault(cache, vault):
                try:
                    linked = link_by_bytes(session, cache, vault_db, account, progress=show)
                except ImapError as error:
                    reporter.note(
                        f"{name}: couldn't match archived mail to the server's by its bytes: "
                        f"{error}; the next sync tries again",
                        "warning",
                    )
                gone = record_server_gone(cache, vault_db, account)
    except VaultBusy:
        logger.info(
            "the vault is in use, so matching %s's archived mail to the server's, and recording "
            "what has left it, wait for the next sync",
            account,
        )
        return []
    except (VaultError, DatabaseError, sqlite3.Error) as error:
        reporter.note(
            f"{name}: couldn't match archived mail to the server's, or record which archived "
            f"messages the server no longer has: {error}",
            "warning",
        )
        return []
    said = []
    if linked is not None:
        for folder, why in linked.skipped:
            reporter.note(
                f"{name}: couldn't fetch mail of {folder} to match archived mail by its bytes: "
                f"{why}",
                "warning",
            )
        if linked.copies:
            said.append(
                f"found {count(linked.copies, 'archived message')} on the server by "
                f"{'its' if linked.copies == 1 else 'their'} bytes, under another UID or in "
                "another folder"
            )
    if gone is not None and gone.gone:
        verb = "is" if gone.gone == 1 else "are"
        said.append(
            f"{count(gone.gone, 'archived message')} {verb} no longer on the server, so "
            f"{'it is' if gone.gone == 1 else 'they are'} only in your vault now"
        )
    if gone is not None and gone.back:
        verb = "is" if gone.back == 1 else "are"
        said.append(f"{count(gone.back, 'archived message')} {verb} on the server again")
    return said
