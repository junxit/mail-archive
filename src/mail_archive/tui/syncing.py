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
before it lets the account's lock go. While another command holds the vault the renames are
logged and dropped: the name waits for a later flag change of that message, since no later sync
finds this one changed, and ``doctor`` compares no name with its flags.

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
from mail_archive.core.vault import MARKER, VaultBusy, VaultError, open_vault, vault_lock
from mail_archive.core.writes import flags_for_vault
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
                    _rename_for_flags(backends, vault_root, cache, account.id, changes)
                    if result.swept:
                        found = _after_sweep(
                            reporter, backends, vault_root, cache, name, account.id, session
                        )
            except _Stopped:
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
) -> None:
    """Rename the vault files of the copies whose flags this sync found changed (D2, #9).

    Nothing is said about it: the names follow the flags, which the sync's own summary counts.
    While another command holds the vault, or the vault can't be written, the renames wait for
    a later flag change; what is written down of each copy stays as it was either way.

    Args:
        backends: What the run works on.
        vault_root: The vault's directory, from the config.
        cache: The header cache.
        account: The account id.
        changes: ``(folder, uidvalidity, uid, flags)`` for each message whose flags changed.
    """
    if not changes or not (vault_root / MARKER).is_file():
        return
    try:
        vault = open_vault(vault_root, check_mounts=backends.check_mounts)
        with (
            vault_lock(backends.data_dir / LOCK_DIR, vault),
            closing(vault.open_db()) as vault_db,
            attach_vault(cache, vault),
        ):
            renamed = flags_for_vault(vault, vault_db, cache, account, changes)
    except VaultBusy:
        logger.info(
            "the vault is in use, so the names of %s's vault files wait for a later flag change",
            account,
        )
        return
    except (VaultError, DatabaseError, OSError, sqlite3.Error) as error:
        logger.warning("couldn't write %s's flags into its vault file names: %s", account, error)
        return
    if renamed:
        logger.info("renamed %d of %s's vault files for their flags", len(renamed), account)


def rename_for_watcher(
    backends: Backends, vault_root: Path, account: str, changes: Sequence[FlagChange]
) -> None:
    """Rename the vault files of the copies whose flags a watcher's folder sync found changed,
    as :func:`sync` renames those its sweep finds (D2, #400): what the live updates hand each
    :class:`~mail_archive.core.live.AccountWatcher` as ``flags_changed``.

    The watcher calls it on its own thread (D6), still holding the account's sync lock, so that
    no later sync, which can read a newer change, renames first. It reads through a connection
    to the cache of its own, closed after, rather than the watcher's, which lasts as long as
    the app: attaching the vault leaves a connection's page cache large
    (:func:`~mail_archive.core.state.attach_vault`). While another command holds the vault,
    the renames are logged and dropped, as the sync's are, and nothing waits for its lock.

    Args:
        backends: What the run works on.
        vault_root: The vault's directory, from the config.
        account: The account id.
        changes: ``(folder, uidvalidity, uid, flags)`` for each message whose flags changed.
    """
    if not changes or not (vault_root / MARKER).is_file():
        return
    try:
        cache = connect_database(backends.data_dir / CACHE_FILE, CACHE)
    except (DatabaseError, sqlite3.Error) as error:
        logger.warning("couldn't write %s's flags into its vault file names: %s", account, error)
        return
    with closing(cache):
        _rename_for_flags(backends, vault_root, cache, account, changes)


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
