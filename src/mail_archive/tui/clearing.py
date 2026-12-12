"""Archive & delete from the TUI (#15): ``D``, bulk operations' Archive & delete and Delete,
the review each delete action gets first, and the recovery banner's Resume and Cancel, through
the engine on thread workers (D6). Bulk Archive is the archive job's
(:mod:`mail_archive.tui.archiving`).

**The review** (:func:`review`) is a dry run, which changes nothing. Archive and Archive &
delete count with the engine's own (:func:`~mail_archive.core.jobs.plan_archive_delete`), Delete
with its own (:func:`~mail_archive.core.jobs.plan_plain_delete`), so the review's counts are the
engine's (PLAN §6.3). A delete action's review keeps the rows it counted (:attr:`Review.rows`),
and its run takes only those the last sync still finds under the same folder, UIDVALIDITY and
UID: never mail a sync brought in after the review, nor a renumbered folder's. A delete action
logs in, read-only, to ask the server what it offers, as ``mail-archive archive-delete
--dry-run`` does: on Gmail deleting always moves mail to Trash (D2), and a server without MOVE
or UIDPLUS can't delete, which the review says, starting nothing (PLAN §7, Phase 3's exit
criteria).

**Bulk Delete** (:func:`bulk_delete`) is a plain delete, which needs no vault copy (D9,
invariant 1), and a journaled job of its own kind (invariant 6): under the vault's lock it reads
the config file again, logs in on a writable session of the job's own, journals the reviewed
messages (:func:`~mail_archive.core.jobs.start_plain_delete`), then runs the job
(:func:`~mail_archive.core.clearing.run_plain_delete`), which a crash or a lost connection
leaves for the banner to resume.

**Archive & delete** (:func:`archive_delete`) does what ``mail-archive archive-delete`` does
(:func:`mail_archive.cli._archive_delete`): it asks whether the account's login would be refused
before it takes the vault's lock (#151, #320); under the lock it reads the config file again, so
that an account removed or changed meanwhile has nothing deleted; it logs in read-only and asks
what the server offers, journals the job (:func:`~mail_archive.core.jobs.start_archive_delete`),
then hands the run (:func:`~mail_archive.core.jobs.run_archive_delete`) a delete step on a
writable session of the job's own, which logs out at its end. Both sessions come from the one
:class:`~mail_archive.config.Account` the job was journaled for, its host, port and username
(#444's Known limits): the run can't check them against the job's server, as no session knows
its server. A login under the lock doesn't wait for another of the account's on its way: the
lock is let go, and it tries again, which resumes the job it journaled. ``ctrl+x`` cancels the
job between batches, and before a batch's delete: nothing is sent once it is asked for. The same
selection asked for again carries on a job that stopped otherwise, as from a lost connection.

**Resume and Cancel** (:func:`resume`, :func:`cancel`) are the banner's: unfinished jobs of
every kind the engine reports (:func:`unfinished`), archives too (#31's background ones among
them, once it lands). Resume carries a job on as ``mail-archive jobs resume`` does, only at the
server the job was started at (:func:`~mail_archive.core.jobs.resume_job`); Cancel stops it for
good (:func:`~mail_archive.core.jobs.cancel_job`), under the vault's lock, so no run of it is
under way.

**The seam for #16.** The backup mirror adds "Archive, back up & delete" to :data:`ACTIONS`, with
a review and a job beside archive & delete's, which delete only once the backup copy is verified
too.

Every string from mail or a server is untrusted (D20): the reporter draws notes on one line, and
the review screen draws through ``one_line()``. The tripwire admits the one writer this module
hands the engine, in :func:`_delete_with` alone (``tests/core/test_read_only_sessions.py``).
"""

import logging
import sqlite3
import threading
from collections import Counter
from collections.abc import Callable, Collection
from contextlib import closing, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from enum import StrEnum
from typing import Protocol

from mail_archive.backends import Backends
from mail_archive.config import Account, Config, ConfigError
from mail_archive.core import listing
from mail_archive.core.body_cache import BODIES_DIR, BodyCache
from mail_archive.core.clearing import (
    PlainDeleteResult,
    Remover,
    deletes_by,
    no_trash,
    overridden_on_gmail,
    run_plain_delete,
    trash_folder,
    why_no_delete,
)
from mail_archive.core.db import CACHE, CACHE_FILE, DatabaseError
from mail_archive.core.db import connect as connect_database
from mail_archive.core.imap import ImapError, ImapSession, WritableSession
from mail_archive.core.jobs import (
    ARCHIVE,
    ARCHIVE_DELETE,
    BATCH_SIZE,
    EXPUNGE,
    HASH,
    PLAIN_DELETE,
    TRASH,
    ArchivePlan,
    ArchiveProgress,
    ArchiveResult,
    DeletePlan,
    DeleteResult,
    JobState,
    JobSummary,
    PlainDeletePlan,
    Reviewed,
    cancel_job,
    job_summaries,
    job_summary,
    load_job,
    plan_archive_delete,
    plan_plain_delete,
    resume_job,
    run_archive,
    run_archive_delete,
    selected_rows,
    start_archive_delete,
    start_plain_delete,
    still_selected,
    unsettled,
)
from mail_archive.core.logins import LoginInFlight, LoginRefused, RefusedLogins
from mail_archive.core.state import attach_vault
from mail_archive.core.sync import LOCK_DIR
from mail_archive.core.vault import MARKER, Vault, VaultBusy, VaultError, open_vault, vault_lock
from mail_archive.credentials import CredentialError
from mail_archive.tui import writing
from mail_archive.tui.archiving import ArchiveRequest, _index, _listed
from mail_archive.tui.text import count, one_line, size
from mail_archive.tui.work import Reporter, Severity

logger = logging.getLogger(__name__)


class Action(StrEnum):
    """What bulk operations do with the mail picked; the values are what the dialog calls them
    (D10)."""

    ARCHIVE = "Archive"
    DELETE = "Delete"
    ARCHIVE_DELETE = "Archive & delete"


#: The actions bulk operations offer, in the dialog's order. The backup mirror (#16) adds
#: "Archive, back up & delete" here.
ACTIONS: tuple[Action, ...] = (Action.ARCHIVE, Action.DELETE, Action.ARCHIVE_DELETE)

#: The actions that take mail off the server: each starts only once DELETE is typed.
DELETES = frozenset({Action.DELETE, Action.ARCHIVE_DELETE})

#: What the status bar calls an archive & delete while it runs.
WORDS = "Archiving & deleting"

#: Why a delete action isn't offered on Trash itself in trash mode: its mail would go nowhere.
FROM_TRASH = (
    "this is the Trash folder, where deleting would move mail to; empty Trash in your mail "
    'client, or set server_delete to "expunge" for this account'
)


class Logins(Protocol):
    """How these jobs log in, and what they say when a refused login stops them: the app's
    :class:`~mail_archive.tui.live.Logins`, which holds the run's one
    :class:`~mail_archive.core.logins.RefusedLogins` (#151, #238). Every method runs on a job's
    thread, never the UI's (D6).
    """

    @property
    def refused(self) -> RefusedLogins:
        """The run's refused logins, which every login of the run goes through."""
        ...

    def refuses(self, account: Account) -> bool:
        """Whether a read-only login would be refused without being tried."""
        ...

    def problem(self, account: str) -> str:
        """Say that a refused login stops work on an account, and which key tries it again."""
        ...

    def log_in(self, account: Account, *, waits: bool = True) -> ImapSession:
        """Log in to an account's server, read-only, unless the server refused the password."""
        ...


@dataclass(frozen=True, slots=True)
class Review:
    """What a bulk action would do, for its review screen: the engine's dry run.

    Attributes:
        request: What it works on.
        action: What it does.
        words: The dates picked, as the dialog called them, such as ``2024``; empty for ``D``'s
            chosen messages.
        plan: Archive's and archive & delete's dry run; None for Delete, or when it failed.
        plain: Delete's dry run; None otherwise.
        server_delete: Where server copies go: TRASH or EXPUNGE.
        trash: The Trash folder they go to, in trash mode; untrusted text (D20).
        overridden: Whether the account asks to expunge on Gmail, where deleting moves mail to
            Trash all the same (D2).
        refused: Why the server can't delete, for the user; then the review starts nothing.
        problem: Why the dry run couldn't be made; then it shows nothing else.
        rows: For a delete action, the messages its dry run counted: all its run may take, and
            each only while the last sync still finds it under the same folder, UIDVALIDITY and
            UID (:func:`~mail_archive.core.jobs.still_selected`). Empty for Archive, which takes
            what its dates select when it runs, as nothing leaves the server.
    """

    request: ArchiveRequest
    action: Action
    words: str = ""
    plan: DeletePlan | None = None
    plain: PlainDeletePlan | None = None
    server_delete: str = TRASH
    trash: str | None = None
    overridden: bool = False
    refused: str | None = None
    problem: str | None = None
    rows: tuple[Reviewed, ...] = ()

    @property
    def messages(self) -> int:
        """How many messages the action would work on: archive's, to archive."""
        if self.plain is not None:
            return self.plain.messages
        if self.plan is None:
            return 0
        return self.plan.server_only if self.action is Action.ARCHIVE else self.plan.pending

    @property
    def startable(self) -> bool:
        """Whether there is anything to do, and the server can do it."""
        return (
            self.problem is None
            and self.messages > 0
            and not (self.action in DELETES and self.refused is not None)
        )


def review(
    backends: Backends,
    config: Config,
    request: ArchiveRequest,
    action: Action,
    *,
    words: str,
    logins: Logins,
    cancel: threading.Event | None = None,
) -> Review | None:
    """Make a bulk action's dry run, for its review, on a thread worker: it changes nothing.

    Args:
        backends: What the run works on.
        config: The run's config.
        request: What the action works on, with its dates.
        action: What it does.
        words: The dates, as the dialog called them.
        logins: How the run logs in, read-only.
        cancel: Set, as ``Esc`` on the first step sets it, to drop the review: its login isn't
            sent once it is set, even after waiting for another login of the account.

    Returns:
        The review; one with only a ``problem`` when the dry run couldn't be made; None when it
        was cancelled.
    """
    account = request.account
    base = Review(request, action, words)
    try:
        # Asked before anything is opened, so a refusal that stands logs nothing in (#151).
        if action in DELETES and logins.refuses(account):
            problem = f"Can't check the server: {logins.problem(account.id)}"
        else:
            return _review(backends, config, base, logins, cancel)
    except LoginRefused:  # Refused as the review's own login was made.
        problem = f"Can't check the server: {logins.problem(account.id)}"
    except (ImapError, CredentialError) as error:
        problem = f"Can't ask the server what it can delete: {error}"
    except (VaultError, ConfigError) as error:
        problem = f"Can't read the vault: {error}"
    except (DatabaseError, sqlite3.Error, OSError) as error:
        problem = f"Can't count the mail: {error}"
    return Review(request, action, words, problem=one_line(problem))


def _review(
    backends: Backends,
    config: Config,
    base: Review,
    logins: Logins,
    cancel: threading.Event | None,
) -> Review | None:
    """Do what :func:`review` says, raising what it can expect."""
    request, action = base.request, base.action
    account = request.account
    capabilities: frozenset[str] | None = None
    if action in DELETES:
        session = _log_in_unless(logins, account, cancel)
        if session is None:
            return None
        with session:  # Read-only: it only asks what it offers.
            capabilities = session.capabilities()
    if cancel is not None and cancel.is_set():
        return None
    mode = deletes_by(account.server_delete, capabilities or frozenset())
    vault = (
        open_vault(config.vault, check_mounts=backends.check_mounts)
        if (config.vault / MARKER).is_file()
        else None
    )
    with closing(connect_database(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        trash = trash_folder(cache, account.id) if mode == TRASH else None
        refused = None
        if capabilities is not None:
            refused = why_no_delete(capabilities, mode)
            if refused is None and mode == TRASH and trash is None:
                refused = no_trash(capabilities)
            if refused is None and mode == TRASH and trash is not None and request.folder == trash:
                refused = FROM_TRASH
        ids = _ids(cache, request)
        rows: tuple[Reviewed, ...] = ()
        if action in DELETES:
            # The rows the review counts, by id: all its run may take (#15), so the counts below
            # are of these rows, and mail a sync brings in later is never among them.
            rows = selected_rows(
                cache,
                account.id,
                folder=request.folder,
                after=request.after,
                before=request.before,
                ids=ids,
            )
            ids = [row.row for row in rows]
        plan = plain = None
        if action is Action.DELETE:
            with attach_vault(cache, vault):
                plain = plan_plain_delete(
                    cache,
                    account.id,
                    folder=request.folder,
                    after=request.after,
                    before=request.before,
                    ids=ids,
                )
        else:
            with closing(vault.open_db()) if vault is not None else nullcontext() as vault_db:
                plan = plan_archive_delete(
                    vault_db,
                    cache,
                    account.id,
                    folder=request.folder,
                    after=request.after,
                    before=request.before,
                    ids=ids,
                    server_delete=mode,
                    trash=trash,
                )
    return Review(
        request,
        action,
        base.words,
        plan=plan,
        plain=plain,
        server_delete=mode,
        trash=trash,
        overridden=capabilities is not None
        and overridden_on_gmail(account.server_delete, capabilities),
        refused=refused,
        rows=rows,
    )


def _log_in_unless(
    logins: Logins, account: Account, cancel: threading.Event | None
) -> ImapSession | None:
    """Log in read-only for a review, unless it is cancelled before the login is sent.

    The login doesn't wait in turn behind another of the account's on its way: that one's
    answer is waited for with nothing sent, then the cancel is looked at again, so a login
    queued behind a sync's is never sent once ``Esc`` has closed the first step.

    Returns:
        The session, to be used in a ``with`` block; None when the review was cancelled.

    Raises:
        LoginRefused: If the server refuses the login, now or before.
    """
    while cancel is None or not cancel.is_set():
        try:
            return logins.log_in(account, waits=cancel is None)
        except LoginInFlight:
            logins.refuses(account)  # Waits for that login's answer, sending nothing.
    return None


def _ids(cache: sqlite3.Connection, request: ArchiveRequest) -> Collection[int] | None:
    """The rows a request names by id: a Gmail view's, as All Mail's rows with its label (D2),
    or the messages chosen; None for a folder's, which its name selects."""
    if request.view is not None:
        return listing.server_ids(cache, request.view)
    return request.ids


def archive_delete(
    reporter: Reporter,
    backends: Backends,
    config: Config,
    request: ArchiveRequest,
    *,
    rows: Collection[Reviewed],
    verify: str = HASH,
    logins: Logins,
    batch_size: int = BATCH_SIZE,
) -> None:
    """Archive, verify, then take off the server what a request names: a job's body (#14, D9).

    It takes only the messages its review counted that the last sync still finds under the same
    folder, UIDVALIDITY and UID (:func:`~mail_archive.core.jobs.still_selected`), so the review's
    counts are what it takes, or fewer, never mail a sync brought in since (#15). Every error it
    can expect becomes a notification that gives the reason.

    Args:
        reporter: The job's reporter.
        backends: What the run works on.
        config: The run's config.
        request: What to archive and delete.
        rows: The messages the review counted (:attr:`Review.rows`).
        verify: HASH, the copy re-read from the disk; or REFETCH, the message fetched again too.
        logins: How the run logs in (#151, #238).
        batch_size: The most messages in a batch; the engine's own by default.
    """
    _guarded(
        reporter,
        "archive and delete",
        lambda: _archive_delete(
            reporter, backends, config, request, rows, verify, logins, batch_size
        ),
    )


def _archive_delete(
    reporter: Reporter,
    backends: Backends,
    config: Config,
    request: ArchiveRequest,
    rows: Collection[Reviewed],
    verify: str,
    logins: Logins,
    batch_size: int,
) -> None:
    """Do what :func:`archive_delete` says, raising what it can expect."""
    account = request.account
    with closing(connect_database(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        vault = open_vault(config.vault, create=True, check_mounts=backends.check_mounts)
        while True:
            # Before the lock, since asking waits for a login of the account on its way (#320).
            if logins.refuses(account):
                reporter.note(_refused(logins, request.label, account), "error")
                return
            with vault_lock(backends.data_dir / LOCK_DIR, vault), closing(vault.open_db()) as db:
                if not _listed(backends, account):
                    reporter.note(_unlisted(request.label), "error")
                    return
                ids = still_selected(cache, account.id, rows)
                if not ids:
                    reporter.note(_changed(request.label), "warning")
                    return
                try:
                    with logins.log_in(account, waits=False) as session:
                        mode, trash, why = _can_delete(cache, account, session.capabilities())
                        if why is not None:
                            reporter.note(_disabled(request.label, why), "error")
                            return
                        plan = start_archive_delete(
                            vault,
                            db,
                            cache,
                            account.id,
                            host=account.host,
                            port=account.port,
                            username=account.username,
                            folder=request.folder,
                            after=request.after,
                            before=request.before,
                            ids=ids,
                            verify=verify,
                            server_delete=mode,
                            trash=trash,
                        )
                        if plan.job is None:
                            reporter.note(_nothing(request.label, plan))
                            return
                        result = _delete_with(
                            reporter, backends, logins, account, session, vault, db, cache, plan,
                            request.short, batch_size,
                        )  # fmt: skip
                except LoginInFlight:  # Set off since it asked: waited for without the lock.
                    continue
                except LoginRefused:  # Refused as this login was made, and said then (#151).
                    reporter.note(_refused(logins, request.label, account), "error")
                    return
            break
        reporter.note(*_said(request.label, result))
        failure = _index(reporter, cache, vault, account.id)
        if failure is not None:
            reporter.note(failure, "warning")


def _can_delete(
    cache: sqlite3.Connection, account: Account, capabilities: frozenset[str]
) -> tuple[str, str | None, str | None]:
    """Work out how archive & delete takes an account's mail off its server, as the command
    line does.

    Returns:
        The mode, TRASH or EXPUNGE; the Trash folder, in trash mode; and why it can't delete,
        or None when it can.
    """
    mode = deletes_by(account.server_delete, capabilities)
    trash = trash_folder(cache, account.id) if mode == TRASH else None
    why = why_no_delete(capabilities, mode)
    if why is None and mode == TRASH and trash is None:
        why = no_trash(capabilities)
    return mode, trash, why


def _delete_with(
    reporter: Reporter,
    backends: Backends,
    logins: Logins,
    account: Account,
    session: ImapSession,
    vault: Vault,
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    plan: DeletePlan,
    short: str,
    batch_size: int,
) -> DeleteResult:
    """Run an archive & delete job: the read-only session archives and verifies, and a writable
    session of the job's own, from the same account, takes the verified mail off the server,
    logging out at its end (D6), as ``cli._delete_with`` does.

    Its login, under the vault's lock, doesn't wait for the account's turn (#320).

    Raises:
        LoginInFlight: If another login of the account is on its way, so this one wasn't sent.
        LoginRefused: If the server refuses the login.
    """
    reporter.progress(_progress(short, 0, plan.pending))

    def show(event: ArchiveProgress) -> None:
        # How many failed so far, as the job's journal has it: the engine calls this between
        # its transactions, on the job's thread (D6), so the read waits for no write.
        failed = job_summary(vault_db, event.job).items.get("failed", 0)
        reporter.progress(_progress(short, event.done, event.total, failed))

    with writing.log_in(backends, logins, account, waits=False) as writer:
        remover = Remover(
            writer, cache, account.id, server_delete=plan.server_delete, trash=plan.trash
        )
        return run_archive_delete(
            session,
            vault,
            vault_db,
            plan,
            remover,
            progress=show,
            cancel=reporter.job.event,
            batch_size=batch_size,
        )


def _progress(label: str, done: int, total: int, failed: int = 0) -> str:
    """Say how far an archive & delete has got, and how many failed so far, such as
    ``Archiving & deleting INBOX 53% (128/240) · 2 failed``; the note at its end says why."""
    percent = done * 100 // total if total else 100
    tail = f" · {failed:,} failed" if failed else ""
    return f"{WORDS} {label} {percent}% ({done:,}/{total:,}){tail}"


def _said(label: str, result: DeleteResult) -> tuple[str, Severity]:
    """Say what an archive & delete run did, the failures by why, as the engine gave them.

    Returns:
        The words, and the notification's severity.
    """
    where = (
        f"to {one_line(result.trash or 'Trash')}" if result.server_delete == TRASH else "expunged"
    )
    words = (
        f"{count(result.deleted, 'message')} taken off the server from {label}, {where}; "
        f"{result.archived:,} archived now, {size(result.bytes)}"
    )
    for number, what in (
        (result.already, "in your vault already"),
        (result.in_trash, "left in Trash"),
        (result.skipped, "skipped"),
        (result.failed, "failed"),
    ):
        if number:
            words += f"; {number:,} {what}"
    words += _why_failed(result)
    if result.error is not None:
        return (
            f"Archive & delete stopped: {result.error}. So far, {words}; archive & delete the "
            "same mail again to carry on.",
            "error",
        )
    if result.state is JobState.CANCELLED:
        return (
            f"Archive & delete cancelled: {words}. What wasn't deleted stays on the server.",
            "warning",
        )
    return f"Archive & delete: {words}.", "warning" if result.problems else "information"


def _why_failed(result: ArchiveResult) -> str:
    """Say why messages failed or were skipped, each reason with how many, most first (#14):
    such as mail whose server copy changed since it was archived, which never passes the
    check."""
    reasons = Counter(reason for _, _, reason in result.problems)
    if not reasons:
        return ""
    said = "; ".join(f"{number:,} because {reason}" for reason, number in reasons.most_common(3))
    more = "; the log has the rest" if len(reasons) > 3 else ""
    return f" ({said}{more})"


def _nothing(label: str, plan: DeletePlan) -> str:
    """Say why archive & delete found nothing to take off the server."""
    if plan.removed:
        return (
            f"Nothing to take off the server from {label}: the {count(plan.removed, 'message')} "
            "that match you removed from your vault, so they stay on the server."
        )
    return f"Nothing to archive or take off the server from {label}: the last sync found none."


def _refused(logins: Logins, label: str, account: Account) -> str:
    """Say that a refused login stopped work on an account, in the reader's words (#151)."""
    return f"Nothing archived or deleted from {label}: {logins.problem(account.id)}"


def _changed(label: str) -> str:
    """Say that none of the mail the review counted is still where it was, so nothing was done:
    it left the server, or its folder was renumbered, since the review (#15)."""
    return (
        f"Nothing archived or deleted from {label}: the mail you reviewed has left the server, "
        "or its folder was renumbered, since the review; review it again"
    )


def _unlisted(label: str) -> str:
    """Say that the account was removed or changed meanwhile, so nothing was done."""
    return (
        f"Nothing archived or deleted from {label}: the account was removed from, or changed "
        "in, the config file"
    )


def _disabled(label: str, why: str) -> str:
    """Say that the server can't delete, and what still works."""
    return (
        f"Nothing archived or deleted from {label}: deleting is disabled: {why}. Archive "
        "still saves the mail to your vault."
    )


def _guarded(reporter: Reporter, what: str, body: Callable[[], None]) -> None:
    """Run a job's body, turning every error it can expect into a note that says why.

    Args:
        reporter: The job's reporter.
        what: What it was doing, for the note, such as ``"archive and delete"``.
        body: What to run, of no arguments.
    """
    try:
        body()
    except VaultBusy:
        reporter.note(
            f"Can't {what} yet: another mail-archive command is using the vault; try again once "
            "it has finished",
            "warning",
        )
    except (VaultError, ConfigError) as error:  # VaultGone too: a drive pulled meanwhile.
        reporter.note(f"Can't {what}: {error}", "error")
    except (ImapError, CredentialError) as error:
        reporter.note(f"Can't {what}: {error}; do it again to carry on", "error")
    except ValueError as error:  # The engine's refusals, such as a job of another server.
        reporter.note(f"Can't {what}: {error}", "error")
    except OSError as error:
        why = error.strerror or str(error)
        reporter.note(f"Can't {what}: the vault can't be written: {why}", "error")
    except (DatabaseError, sqlite3.Error) as error:
        reporter.note(f"Can't {what}: a database can't be used: {error}", "error")


# --- Bulk Delete ----------------------------------------------------------------------------

#: What the status bar calls Bulk Delete while it runs.
DELETE_WORDS = "Deleting"


def bulk_delete(
    reporter: Reporter,
    backends: Backends,
    config: Config,
    request: ArchiveRequest,
    *,
    rows: Collection[Reviewed],
    logins: Logins,
    batch_size: int = BATCH_SIZE,
) -> None:
    """Bulk Delete: a plain delete of the messages its review counted, a job's body (#15).

    It needs no vault copy (D9, invariant 1), and it is a job of the engine's, journaled before
    any delete is sent (invariant 6). As :func:`archive_delete` does, it asks whether the
    account's login would be refused before it takes the vault's lock; under the lock it reads
    the config file again, logs in on a writable session of the job's own, whose capabilities
    say how it deletes (the account's ``server_delete``; on Gmail, to Trash), journals the
    reviewed messages the last sync still finds unchanged
    (:func:`~mail_archive.core.jobs.start_plain_delete`), and runs the job
    (:func:`~mail_archive.core.clearing.run_plain_delete`). ``ctrl+x`` stops it between
    batches. A crash or a lost connection leaves it for the recovery banner, or
    ``mail-archive jobs resume``. ``u`` doesn't undo it: the mail is in Trash, or expunged, and
    the deleted-mail bin says what went. Every error it can expect becomes a notification.

    Args:
        reporter: The job's reporter.
        backends: What the run works on.
        config: The run's config.
        request: What the review was of: a folder, or a Gmail view, with its dates.
        rows: The messages the review counted (:attr:`Review.rows`).
        logins: How the run logs in (#151, #238).
        batch_size: The most messages each delete names.
    """
    _guarded(
        reporter,
        "delete",
        lambda: _bulk_delete(reporter, backends, config, request, rows, logins, batch_size),
    )


def _bulk_delete(
    reporter: Reporter,
    backends: Backends,
    config: Config,
    request: ArchiveRequest,
    rows: Collection[Reviewed],
    logins: Logins,
    batch_size: int,
) -> None:
    """Do what :func:`bulk_delete` says, raising what it can expect."""
    account = request.account
    label = request.label
    with closing(connect_database(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        vault = open_vault(config.vault, create=True, check_mounts=backends.check_mounts)
        while True:
            # Before the lock, since asking waits for a login of the account on its way (#320).
            if logins.refuses(account):
                reporter.note(
                    f"Nothing deleted from {label}: {logins.problem(account.id)}", "error"
                )
                return
            with vault_lock(backends.data_dir / LOCK_DIR, vault), closing(vault.open_db()) as db:
                if not _listed(backends, account):
                    reporter.note(_not_deleted(label, _CHANGED_ACCOUNT), "error")
                    return
                try:
                    with writing.log_in(backends, logins, account, waits=False) as writer:
                        mode, trash, why = _can_delete(cache, account, writer.capabilities())
                        if why is not None:
                            reporter.note(
                                _not_deleted(label, f"deleting is disabled: {why}"), "error"
                            )
                            return
                        if trash is not None and any(row.folder == trash for row in rows):
                            reporter.note(_not_deleted(label, FROM_TRASH), "warning")
                            return
                        plan = start_plain_delete(
                            vault,
                            db,
                            cache,
                            account.id,
                            rows,
                            host=account.host,
                            port=account.port,
                            username=account.username,
                            server_delete=mode,
                            trash=trash,
                            folder=request.folder,
                            after=request.after,
                            before=request.before,
                        )
                        if plan.job is None:
                            reporter.note(_not_deleted(label, _LEFT_SINCE), "warning")
                            return
                        result = _plain_delete_with(
                            reporter, backends, config, account, writer, cache, vault, db, plan,
                            request.short, batch_size,
                        )  # fmt: skip
                except LoginInFlight:  # Set off since it asked: waited for without the lock.
                    continue
                except LoginRefused:  # Refused as this login was made, and said then (#151).
                    reporter.note(
                        f"Nothing deleted from {label}: {logins.problem(account.id)}", "error"
                    )
                    return
            break
    reporter.note(*_plain_said(label, result, gone=plan.gone))


#: Why nothing was deleted: the account was removed or changed since the job was asked for.
_CHANGED_ACCOUNT = "the account was removed from, or changed in, the config file"

#: Why nothing was deleted: none of the reviewed mail is still where the review saw it.
_LEFT_SINCE = (
    "the mail you reviewed has left the server, or its folder was renumbered, since the review; "
    "review it again"
)


def _not_deleted(label: str, why: str) -> str:
    """Say that Bulk Delete deleted nothing, and why."""
    return f"Nothing deleted from {label}: {why}."


def _plain_delete_with(
    reporter: Reporter,
    backends: Backends,
    config: Config,
    account: Account,
    writer: WritableSession,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    plan: PlainDeletePlan,
    short: str,
    batch_size: int,
) -> PlainDeleteResult:
    """Run a plain delete job on the job's own writable session, in the mode it was journaled
    in, keeping the bytes of cached mail never archived in the vault bin, as ``#`` does.

    Returns:
        What the run did.
    """
    remover = Remover(
        writer, cache, account.id, server_delete=str(plan.server_delete), trash=plan.trash
    )
    bodies = BodyCache(backends.data_dir / BODIES_DIR, limit=config.body_cache_bytes)
    reporter.progress(_plain_progress(short, 0, plan.messages))

    def show(done: int, total: int) -> None:
        reporter.progress(_plain_progress(short, done, total))

    with attach_vault(cache, vault):
        return run_plain_delete(
            remover,
            cache,
            vault,
            vault_db,
            plan,
            bodies=bodies,
            progress=show,
            cancel=reporter.job.event,
            batch_size=batch_size,
        )


def _plain_progress(label: str, done: int, total: int) -> str:
    """Say how far Bulk Delete has got, such as ``Deleting INBOX 53% (128/240)``."""
    percent = done * 100 // total if total else 100
    return f"{DELETE_WORDS} {label} {percent}% ({done:,}/{total:,})"


def _plain_said(label: str, result: PlainDeleteResult, *, gone: int = 0) -> tuple[str, Severity]:
    """Say what a run of Bulk Delete did, and how sure the notification is.

    Args:
        label: What it deleted from, safe to draw.
        result: What the run did.
        gone: How many messages the review counted that the job left out, as gone since.

    Returns:
        The words, and the notification's severity.
    """
    where = (
        "expunged" if result.server_delete == EXPUNGE else f"in {one_line(result.trash or 'Trash')}"
    )
    words = f"{result.deleted:,} of {result.total:,} deleted from {label}, {where}"
    if result.in_vault:
        words += f"; {result.in_vault:,} stay in your vault"
    if absent := result.absent + gone:
        words += f"; {absent:,} had gone already"
    for why, number in result.failed.most_common(3):
        words += f"; {number:,} still on the server: {one_line(why)}"
    if len(result.failed) > 3:
        words += "; the log has the rest"
    words += ". The deleted-mail bin records each one deleted." if result.deleted else "."
    if result.unsettled:
        words += (
            f" {count(result.unsettled, 'message')} may have been deleted, the server didn't "
            f"say: job {result.job} asks it when resumed, at the next start or with "
            f"mail-archive jobs resume {result.job}."
        )
    if result.error is not None:
        return f"Delete stopped: {one_line(result.error)}. So far, {words}", "error"
    if result.state is JobState.CANCELLED:
        return f"Delete cancelled: {words} The rest stays on the server.", "warning"
    severity: Severity = "warning" if result.failed or result.unsettled else "information"
    return f"Deleted: {words}", severity


# --- The recovery banner --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Unfinished:
    """An unfinished job, as the recovery banner shows it.

    Attributes:
        job: The job's id.
        words: What it was asked to do, safe to draw on one line, such as ``Archive & delete
            · work · INBOX · from 2024-01-01 before 2025-01-01``.
        left: How many of its messages it hasn't ended.
        total: How many it journaled.
        runnable: Whether this build can carry it on: an archive, an archive & delete, or a
            plain delete.
    """

    job: int
    words: str
    left: int
    total: int
    runnable: bool


#: The item states a job hasn't ended, as the engine moves them.
_OPEN = ("pending", "fetched", "written", "verified", "deleted")


def unfinished(backends: Backends, config: Config, tz: tzinfo | None) -> list[Unfinished]:
    """List the jobs a run left unfinished, of every kind, oldest first, for the recovery banner
    at the start: those a crash, a kill or a lost connection left active. It reads ``vault.db``
    alone, without the vault's lock, and changes nothing.

    Args:
        backends: What the run works on.
        config: The run's config.
        tz: The zone the banner shows dates in; None for the local one.

    Returns:
        The jobs; none when there's no vault, or it can't be read.
    """
    if not (config.vault / MARKER).is_file():
        return []
    try:
        vault = open_vault(config.vault, check_mounts=backends.check_mounts)
        with closing(vault.open_db()) as vault_db:
            summaries = job_summaries(vault_db, finished=0)
    except (VaultError, DatabaseError, sqlite3.Error, OSError) as error:
        logger.warning("couldn't read the unfinished jobs: %s", type(error).__name__)
        return []
    active = [summary for summary in summaries if summary.job.state is JobState.ACTIVE]
    return [_described(summary, tz) for summary in active]


def _described(summary: JobSummary, tz: tzinfo | None) -> Unfinished:
    """Describe an unfinished job for the banner, by its params: its kind, account, folder,
    dates and chosen messages, and how many of its messages are left."""
    job = summary.job
    kinds = {
        ARCHIVE_DELETE: Action.ARCHIVE_DELETE.value,
        ARCHIVE: Action.ARCHIVE.value,
        PLAIN_DELETE: Action.DELETE.value,
    }
    parts = [kinds.get(job.kind, job.kind), job.account]
    params = job.params
    if isinstance(folder := params.get("folder"), str):
        parts.append(folder)
    for key, word in (("after", "from"), ("before", "before")):
        if isinstance(seconds := params.get(key), int):
            day = datetime.fromtimestamp(seconds, UTC).astimezone(tz).date().isoformat()
            parts.append(f"{word} {day}")
    if isinstance(ids := params.get("ids"), list):
        parts.append(count(len(ids), "chosen message"))
    if job.kind in (ARCHIVE_DELETE, PLAIN_DELETE):
        parts.append("expunged" if params.get("server_delete") == EXPUNGE else "to Trash")
    left = sum(summary.items.get(state, 0) for state in _OPEN)
    return Unfinished(
        job.id,
        one_line(" · ".join(parts)),
        left,
        sum(summary.items.values()),
        job.kind in kinds,
    )


def resume(
    reporter: Reporter,
    backends: Backends,
    config: Config,
    job_id: int,
    *,
    logins: Logins,
    batch_size: int = BATCH_SIZE,
) -> None:
    """Carry an unfinished job on, as ``mail-archive jobs resume`` does: a job's body.

    Args:
        reporter: The job's reporter.
        backends: What the run works on.
        config: The run's config.
        job_id: The job.
        logins: How the run logs in.
        batch_size: The most messages in a batch; the engine's own by default.
    """
    _guarded(
        reporter,
        f"carry on job {job_id}",
        lambda: _resume(reporter, backends, config, job_id, logins, batch_size),
    )


def _resume(
    reporter: Reporter,
    backends: Backends,
    config: Config,
    job_id: int,
    logins: Logins,
    batch_size: int,
) -> None:
    """Do what :func:`resume` says, raising what it can expect."""
    vault = open_vault(config.vault, check_mounts=backends.check_mounts)
    with closing(vault.open_db()) as peek:  # Whose job it is, to ask about its login first.
        try:
            job = load_job(peek, job_id)
        except KeyError:
            reporter.note(f"There's no job {job_id} to carry on.", "error")
            return
    account = next((each for each in config.accounts if each.id == job.account), None)
    label = f"job {job_id} of {job.account}"
    if account is None:
        reporter.note(
            f"Can't carry on {label}: the config file doesn't have its account; cancel it instead.",
            "error",
        )
        return
    with closing(connect_database(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        while True:
            if logins.refuses(account):
                reporter.note(f"Can't carry on {label}: {logins.problem(account.id)}", "error")
                return
            with vault_lock(backends.data_dir / LOCK_DIR, vault), closing(vault.open_db()) as db:
                if not _listed(backends, account):
                    reporter.note(_unlisted(label), "error")
                    return
                try:
                    with logins.log_in(account, waits=False) as session:
                        plan = resume_job(
                            vault,
                            db,
                            cache,
                            job_id,
                            host=account.host,
                            port=account.port,
                            username=account.username,
                        )
                        if plan.job is None:
                            reporter.note(f"Job {job_id} had nothing left to do: it is done.")
                            return
                        result = _carry_on(
                            reporter, backends, config, logins, account, session, vault, db,
                            cache, plan, batch_size,
                        )  # fmt: skip
                        if result is None:
                            return
                except LoginInFlight:
                    continue
                except LoginRefused:
                    reporter.note(f"Can't carry on {label}: {logins.problem(account.id)}", "error")
                    return
            break
        if isinstance(result, PlainDeleteResult):
            reporter.note(*_plain_said(label, result))
            return  # Nothing was archived.
        if isinstance(result, DeleteResult):
            reporter.note(*_said(label, result))
        else:
            reporter.note(*_said_archived(label, result))
        failure = _index(reporter, cache, vault, account.id)
        if failure is not None:
            reporter.note(failure, "warning")


def _carry_on(
    reporter: Reporter,
    backends: Backends,
    config: Config,
    logins: Logins,
    account: Account,
    session: ImapSession,
    vault: Vault,
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    plan: ArchivePlan | DeletePlan | PlainDeletePlan,
    batch_size: int,
) -> ArchiveResult | PlainDeleteResult | None:
    """Run a resumed job's plan: an archive & delete's, or a plain delete's on a writable
    session of the job's own, in the mode it was started in, once the server can still delete;
    an archive's through the read-only session alone.

    Returns:
        What the run did; None once it has said the server can't delete now.
    """
    if isinstance(plan, PlainDeletePlan):
        label = f"job {plan.job.id if plan.job is not None else ''} of {account.id}"
        why = why_no_delete(session.capabilities(), str(plan.server_delete))
        if why is not None:
            reporter.note(_not_deleted(label, f"deleting is disabled: {why}"), "error")
            return None
        with writing.log_in(backends, logins, account, waits=False) as writer:
            return _plain_delete_with(
                reporter, backends, config, account, writer, cache, vault, vault_db, plan,
                account.id, batch_size,
            )  # fmt: skip
    if isinstance(plan, DeletePlan):
        label = f"job {plan.job.id if plan.job is not None else ''} of {account.id}"
        why = why_no_delete(session.capabilities(), plan.server_delete)
        if why is not None:
            reporter.note(_disabled(label, why), "error")
            return None
        return _delete_with(
            reporter, backends, logins, account, session, vault, vault_db, cache, plan, account.id,
            batch_size,
        )  # fmt: skip
    reporter.progress(f"Archiving {account.id} 0% (0/{plan.pending:,})")

    def show(event: ArchiveProgress) -> None:
        percent = event.done * 100 // event.total if event.total else 100
        reporter.progress(f"Archiving {account.id} {percent}% ({event.done:,}/{event.total:,})")

    return run_archive(
        session,
        vault,
        vault_db,
        plan,
        progress=show,
        cancel=reporter.job.event,
        batch_size=batch_size,
    )


def _said_archived(label: str, result: ArchiveResult) -> tuple[str, Severity]:
    """Say what a resumed archive did."""
    words = f"{count(result.archived, 'message')} archived from {label}, {size(result.bytes)}"
    if result.already:
        words += f"; {result.already:,} in your vault already"
    if result.failed:
        words += f"; {result.failed:,} couldn't be saved"
    words += _why_failed(result)
    if result.error is not None:
        return f"Archive stopped: {result.error}. So far, {words}.", "error"
    if result.state is JobState.CANCELLED:
        return f"Archive cancelled: {words}.", "warning"
    return f"Carried on: {words}.", "warning" if result.problems else "information"


def cancel(reporter: Reporter, backends: Backends, config: Config, job_id: int) -> None:
    """Cancel an unfinished job for good, as ``mail-archive jobs cancel`` does: a job's body.

    Args:
        reporter: The job's reporter.
        backends: What the run works on.
        config: The run's config.
        job_id: The job.
    """
    _guarded(reporter, f"cancel job {job_id}", lambda: _cancel(reporter, backends, config, job_id))


def _cancel(reporter: Reporter, backends: Backends, config: Config, job_id: int) -> None:
    """Do what :func:`cancel` says, raising what it can expect."""
    vault = open_vault(config.vault, check_mounts=backends.check_mounts)
    # Under the vault's lock, so that no run of the job is under way.
    with vault_lock(backends.data_dir / LOCK_DIR, vault), closing(vault.open_db()) as vault_db:
        try:
            job = cancel_job(vault_db, job_id)
        except KeyError:
            reporter.note(f"There's no job {job_id} to cancel.", "error")
            return
        verified = job_summary(vault_db, job.id).items.get("verified", 0)
        sent = unsettled(vault_db, job.id) if job.kind == PLAIN_DELETE else 0
    if job.kind == PLAIN_DELETE:
        words = (
            f"Cancelled job {job.id}: it won't run again. Mail it hadn't deleted stays on the "
            "server."
        )
        if sent:
            words += (
                f" {count(sent, 'message')} may have been deleted: a run stopped after sending "
                "their delete, before the server said; a sync shows which are still on the "
                "server, and the vault bin keeps a copy of each that was cached."
            )
        reporter.note(words, "warning" if sent else "information")
        return
    words = (
        f"Cancelled job {job.id}: it won't run again. What it archived stays in your vault, "
        "and mail it hadn't deleted stays on the server."
    )
    if job.kind == ARCHIVE_DELETE and verified:
        words += (
            f" Verified but not deleted: {count(verified, 'message')}. A run that lost its "
            "connection while deleting may have left such mail flagged \\Deleted on the server, "
            "where another mail client's expunge or compact could still remove it; each has a "
            "verified copy in your vault."
        )
    reporter.note(words, "warning" if verified else "information")
