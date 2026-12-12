"""Archiving from the TUI: ``e`` saves a message, a selection, a folder or an account to the
vault, through #4's job runner, on a thread worker (D6).

It does what ``mail-archive archive`` does (:func:`mail_archive.cli._archive`), with its
progress in the status bar and what it did in notifications:

1. Under the vault's lock, which it takes for each account in turn (below), and only while the
   config file still lists the account, it journals the messages to archive
   (:func:`~mail_archive.core.jobs.start_archive`): those on the server
   at the last sync, not in the vault yet, and not removed from it (#124). A Gmail view, such
   as INBOX or a label, is archived by its rows' ids, since Gmail's mail is archived from All
   Mail (D2), and is a folder's archive all the same, so it leaves removed mail alone; ``e``
   on a message or a selection archives by hand, which saves removed mail again.
2. It archives them through the read-only session
   (:func:`~mail_archive.core.jobs.run_archive`), which stops between batches once the job is
   asked to stop. A stopped job is cancelled; what it archived stays archived, and the next
   ``e`` on the same mail journals the rest in a new job, so nothing is archived twice.
3. Outside the lock, it indexes what it archived for search, unless the job was asked to stop,
   which stops the indexing too, after its batch; the next archive or search indexes the rest.

**A refused login (#151).** The session comes from the app's :class:`Logins`, the run's one
:class:`~mail_archive.core.logins.RefusedLogins` (``Logins`` in :mod:`mail_archive.tui.live`),
which the reader and the syncs log in through as well: a server may lock an account that fails
to log in again and again, so a password it refused isn't tried again on its own. Before each
account is journaled, the archive asks whether a login would be refused without being tried;
if it would, that account is left out, with no login and nothing written, and the archive's own
note says so and which key tries the account again. The note doesn't repeat what the refusal's
own notification said. A login refused when the archive makes it, whether the server refuses it
now or another job recorded a refusal meanwhile, stops that account the same way, after its
messages were journaled; the next archive takes that job up.

**The vault's lock (#320).** Asking whether a login would be refused waits for the answer of a
login of the account on its way (#239), so the archive asks before it takes the lock, which it
takes for each account in turn rather than once for them all. Its login, made under the lock,
doesn't wait for the account's turn: if another login of the account set off since it asked, as
a watcher's reconnection may, its own isn't sent, and the archive lets the lock go, asks again,
which waits for that login's answer, and journals again, which resumes the job it made. So no
wait for another login's answer is under the lock, and a command started meanwhile that needs
the vault, such as a restore from the vault bin, isn't turned away as busy. Another command can
take the lock between two accounts, though: the archive then stops there, as one that finds the
vault busy as it starts does.

Nothing here can change a server: the session is read-only (D9, invariant 7).
"""

import logging
import sqlite3
from collections.abc import Collection, Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from textual.message import Message

from mail_archive.backends import Backends
from mail_archive.config import Account, Config, ConfigError, load_config
from mail_archive.core import conversations, listing
from mail_archive.core.db import CACHE, CACHE_FILE, DatabaseError
from mail_archive.core.db import connect as connect_database
from mail_archive.core.imap import ImapError, ImapSession
from mail_archive.core.jobs import (
    BATCH_SIZE,
    ArchivePlan,
    ArchiveProgress,
    ArchiveResult,
    JobState,
    run_archive,
    start_archive,
)
from mail_archive.core.listing import Source
from mail_archive.core.logins import LoginInFlight, LoginRefused
from mail_archive.core.mime import read_document
from mail_archive.core.search import BodyText, IndexProgress, index_vault
from mail_archive.core.state import attach_vault
from mail_archive.core.sync import LOCK_DIR
from mail_archive.core.vault import MARKER, Vault, VaultBusy, VaultError, open_vault, vault_lock
from mail_archive.credentials import CredentialError
from mail_archive.tui.text import count, one_line, size
from mail_archive.tui.work import Reporter, Severity

logger = logging.getLogger(__name__)


class _Stopped(Exception):
    """Raised from indexing's progress callback to stop it, between its batches."""


class IndexFailed(Message):
    """The indexing job couldn't index the archived mail, other than by being stopped: so it
    doesn't count as run, and the app tries it again (#131).

    Attributes:
        text: Why, safe to draw on one line.
    """

    def __init__(self, text: str) -> None:
        """Make the message.

        Args:
            text: Why it failed.
        """
        super().__init__()
        self.text = text


class Logins(Protocol):
    """How an archive logs in to an account's server, whether a refused login stops it before
    it writes, and what it says then: the app's :class:`~mail_archive.tui.live.Logins`, which
    holds the run's one :class:`~mail_archive.core.logins.RefusedLogins` (#151). Every method
    runs on the job's thread, never the UI's (D6).
    """

    def refuses(self, account: Account) -> bool:
        """Whether :meth:`log_in` would be refused without logging in.

        Args:
            account: The account.

        Returns:
            True if the server refused the password the account would log in with now.

        Raises:
            CredentialError: If the account's password can't be read.
        """
        ...

    def problem(self, account: str) -> str:
        """Say that a refused login stops work on an account, and which key tries it again,
        without quoting the server, which the refusal's own notification did.

        Args:
            account: The account id.

        Returns:
            The words, for a note to put through ``safe_line()`` (D20).
        """
        ...

    def log_in(self, account: Account, *, waits: bool = True) -> ImapSession:
        """Log in to an account's server, read-only, unless the server refused the same
        password before.

        Args:
            account: The account.
            waits: Wait for the account's turn while another login of it is on its way; the
                archive's, made under the vault's lock, doesn't (#320).

        Returns:
            The session, to be used in a ``with`` block.

        Raises:
            LoginRefused: If the server refuses the login, now or before, as said then.
            LoginInFlight: If it doesn't wait, and another login of the account is on its way,
                so that it wasn't sent (#320).
            ImapError: If the server can't be reached, or fails the login only for now.
            CredentialError: If the account's password can't be read.
        """
        ...


@dataclass(frozen=True, slots=True)
class ArchiveRequest:
    """What one press of ``e`` archives in one account.

    Give at most one of ``folder``, ``view`` and ``ids``; with none, the whole account. Bulk
    operations (#15) keep any of them to a range of dates, by INTERNALDATE (D18).

    Attributes:
        account: The account.
        label: Where the mail is, for notifications, safe to draw, such as
            ``[Gmail]/All Mail · Personal``, or the account's name.
        short: Where the mail is, for the status bar, which has less room, safe to draw, such
            as ``All Mail``.
        folder: Only this folder, as sync lists it.
        view: Only this Gmail view's mail, such as INBOX's or a label's, by its rows.
        ids: Only these rows of the header cache's ``server_messages``: a message or a selection.
        after: Only mail received at or after this time.
        before: Only mail received before this time.
    """

    account: Account
    label: str
    short: str
    folder: str | None = None
    view: Source | None = None
    ids: tuple[int, ...] | None = None
    after: datetime | None = None
    before: datetime | None = None


def archive(
    reporter: Reporter,
    backends: Backends,
    config: Config,
    requests: Sequence[ArchiveRequest],
    *,
    logins: Logins | None = None,
    batch_size: int = BATCH_SIZE,
) -> None:
    """Archive what each request asks for, one after another: a job's body.

    Every error it can expect becomes a notification that gives the reason. An account whose
    login the server refused is left out, and said (#151); the others are archived.

    Args:
        reporter: The job's reporter.
        backends: What the run works on.
        config: The run's config.
        requests: What to archive.
        logins: How the run logs in, so that a password a server refused isn't tried again on
            its own: the app's. By default each account's own password logs in, as
            :attr:`~mail_archive.backends.Backends.open_session` does, with no refusal
            recorded anywhere.
        batch_size: The most messages one fetch asks for.
    """
    try:
        _archive(reporter, backends, config, requests, logins, batch_size)
    except VaultBusy:
        reporter.note(
            "Can't archive yet: another mail-archive command is using the vault; try again once "
            "it has finished",
            "warning",
        )
    except (VaultError, ConfigError) as error:  # VaultGone too: a drive pulled meanwhile.
        reporter.note(f"Can't archive: {error}", "error")
    except (ImapError, CredentialError) as error:
        reporter.note(f"Archive stopped: {error}; archive again to carry on", "error")
    except OSError as error:
        why = error.strerror or str(error)
        reporter.note(f"Archive stopped: the vault can't be written: {why}", "error")
    except (DatabaseError, sqlite3.Error) as error:
        reporter.note(f"Archive stopped: a database can't be used: {error}", "error")


def _archive(
    reporter: Reporter,
    backends: Backends,
    config: Config,
    requests: Sequence[ArchiveRequest],
    logins: Logins | None,
    batch_size: int,
) -> None:
    """Do what :func:`archive` says, raising what it can expect.

    Each request's account is archived under a hold of the vault's lock of its own, which
    :func:`_request` takes once it has asked about the account's login, rather than one hold for
    them all: asking waits for the answer of a login of the account on its way (#239), and no
    such wait is under the lock, which a command started meanwhile would find busy (#320).
    """
    with closing(connect_database(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        vault = open_vault(config.vault, create=True, check_mounts=backends.check_mounts)
        archived: set[str] = set()
        for request in requests:
            if reporter.stopping:
                break
            if _request(reporter, backends, cache, vault, request, logins, batch_size):
                archived.add(request.account.id)
        for account in sorted(archived):
            failure = _index(reporter, cache, vault, account)
            if failure is not None:
                reporter.note(failure, "warning")


def _request(
    reporter: Reporter,
    backends: Backends,
    cache: sqlite3.Connection,
    vault: Vault,
    request: ArchiveRequest,
    logins: Logins | None,
    batch_size: int,
) -> bool:
    """Archive what one request asks for, and say what it did, raising what it can expect.

    It asks whether the account's login would be refused before it takes the vault's lock, as
    asking waits for a login of the account on its way (#239). Under the lock it reads the
    config again, journals the messages, and logs in without waiting for the account's turn: if
    another login of the account set off since it asked, its own isn't sent, and it lets the
    lock go and asks again, which waits for that login's answer, then journals again, which
    resumes the job it made, and logs in (#320). So no wait for another login's answer is ever
    under the lock. Each try waits for the answer of a login that set off since the last one
    asked, so tries don't spin; a job asked to stop meanwhile goes on to its run, which cancels
    it and says so, as ever.

    Returns:
        Whether it archived the account's mail, which is then indexed.
    """
    while True:
        # Asked before anything is journaled, so that a refusal that stands leaves the vault as
        # it was, and tells the account's server nothing (#151); and before the lock (#320).
        if logins is not None and logins.refuses(request.account):
            reporter.note(_refused(logins, request), "error")
            return False
        with vault_lock(backends.data_dir / LOCK_DIR, vault), closing(vault.open_db()) as vault_db:
            if not _listed(backends, request.account):
                reporter.note(
                    f"Nothing archived from {request.label}: the account was removed from, or "
                    "changed in, the config file",
                    "error",
                )
                return False
            plan = _plan(cache, vault, vault_db, request)
            if plan.job is None:
                reporter.note(_nothing(cache, request, plan))
                return False
            try:
                result = _run(
                    reporter, backends, vault, vault_db, request, plan, logins, batch_size
                )
            except LoginInFlight:  # Set off since it asked: waited for without the lock (#320).
                if logins is None:  # Only its log_in() raises it; anything else goes out.
                    raise
                continue
            except LoginRefused:  # Refused as this login was made, and said then (#151).
                if logins is None:  # Only its log_in() raises it; anything else goes out.
                    raise
                reporter.note(_refused(logins, request), "error")
                return False
            reporter.note(*_said(request, plan, result))
            return True


def _listed(backends: Backends, account: Account) -> bool:
    """Whether the config file still lists an account as the TUI read it. Another command may
    have removed it since; its mail mustn't reach the vault unretired, so the config is read
    again, as the archive command does, under the vault's lock, which account remove holds too.

    Args:
        backends: What the run works on.
        account: The account.

    Returns:
        True while the config file lists it, unchanged.
    """
    listed = load_config(
        backends.config_path,
        default_vault=backends.default_vault,
        required=backends.config_required,
        check_vault=False,
    ).accounts
    return account in listed


def _plan(
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    request: ArchiveRequest,
) -> ArchivePlan:
    """Journal a request's messages in an archive job.

    A Gmail label folder's archive names its rows by id, since the folder is a view over All
    Mail (D2), and is still a folder's archive, not the user's own choice of messages: it
    leaves the mail they removed from the vault alone (#124).
    """
    ids: Collection[int] | None = request.ids
    if request.view is not None:
        ids = listing.server_ids(cache, request.view)
    return start_archive(
        vault,
        vault_db,
        cache,
        request.account.id,
        folder=request.folder,
        after=request.after,
        before=request.before,
        ids=ids,
        by_hand=request.ids is not None,
    )


def _run(
    reporter: Reporter,
    backends: Backends,
    vault: Vault,
    vault_db: sqlite3.Connection,
    request: ArchiveRequest,
    plan: ArchivePlan,
    logins: Logins | None,
    batch_size: int,
) -> ArchiveResult:
    """Archive a plan's messages, showing how far it has got, under the vault's lock: so its
    login, through ``logins``, doesn't wait for the account's turn (#320).

    Raises:
        LoginRefused: If the server refuses the login, as ``logins`` has said (#151).
        LoginInFlight: If another login of the account is on its way, so that this one wasn't
            sent (#320).
    """
    reporter.progress(_progress(request.short, 0, plan.pending))

    def show(event: ArchiveProgress) -> None:
        reporter.progress(_progress(request.short, event.done, event.total))

    account = request.account
    opened = (
        backends.open_session(account) if logins is None else logins.log_in(account, waits=False)
    )
    with opened as session:
        return run_archive(
            session,
            vault,
            vault_db,
            plan,
            progress=show,
            cancel=reporter.job.event,
            batch_size=batch_size,
        )


def _progress(label: str, done: int, total: int) -> str:
    """Say how far an archive has got, such as ``Archiving INBOX · Personal 53% (128/240)``."""
    percent = done * 100 // total if total else 100
    return f"Archiving {label} {percent}% ({done:,}/{total:,})"


def _refused(logins: Logins, request: ArchiveRequest) -> str:
    """Say that a refused login left a request's account out of the archive, and which key
    tries it again: the words the reader uses for its own refusal, so the note doesn't repeat
    what the refusal's own notification said (#151).

    Args:
        logins: How the run logs in.
        request: What wasn't archived.

    Returns:
        The words, which the note puts through ``safe_line()`` (D20).
    """
    return f"Nothing archived from {request.label}: {logins.problem(request.account.id)}"


def _left_out(plan: ArchivePlan) -> str:
    """Say how much mail an archive left out because the user had removed it from the vault
    (#124), as a sentence to add to its note; nothing when it left none out."""
    if not plan.removed:
        return ""
    return (
        f" Skipped {count(plan.removed, 'message')} you removed from your vault; archiving the "
        "message itself saves it again."
    )


def _nothing(cache: sqlite3.Connection, request: ArchiveRequest, plan: ArchivePlan) -> str:
    """Say why a request found nothing to archive."""
    left_out = _left_out(plan)
    if plan.matched > plan.removed:
        held = count(plan.matched - plan.removed, "message")
        return (
            f"Nothing to archive from {request.label}: your vault holds its {held} "
            f"already.{left_out}"
        )
    if plan.removed:
        return f"Nothing to archive from {request.label}.{left_out}"
    if request.folder is not None and _gmail_but_not_all_mail(cache, request):
        return (
            f"Nothing to archive from {request.label}: on Gmail, mail is archived from All "
            "Mail, once per message, and mail in Trash or Spam isn't in it."
        )
    return (
        f"Nothing to archive from {request.label}: the last sync found no mail there that the "
        "vault doesn't hold."
    )


def _gmail_but_not_all_mail(cache: sqlite3.Connection, request: ArchiveRequest) -> bool:
    """Say whether a request names a Gmail folder other than All Mail, such as Trash."""
    account = request.account.id
    gmail = cache.execute(
        "SELECT 1 FROM server_messages WHERE account = ? AND gm_msgid IS NOT NULL LIMIT 1",
        (account,),
    ).fetchone()
    if gmail is None:
        return False
    row = cache.execute(
        "SELECT special_use FROM folders WHERE account = ? AND name = ?",
        (account, request.folder),
    ).fetchone()
    return row is None or row[0] != "\\All"


def _said(
    request: ArchiveRequest, plan: ArchivePlan, result: ArchiveResult
) -> tuple[str, Severity]:
    """Say what an archive did, and how sure the notification is.

    Returns:
        The words, and the notification's severity.
    """
    words = f"{count(result.archived, 'message')} from {request.label}, {size(result.bytes)}"
    extras = []
    if result.already:
        extras.append(f"{result.already:,} in your vault already")
    if result.skipped:
        extras.append(f"{result.skipped:,} skipped")
    if result.failed:
        extras.append(f"{result.failed:,} couldn't be saved")
    if result.problems:
        folder, uid, reason = result.problems[0]
        rest = "; the log has the rest" if len(result.problems) > 1 else ""
        extras.append(f"{folder}, UID {uid}: {reason}{rest}")
    tail = "".join(f"; {extra}" for extra in extras)
    left_out = _left_out(plan)
    if result.error is not None:
        done = result.archived + result.already + result.skipped + result.failed
        return (
            f"Archive stopped after {done:,} of {plan.pending:,}: {result.error}. Archived "
            f"{words}{tail}; archive again to carry on.{left_out}",
            "error",
        )
    if result.state is JobState.CANCELLED:
        return (
            f"Archive cancelled: archived {words}{tail}. The rest is still on the server only; "
            f"archive again to carry on.{left_out}",
            "warning",
        )
    return (
        f"Archived {words}{tail}.{left_out}",
        "warning" if result.problems else "information",
    )


def index(
    reporter: Reporter, backends: Backends, vault_root: Path, retired: Iterable[str] = ()
) -> None:
    """Index the archived mail that isn't indexed yet, for search: a job's body, which the
    TUI starts once its first folder is open (#94), as ``mail-archive search`` indexes before
    it searches, and a search starts again once an indexing was stopped or failed. A vault copy
    the header cache has no row for takes its sender and subject from what this indexes. It
    reads only vault files, and none when nothing needs indexing; it does nothing while there is
    no vault.

    A failure comes to the app as :class:`IndexFailed`, not as a note: the app tries again, and
    says a failure that lasts once (#131).

    Args:
        reporter: The job's reporter.
        backends: What the run works on.
        vault_root: The vault's directory, from the config.
        retired: The accounts the config file no longer lists (D7), whose copies are threaded
            by their own files without waiting for a sweep that will never come (#116).
    """
    if not (vault_root / MARKER).is_file():
        return
    try:
        with closing(connect_database(backends.data_dir / CACHE_FILE, CACHE)) as cache:
            vault = open_vault(vault_root, check_mounts=backends.check_mounts)
            failure = _index(reporter, cache, vault, None, retired=retired)
    except (VaultError, DatabaseError, sqlite3.Error, OSError) as error:
        failure = f"Couldn't index the archived mail for search: {error}"
    if failure is not None:
        reporter.post(IndexFailed(one_line(failure)))


def _index(
    reporter: Reporter,
    cache: sqlite3.Connection,
    vault: Vault,
    account: str | None,
    *,
    retired: Iterable[str] = (),
) -> str | None:
    """Index archived mail for search, best-effort, as the archive command does: HTML parts'
    text too (#8), indexing again what text/plain alone indexed. A failure costs only the
    search of that mail, and the next archive or search tries again.

    Once the job is asked to stop, it indexes nothing more: it doesn't start, or it stops after
    the batch in hand, which is kept, and the next archive or search indexes the rest.

    Args:
        reporter: The job's reporter.
        cache: The header cache.
        vault: The vault.
        account: Only this account's mail; None for every account's.
        retired: The retired accounts, as :func:`index` says.

    Returns:
        Why it failed, for the caller to say; None once it has run to its end, or stopped.
    """

    def show(event: IndexProgress) -> None:
        if reporter.stopping and event.done < event.total:
            raise _Stopped  # After the batch's commit: index_vault keeps what it did.
        reporter.progress(f"Indexing for search {event.done:,}/{event.total:,}")

    if reporter.stopping:
        return None
    try:
        with attach_vault(cache, vault):
            result = index_vault(
                cache,
                vault,
                account=account,
                source=BodyText.HTML,
                reader=read_document,
                progress=show,
            )
    except _Stopped:
        reporter.note("Indexing for search stopped; the next search indexes the rest.", "warning")
        return None
    except Exception as error:  # Whatever it is, the archive stands.
        logger.warning("indexing archived mail for search failed: %s", type(error).__name__)
        return (
            f"Couldn't index the archived mail for search, so its bodies may not be found yet: "
            f"{error}"
        )
    if not reporter.stopping:
        _thread(cache, retired)
    if result.failed:
        reporter.note(
            f"Couldn't read {count(len(result.failed), 'file')} in the vault to index for "
            "search; the log says which.",
            "warning",
        )
    return None


def _thread(cache: sqlite3.Connection, retired: Iterable[str] = ()) -> None:
    """Thread the vault copies just indexed into their conversations (#103), so that mail the
    header cache has no row for joins them without waiting for a sync: on the cache alone,
    with ``vault.db`` no longer attached, so that its lock isn't taken.

    A failure only leaves them to the next sync, which threads them as it threads its own rows.
    It is logged by its kind alone, since what it says could quote a message.

    Args:
        cache: The header cache.
        retired: The retired accounts, whose copies wait for no sweep (D7, #116).
    """
    try:
        conversations.update_indexed(cache, retired=retired)
    except Exception as error:
        logger.warning(
            "couldn't thread the archived mail into conversations (%s); the next sync tries again",
            type(error).__name__,
        )
