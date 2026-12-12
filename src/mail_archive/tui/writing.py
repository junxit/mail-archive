"""Changing mail on the server, from the TUI (#9): ``U``, ``s``, ``m``, ``#`` and ``u``.

Each is a job on a thread worker (D6), whose body here drives
:mod:`mail_archive.core.writes`. The session comes from
:attr:`~mail_archive.backends.Backends.open_writable_session`, the factory that only these
actions use: sync and archive take the read-only one (D9, invariants 1 and 7).

**What each job does.**

- :func:`flags` adds or takes away ``\\Seen`` (``U``) or ``\\Flagged`` (``s``). The list shows
  the change at once and rolls it back if the server refuses
  (:meth:`~mail_archive.tui.app.MailArchiveApp.show_flags`), and the message's vault file is
  renamed to match (D2).
- :func:`move` moves the message to the folder the picker chose (``m``). On Gmail, a message
  listed under All Mail, as a search's hit is, gets the label of the view chosen instead, and
  stays where it was (#233).
- :func:`delete` is a plain delete (``#``): to the server's Trash, written down in the
  deleted-mail bin, with a copy of the bytes in the vault bin when they were cached but never
  archived. Its confirmation has already said whether the vault holds a copy (D9, invariant 1).
- :func:`undo` reverses the last of them (``u``), newest first, from the run's in-memory stack.
- :func:`bulk_delete` is bulk operations' Delete (#15): a plain delete of a folder's mail by
  its dates, in the account's mode, as archive & delete takes mail off (``server_delete``),
  each batch written down in the deleted-mail bin. Its review has already said how many of the
  messages the vault doesn't hold (D9, invariant 1). ``u`` doesn't undo it.

**Logging in (#238).** A write logs in as every other login of the run does, by the reader's
rules (#125): through the run's one :class:`~mail_archive.core.logins.RefusedLogins`, which the
app's :class:`~mail_archive.tui.live.Logins` holds and hands each job. The writable opener is
wired in here, in :func:`_log_in`, since the tripwire keeps every name that writes out of the
app and its logins (#178). So a write's login takes its account's turn: begun while the
reader's, a watcher's or a sync's is on its way, it waits for that one's answer, and takes a
refusal of the same password for its own (#156). It sends no password the server refused,
until ``ctrl+r``'s login works or the password changes (#112, #152); a refusal it meets is
recorded, and said once, as theirs is, so the automatic syncs pass the account over too; and a
login of its that works ends a refusal.

Before it opens anything, a job asks whether its login would be refused without being tried,
as an archive does (#151): if it would, it sends nothing and opens nothing, not even the vault a
delete makes when there is none yet. It says so in the reader's words, with the key that tries
again (:meth:`~mail_archive.tui.live.Logins.problem`), as a job whose login is refused as it is
made does. The read mark that opening a message sets says nothing of a refusal, as it says
nothing when it works: the refusal's own notification said it, and the status bar names the
account. While a refusal stands, the app starts no read mark at all (#318), so its job meets
only a refusal recorded after the app asked.

**The vault's lock.** A flag change and a delete may touch the vault, so they hold it; a move
doesn't touch the vault at all, and holds nothing. A job that can't get the lock says so and
changes nothing. A job takes the lock before it logs in, as ever, but its login doesn't wait
under the lock for another of the account's on its way (#320): it isn't sent, the job lets the
lock go, waits for that login's answer as it asks again whether its own would be refused, and
tries again. So no wait for another login's answer holds the lock, which a command started
meanwhile would find busy. With no vault yet, a delete logs in first, and makes the vault only
once its login is answered, so a refusal met as it logs in makes nothing (#320).

**The read mark and a vault held (#386).** The read mark that opening a message sets asks the
header cache first, before the lock or a login, and sends nothing for a message the cache has
read, or no longer has. It says nothing when it finds the vault's lock held, as a sync's step
after its sweep or an archive holds it: its job changes nothing, tells the app
(:class:`ReadMarkWaits`), with where the message was, and ends, so that no other write waits for
it; the app makes it again once the vault is free, as :func:`vault_free` finds it, while it is
still wanted, and made late it changes only the message it first found
(:attr:`Change.at`). It waits for the lock even for a message with no vault file: an archive
under the lock may be writing that message's file, named for the flags its own fetch read, and
a store made without the lock could land after that fetch, leaving the name without ``S`` (D2).
``U`` taking such a mark back sends nothing while the cache has the message unread, else takes
``\\Seen`` away, as on any read message (:data:`TAKEN_BACK`).

**The password.** The writable opener logs in with the password it is handed, which the run's
refused logins read for the job, and has no way to read the account's own (#320).

**Opening a message** sets ``\\Seen`` through :func:`flags` too, unless
``mark_read_on_open = false`` (D21): :func:`read_on_open` says whether to, so the app asks once
and the job never runs for nothing. The job sends nothing for a message that the header cache
has read, or no longer has, by the time it runs: a read mark is wanted only while the message
is unread, which matters most for one made late, once the vault was free (#386), or once a
write that kept it from starting had ended (#407). Made after the user's change to its message
that kept it from starting, as ``s`` pressed as the message opened, it goes on the undo stack
under that change's step (``beneath``), so that ``u`` takes the user's change back first.

Every error a job can expect becomes a notification with the reason, never a traceback. Server
messages and folder names are untrusted text (D20), which the reporter draws on one line.
"""

import itertools
import logging
import sqlite3
from collections.abc import Callable, Collection, Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from typing import Protocol

from textual.message import Message

from mail_archive.backends import Backends, WritableSessionOpener
from mail_archive.config import Account, Config
from mail_archive.core import clearing, writes
from mail_archive.core.bin import BinError
from mail_archive.core.body_cache import BODIES_DIR, BodyCache
from mail_archive.core.clearing import (
    PlainDeleted,
    Remover,
    delete_plainly,
    deletes_by,
    why_no_delete,
)
from mail_archive.core.db import CACHE, CACHE_FILE, DatabaseError
from mail_archive.core.db import connect as connect_database
from mail_archive.core.imap import ImapError, WritableSession
from mail_archive.core.jobs import BATCH_SIZE, EXPUNGE, TRASH, Reviewed, still_selected
from mail_archive.core.listing import SERVER, Folder, Row
from mail_archive.core.logins import LoginInFlight, LoginRefused, RefusedLogins
from mail_archive.core.state import Detail, Place, attach_vault
from mail_archive.core.sync import LOCK_DIR
from mail_archive.core.vault import (
    MARKER,
    Vault,
    VaultBusy,
    VaultError,
    open_vault,
    vault_lock,
)
from mail_archive.core.writes import (
    MoveFolder,
    ServerCopy,
    Undoable,
    UndoStack,
    WriteRefused,
    server_copy,
)
from mail_archive.credentials import CredentialError
from mail_archive.tui.archiving import ArchiveRequest
from mail_archive.tui.text import one_line, subject
from mail_archive.tui.work import Job, Reporter, Severity

logger = logging.getLogger(__name__)

#: The job kind the app runs one of at a time, so two writes never race on one account.
KIND = "write"

#: What the status bar calls it.
WORDS = "Changing mail on the server"

#: How often the app looks at the vault, in seconds, for a read mark that waits for its lock
#: while no job of the app's own runs, whose end looks itself (#386).
MARK_TRY_SECONDS = 2.0

#: How long a read mark waits for the vault's lock while no job of the app's own runs, in
#: seconds: another command may keep it far longer, as an archive in another terminal does, and
#: the app can't tell when that ends. The next opening of the message, or ``U``, marks it then.
MARK_WAIT_SECONDS = 60.0

#: Where a message is on the server: its account, its folder, as sync lists it, the folder's
#: UIDVALIDITY and its UID there.
type CopyAt = tuple[str, str, int, int]

#: What ``U`` says as it takes back a read mark that waits for the vault, while the header cache
#: has its message unread: the mark never reached the server, so nothing is sent (#386).
TAKEN_BACK = "Left it unread: its read mark hadn't reached the server yet."

#: How many read marks may wait for the vault at once, one for each message, as while an
#: archive holds the lock and the user reads on (#386). Each is made by a job of its own, with a
#: login of its own, once the vault is free, so the bound keeps that run of logins short; past
#: it, the oldest is left to the next opening of its message, or ``U``.
MARK_MOST = 20


@dataclass(frozen=True, slots=True)
class Change:
    """One write the TUI asks for.

    Attributes:
        account: The account whose server it writes to.
        row: The message, as the list showed it.
        add: Flags to add, for a flag change.
        remove: Flags to take away.
        target: Where to move it, for a move or a delete.
        listed: The folder the list showed it in, which on Gmail is the label view it was
            under rather than the folder its rows are synced from (D2), or for a search's hit
            All Mail itself (#233); None to take the folder the message's row names.
        at: For a read mark made late, once the vault was free, where its message was on the
            server as the mark was first tried: so that it changes that message alone, and not
            another that the row's id names by then, as a vault row's id may name another
            message once its file went to the vault bin (#386). None to take what the id names.
    """

    account: Account
    row: Row
    add: frozenset[str] = frozenset()
    remove: frozenset[str] = frozenset()
    target: MoveFolder | None = None
    listed: MoveFolder | None = None
    at: CopyAt | None = None


class Logins(Protocol):
    """How a write logs in, and what it says when a refused login stops it: the app's
    :class:`~mail_archive.tui.live.Logins`, which holds the run's one
    :class:`~mail_archive.core.logins.RefusedLogins` (#238). A job uses both on its own thread,
    never the UI's (D6).
    """

    @property
    def refused(self) -> RefusedLogins:
        """The run's refused logins, which every login of the run goes through."""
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


def refusal(row: Row | None, *, account: Account | None) -> str | None:
    """Say why a row's message can't be changed on the server, before anything is read.

    Args:
        row: The message the reader shows, or None.
        account: Its account as the config file lists it, or None for a retired one (D7).

    Returns:
        Why, or None when it may be changed.
    """
    if row is None:
        return "Nothing to change: no message is chosen."
    if account is None:
        return "Nothing to change: its account is retired, so its server isn't used."
    if row.state.place is Place.ONLY_COPY:
        return "Nothing to change on the server: only your vault has it."
    return None


def trash_folder(folders: Sequence[Folder]) -> MoveFolder | None:
    """Find the Trash folder a plain delete moves mail to, by SPECIAL-USE (D9).

    Args:
        folders: The account's folders, as the sidebar lists them.

    Returns:
        It, or None when the server names none, which disables the delete.
    """
    return next((as_target(folder) for folder in folders if folder.special_use == "\\Trash"), None)


def as_target(folder: Folder) -> MoveFolder:
    """Describe a sidebar folder as a move's target.

    Args:
        folder: The folder.

    Returns:
        What the move needs to know about it, its Gmail label included (D2).
    """
    source = folder.source
    return MoveFolder(
        name=folder.name,
        delimiter=None,
        special_use=folder.special_use,
        label=None if source is None else source.label,
        flag=None if source is None else source.flag,
    )


def read_on_open(config: Config, row: Row | None) -> bool:
    """Say whether opening a message is to mark it read on the server (D21).

    Args:
        config: The run's config, whose ``mark_read_on_open`` turns this off.
        row: The message that was opened, or None.

    Returns:
        True when the server is to be told; False when the setting is off, there is no
        message, it is read already, or the cache doesn't say the server has it.
    """
    if not config.mark_read_on_open or row is None or not row.unread:
        return False
    # A row whose server copy is unknown -- imported mail, or mail no complete sweep has
    # traced -- reads "in your vault" but may be the vault's alone, so opening it would start
    # a writable login and take the vault's lock to warn that the server hasn't got it. The
    # next sync answers the question; until then, opening it changes nothing (D9, D10).
    return (
        row.state.place is not Place.ONLY_COPY
        and row.state.detail is not Detail.SERVER_COPY_UNKNOWN
    )


class ReadMarkWaits(Message):
    """The read mark that opening a message sets found the vault's lock held, as a sync's step
    after its sweep, an archive or another command holds it, and changed nothing: the app makes
    it again once the vault is free, while it is still wanted, rather than say so (#386).

    Attributes:
        job: The read mark's job, which ends next.
        at: Where its message was on the server, as the job found it in the header cache, for
            the mark made late to check it still names it; None when the cache couldn't be read.
    """

    def __init__(self, job: Job, at: CopyAt | None = None) -> None:
        """Make the message.

        Args:
            job: The read mark's job.
            at: Where its message was on the server.
        """
        super().__init__()
        self.job = job
        self.at = at


class ReadMarkUnwanted(Message):
    """A flag change of the user's other than marking read, ``U`` taking ``\\Seen`` away or
    ``s``, is about to be stored on a message, or ``U`` has taken back a read mark that never
    reached the server, leaving the message unread (#407): no read mark that waits for the vault
    for it is wanted any more, whichever of the message's rows it was opened from, as its vault
    row in the Vault scope and its server row in the others name it by different ids. The app
    drops it, so that none made late undoes the change (#386). It comes before the job's end,
    whose look at the vault would make it, and no read mark's job runs meanwhile, as the job
    holds the write slot.

    Attributes:
        at: Where the message is on the server.
    """

    def __init__(self, at: CopyAt) -> None:
        """Make the message.

        Args:
            at: Where the message is on the server.
        """
        super().__init__()
        self.at = at


def vault_free(backends: Backends, config: Config) -> bool:
    """Say whether the vault's lock is free now, for a read mark that waits for it (#386).

    The lock is a lock file, so this runs on a thread worker, never the UI thread (D6). It takes
    the lock and lets it go at once, as nothing else can tell, so that neither a write's job nor
    the write slot waits on the lock while another job or command holds it.

    Args:
        backends: What the run works on.
        config: The run's config.

    Returns:
        False while another job or command holds the lock. True otherwise: with no vault too,
        which a flag change doesn't wait for, or one that can't be opened, which the read
        mark's job then says, as ever.
    """
    if not _vault(config):
        return True
    try:
        opened = open_vault(config.vault, check_mounts=backends.check_mounts)
        with vault_lock(backends.data_dir / LOCK_DIR, opened):
            return True
    except VaultBusy:
        return False
    except VaultError, OSError:
        return True


# --- The jobs -----------------------------------------------------------------------------------


def flags(
    reporter: Reporter,
    backends: Backends,
    config: Config,
    stack: UndoStack,
    change: Change,
    *,
    logins: Logins,
    quiet: bool = False,
    taking_back: bool = False,
    beneath: int = 0,
) -> None:
    """Add or take away flags on one message: a job's body.

    A change of the user's other than marking read tells the app where its message is on the
    server before it is stored (:class:`ReadMarkUnwanted`), so that no read mark that waits for
    the vault for the message is made after it (#386).

    Args:
        reporter: The job's reporter.
        backends: What the run works on.
        config: The run's config.
        stack: The run's undo stack, which the write is pushed onto.
        change: What to change.
        logins: How the run logs in: the app's, so that a password a server refused isn't
            sent again (#238).
        quiet: Whether it is the read mark that opening a message sets (D21), which says
            nothing when it worked; nor when a refused login stops it, which has been said; nor
            when the vault's lock is held, which it tells the app instead
            (:class:`ReadMarkWaits`), to be made again once the vault is free; and which sends
            nothing for a message the header cache has read, or no longer has, asking the cache
            before it takes the lock or logs in, so that it makes no login for nothing (#386).
        taking_back: Whether it is ``U`` taking ``\\Seen`` away from a message whose read mark
            waits for the vault (#386), or was owed while a write ran (#407), shown read: while
            the header cache has the message unread, as it does unless another client read it
            meanwhile, or another read mark of it reached the server first, that mark never did,
            so it sends nothing, takes neither the lock nor a login, and says
            :data:`TAKEN_BACK`; otherwise it takes ``\\Seen`` away, as ``U`` does on any read
            message. Either way it tells the app where the message is first
            (:class:`ReadMarkUnwanted`), so that no read mark of it that waits for the vault,
            from either of its rows, is made after ``U``.
        beneath: How many of the undo stack's newest steps the change goes under: for a read
            mark that a change of the user's to its message kept from starting, that change's,
            so that ``u`` right after takes the user's change back first (#407); else 0.
    """
    at: CopyAt | None = None
    if quiet or taking_back:
        try:
            found = _cached(backends, config, change)
        except VaultError, OSError, DatabaseError, sqlite3.Error:
            pass  # The job meets it again, and says so, as ever.
        else:
            if quiet and not _wanted(change, found):
                return  # Gone, read, or another message by now: no login for nothing (#386).
            if taking_back and found is not None and _has(change, found):
                reporter.post(ReadMarkUnwanted(_at(found)))  # Nor one from its other row.
                reporter.note(TAKEN_BACK)  # Unread still: the read mark is simply not made.
                return
            at = None if found is None else _at(found)

    def body(session: WritableSession, cache: sqlite3.Connection, held: _Held) -> None:
        try:
            copy = _copy(cache, change)
        except WriteRefused:
            if quiet:  # The read mark, of a message the cache no longer has: not wanted (#386).
                return
            raise
        if quiet and not _wanted(change, copy):
            return  # The read mark, of a message read, or another, since it asked (#386).
        if taking_back and _has(change, copy):
            reporter.post(ReadMarkUnwanted(_at(copy)))  # Nor one from its other row.
            reporter.note(TAKEN_BACK)  # Unread again since it asked: nothing to take away.
            return
        if not quiet and "\\Seen" not in change.add:  # U taking \Seen away, or s (#386).
            reporter.post(ReadMarkUnwanted(_at(copy)))
        done = writes.change_flags(
            session,
            cache,
            [copy],
            add=change.add,
            remove=change.remove,
            vault=held.vault,
            vault_db=held.vault_db,
        )
        stack.push(done.undo, beneath=beneath)
        if not quiet:
            reporter.note(f"{done.undo.words}.")

    _run(
        reporter,
        backends,
        config,
        logins,
        change.account,
        body,
        vault=True,
        what="change it",
        quiet=quiet,
        waits=ReadMarkWaits(reporter.job, at) if quiet else None,
    )


def move(
    reporter: Reporter,
    backends: Backends,
    config: Config,
    stack: UndoStack,
    change: Change,
    *,
    logins: Logins,
) -> None:
    """Move one message to another folder: a job's body.

    Args:
        reporter: The job's reporter.
        backends: What the run works on.
        config: The run's config.
        stack: The run's undo stack.
        change: What to move, and where.
        logins: How the run logs in (#238).
    """
    target = change.target
    if target is None:
        return

    def body(session: WritableSession, cache: sqlite3.Connection, held: _Held) -> None:
        copy = _copy(cache, change)
        done = writes.move_messages(session, cache, [copy], target, source=change.listed)
        stack.push(done.undo)
        reporter.note(f"{done.undo.words}: {subject(change.row.subject)}.")

    _run(reporter, backends, config, logins, change.account, body, vault=False, what="move it")


def delete(
    reporter: Reporter,
    backends: Backends,
    config: Config,
    stack: UndoStack,
    change: Change,
    *,
    logins: Logins,
) -> None:
    """Delete one message to the server's Trash, and write it down: a job's body (D9).

    Args:
        reporter: The job's reporter.
        backends: What the run works on.
        config: The run's config.
        stack: The run's undo stack.
        change: What to delete, and the Trash folder to move it to.
        logins: How the run logs in (#238).
    """
    trash = change.target
    if trash is None:
        return

    def body(session: WritableSession, cache: sqlite3.Connection, held: _Held) -> None:
        if held.vault is None or held.vault_db is None:  # create=True made it, so this is a bug.
            raise VaultError("the vault is needed to write a delete down, and it isn't there")
        copy = _copy(cache, change)
        bodies = BodyCache(backends.data_dir / BODIES_DIR, limit=config.body_cache_bytes)
        done = writes.plain_delete(
            session, cache, held.vault, held.vault_db, [copy], trash, bodies=bodies
        )
        stack.push(done.undo)
        kept = " A copy of it waits in the vault bin." if done.kept else ""
        reporter.note(f"{done.undo.words}.{kept}")

    # A delete is written down in the vault's deleted-mail bin (D9), so the vault is made for
    # it if there isn't one yet, as the first archive makes it.
    _run(
        reporter,
        backends,
        config,
        logins,
        change.account,
        body,
        vault=True,
        create=True,
        what="delete it",
    )


#: What the status bar calls Bulk Delete while it runs.
BULK_WORDS = "Deleting"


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
    """Bulk Delete: a plain delete of the mail a request names, by its dates (#15): a job's
    body (D9, invariant 1). It takes only the messages its review counted that the last sync
    still finds under the same folder, UIDVALIDITY and UID, never mail a sync brought in since.

    It needs no vault copy. It takes the rows archive & delete would select, the mail removed
    from the vault among them (:func:`~mail_archive.core.jobs.selected_ids`), off the server in
    the account's mode, as archive & delete would (``server_delete``; on Gmail, to Trash), in
    batches of one folder and UIDVALIDITY, each confirmed by ``UID SEARCH`` and written down in
    the deleted-mail bin (:func:`~mail_archive.core.clearing.delete_plainly`), with the bytes of
    cached mail never archived kept in the vault bin, as ``#`` keeps them. It holds the vault's
    lock throughout, as an archive does; ``ctrl+x`` stops it between batches. ``u`` doesn't undo
    it: the mail is in Trash, or expunged, and the bin says what went.

    Args:
        reporter: The job's reporter.
        backends: What the run works on.
        config: The run's config.
        request: What to delete: a folder, or a Gmail view, with its dates.
        logins: How the run logs in (#238).
        batch_size: The most messages each delete names.
    """
    account = request.account

    def body(session: WritableSession, cache: sqlite3.Connection, held: _Held) -> None:
        if held.vault is None or held.vault_db is None:  # create=True made it, so this is a bug.
            raise VaultError("the vault is needed to write a delete down, and it isn't there")
        capabilities = session.capabilities()
        mode = deletes_by(account.server_delete, capabilities)
        trash = clearing.trash_folder(cache, account.id) if mode == TRASH else None
        why = why_no_delete(capabilities, mode)
        if why is None and mode == TRASH and trash is None:
            why = clearing.no_trash(capabilities)
        if why is not None:
            raise WriteRefused(f"deleting is disabled on this server: {why}.")
        # Only what the review counted, still under the same folder, UIDVALIDITY and UID (#15).
        ids = still_selected(cache, account.id, rows)
        copies = [copy for row in ids if (copy := server_copy(cache, SERVER, row)) is not None]
        if not copies:
            reporter.note(
                f"Nothing deleted from {request.label}: the mail you reviewed has left the "
                "server, or its folder was renumbered, since the review; review it again.",
                "warning",
            )
            return
        if trash is not None and any(copy.folder == trash for copy in copies):
            raise WriteRefused(f"{one_line(trash)} is where deleting moves mail to.")
        remover = Remover(session, cache, account.id, server_delete=mode, trash=trash)
        bodies = BodyCache(backends.data_dir / BODIES_DIR, limit=config.body_cache_bytes)
        tally = _Tally(total=len(copies))
        reporter.progress(_bulk_progress(request.short, tally))
        for batch in _bulk_batches(copies, batch_size):
            if reporter.stopping:
                break
            try:
                done = delete_plainly(
                    remover,
                    cache,
                    held.vault,
                    held.vault_db,
                    batch,
                    bodies=bodies,
                    now=datetime.now(UTC),
                )
            except ImapError as error:  # Said with what went before it, which stays deleted.
                words, _ = _bulk_said(request.label, tally, mode, trash, stopped=True)
                reporter.note(f"{words} It stopped: {error}; a sync shows what is left.", "error")
                return
            tally.add(done, len(batch))
            reporter.progress(_bulk_progress(request.short, tally))
        reporter.note(*_bulk_said(request.label, tally, mode, trash, stopped=reporter.stopping))

    _run(
        reporter,
        backends,
        config,
        logins,
        account,
        body,
        vault=True,
        create=True,
        what=f"delete mail from {request.label}",
    )


@dataclass(slots=True)
class _Tally:
    """What Bulk Delete has done so far.

    Attributes:
        total: How many messages it set out to delete.
        done: How many batches' messages it has sent, or found gone.
        deleted: How many left the server.
        in_vault: Of those, how many the vault holds.
        absent: How many were gone already.
        left: Why the server kept the others, with how many of each.
    """

    total: int
    done: int = 0
    deleted: int = 0
    in_vault: int = 0
    absent: int = 0
    left: dict[str, int] = field(default_factory=dict)

    def add(self, batch: PlainDeleted, size: int) -> None:
        """Count a batch in."""
        self.done += size
        self.deleted += batch.deleted
        self.in_vault += batch.in_vault
        self.absent += batch.absent
        for why in batch.left.values():
            self.left[why] = self.left.get(why, 0) + 1


def _bulk_batches(copies: Sequence[ServerCopy], size: int) -> Iterable[list[ServerCopy]]:
    """Split messages into batches of at most ``size``, each of one folder and UIDVALIDITY, in
    their order."""
    for _, place in itertools.groupby(copies, key=lambda copy: (copy.folder, copy.uidvalidity)):
        for batch in itertools.batched(place, size, strict=False):
            yield list(batch)


def _bulk_progress(label: str, tally: _Tally) -> str:
    """Say how far Bulk Delete has got, such as ``Deleting INBOX 53% (128/240)``."""
    percent = tally.done * 100 // tally.total if tally.total else 100
    return f"{BULK_WORDS} {label} {percent}% ({tally.done:,}/{tally.total:,})"


def _bulk_said(
    label: str, tally: _Tally, mode: str, trash: str | None, *, stopped: bool
) -> tuple[str, Severity]:
    """Say what Bulk Delete did, and how sure the notification is."""
    where = "expunged" if mode == EXPUNGE else f"in {one_line(trash or 'Trash')}"
    words = f"{tally.deleted:,} of {tally.total:,} deleted from {label}, {where}"
    if tally.in_vault:
        words += f"; {tally.in_vault:,} stay in your vault"
    if tally.absent:
        words += f"; {tally.absent:,} had gone already"
    for why, number in sorted(tally.left.items(), key=lambda pair: -pair[1])[:3]:
        words += f"; {number:,} still on the server: {why}"
    words += ". The deleted-mail bin records each."
    if stopped:
        return f"Delete stopped: {words} The rest stays on the server.", "warning"
    return f"Deleted: {words}", "warning" if tally.left else "information"


def undo(
    reporter: Reporter,
    backends: Backends,
    config: Config,
    stack: UndoStack,
    account: Account,
    step: Undoable,
    *,
    logins: Logins,
) -> None:
    """Reverse the last write: a job's body.

    The step comes off the stack once the server and the vault are open, so that a failure
    that never reached either -- the vault held by another command, a login refused -- leaves
    it there to try again, as its note says; while a server's refusal, or an undo that got
    part of the way, takes it off, so it isn't tried again and again.

    Args:
        reporter: The job's reporter.
        backends: What the run works on.
        config: The run's config.
        stack: The run's undo stack, which the step comes off once the undo can run.
        account: The account whose server it writes to.
        step: What to reverse.
        logins: How the run logs in (#238).
    """

    def body(session: WritableSession, cache: sqlite3.Connection, held: _Held) -> None:
        stack.pop()
        said = writes.undo(session, cache, step, vault=held.vault, vault_db=held.vault_db)
        reporter.note(said)

    _run(reporter, backends, config, logins, account, body, vault=True, what="undo it")


# --- Running one -------------------------------------------------------------------------------


#: What a job's body does, given the session, the header cache, and the vault it holds.
type Body = Callable[[WritableSession, sqlite3.Connection, "_Held"], None]


@dataclass(frozen=True, slots=True)
class _Held:
    """The vault a job holds, when it holds one.

    Attributes:
        vault: The vault, or None for a job that doesn't touch it.
        vault_db: ``vault.db``, or None.
    """

    vault: Vault | None
    vault_db: sqlite3.Connection | None


def _copy(cache: sqlite3.Connection, change: Change) -> ServerCopy:
    """Find the message a change names on the server, as the cache has it now.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        change: What to change.

    Returns:
        The message.

    Raises:
        WriteRefused: If the server has no present copy of it any more, as after a sync.
    """
    copy = server_copy(cache, change.row.kind, change.row.id)
    if copy is None:
        raise WriteRefused(
            "the server no longer has this message, as far as the last sync saw; sync, then "
            "try again."
        )
    if copy.account != change.account.id:
        raise WriteRefused("that message belongs to another account now; sync, then try again.")
    return copy


def _cached(backends: Backends, config: Config, change: Change) -> ServerCopy | None:
    """Find the message a change names on the server, as the header cache has it now, before
    the job takes the vault's lock or logs in: on the job's thread, never the UI thread (D6).
    ``vault.db`` is attached for reading, without the lock, when there is a vault.

    Args:
        backends: What the run works on.
        config: The run's config.
        change: What to change.

    Returns:
        The message, or None when the cache has no present copy of it any more.

    Raises:
        VaultError: If the vault can't be opened.
        OSError: If its directory can't be read.
        DatabaseError: If a database can't be used.
        sqlite3.Error: The same.
    """
    opened = (
        open_vault(config.vault, check_mounts=backends.check_mounts) if _vault(config) else None
    )
    with closing(connect_database(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with attach_vault(cache, opened):
            return server_copy(cache, change.row.kind, change.row.id)


def _has(change: Change, copy: ServerCopy) -> bool:
    """Whether a message has a change already: each flag it adds, and none it takes away.

    Args:
        change: The change.
        copy: The message, as the cache has it.

    Returns:
        True when storing the change would change nothing.
    """
    return change.add <= copy.flags and not change.remove & copy.flags


def _wanted(change: Change, copy: ServerCopy | None) -> bool:
    """Whether a read mark is still wanted, as the header cache has its message (#386): the
    cache has it, of the mark's account, without the change made; and, for a mark made late,
    where the mark first found it, so that a row's id that names another message by then
    changes nothing.

    Args:
        change: The read mark.
        copy: The message, as the cache has it now, or None when it has none.

    Returns:
        True when the read mark is to be made.
    """
    return (
        copy is not None
        and copy.account == change.account.id
        and not _has(change, copy)
        and (change.at is None or _at(copy) == change.at)
    )


def _at(copy: ServerCopy) -> CopyAt:
    """Say where a message is on the server.

    Args:
        copy: The message.

    Returns:
        Its account, folder, the folder's UIDVALIDITY, and its UID.
    """
    return (copy.account, copy.folder, copy.uidvalidity, copy.uid)


def _run(
    reporter: Reporter,
    backends: Backends,
    config: Config,
    logins: Logins,
    account: Account,
    body: Body,
    *,
    vault: bool,
    what: str,
    create: bool = False,
    quiet: bool = False,
    waits: ReadMarkWaits | None = None,
) -> None:
    """Open what a write needs, run it, and turn every error it can expect into a note.

    Args:
        reporter: The job's reporter.
        backends: What the run works on.
        config: The run's config.
        logins: How the run logs in (#238).
        account: The account whose server it writes to.
        body: What to do, given the session, the cache and the vault it holds.
        vault: Whether it may touch the vault, and so holds the vault's lock.
        what: What it was trying to do, for a refusal: ``"delete it"``.
        create: Whether to make the vault when there isn't one, as a delete does, since it is
            written down there (D9).
        quiet: Whether to say nothing of a refused login, as the read mark that opening a
            message sets doesn't: the refusal's own notification said it, and the status bar
            names the account.
        waits: For a job that a vault whose lock another job or command holds has wait rather
            than say so, as the read mark does, what it tells the app then: it changes nothing,
            and the app makes it again once the vault is free (#386). None for any other job.
    """
    try:
        _attempt(backends, config, logins, account, body, vault=vault, create=create)
    except WriteRefused as error:
        reporter.note(f"Didn't {what}: {error}", "warning")
    except LoginRefused:  # Refused now, or before; in the reader's words, not the server's.
        if not quiet:
            reporter.note(f"Can't {what}: {logins.problem(account.id)}", "error")
    except VaultBusy:
        # Turned away with nothing changed: as a rule before its login, though after it in
        # _try()'s branch with no vault yet, when one is made just then. The app makes it again.
        if waits is not None:
            reporter.post(waits)
        else:
            reporter.note(
                f"Can't {what} yet: another mail-archive command is using the vault; try "
                "again once it has finished",
                "warning",
            )
    except (BinError, VaultError) as error:  # VaultGone too: a drive pulled meanwhile.
        reporter.note(f"Can't {what}: {error}", "error")
    except (ImapError, CredentialError) as error:
        reporter.note(f"Can't {what}: {error}", "error")
    except OSError as error:
        why = error.strerror or str(error)
        reporter.note(f"Can't {what}: the vault can't be changed: {why}", "error")
    except (DatabaseError, sqlite3.Error) as error:
        reporter.note(f"Can't {what}: a database can't be used: {error}", "error")


def _attempt(
    backends: Backends,
    config: Config,
    logins: Logins,
    account: Account,
    body: Body,
    *,
    vault: bool,
    create: bool = False,
) -> None:
    """Do what :func:`_run` says, raising what it can expect.

    It asks first whether the account's login would be refused without being tried, as an
    archive does (#151), so that a refusal that stands opens nothing, not even the vault a
    delete would make (#238); asking waits for the answer of a login of the account on its way
    (#239), with no lock held. Then :func:`_try` makes one try at the write, whose login doesn't
    wait for its account's turn under the vault's lock (#320): if another login of the account
    set off since it asked, as a watcher's reconnection may, its own isn't sent, the try lets
    the lock go, and this asks again, which waits for that login's answer, then tries again. So
    no wait for another login's answer is under the lock, which a command started meanwhile
    would find busy. Each try waits for the answer of a login that set off since the last one
    asked, so tries don't spin.

    Raises:
        LoginRefused: If the account's login is refused, now or before (#238).
    """
    while True:
        if logins.refused.refuses(account.id, partial(backends.read_password, account)):
            raise logins.refused.passed_over(account.id)  # As the login itself would (#271).
        try:
            _try(backends, config, logins, account, body, vault=vault, create=create)
        except LoginInFlight:  # Set off since it asked: waited for without the lock (#320).
            continue
        return


def _try(
    backends: Backends,
    config: Config,
    logins: Logins,
    account: Account,
    body: Body,
    *,
    vault: bool,
    create: bool,
) -> None:
    """Make one try at a write, once its login has been asked about, as :func:`_attempt` says.

    ``vault.db`` is attached to the header cache either way, so that the write can tell whether
    the vault holds a copy; only a job that may change the vault holds its lock and opens its
    own connection to it. Such a job takes the lock before it logs in, as ever, so that a
    command whose turn comes while it logs in, such as a sync's after its sweep, finds the vault
    busy rather than the write; and so that a vault another command holds stops the write with
    no login made. Its login doesn't wait under the lock for another of the account's (#320).
    With no vault yet, there is no lock to hold: the login comes first, waiting for its turn as
    any login does, and a delete makes the vault only once its login is answered, so that a
    refusal met as the login is made makes nothing (#320); a vault found busy then stops the job,
    and its session logs out as the ``with`` block ends, as on every error. A job that doesn't
    touch the vault holds no lock, and its login waits for its turn as any login does.

    Raises:
        LoginInFlight: If the job holds the vault's lock, and another login of the account is on
            its way, so that this one wasn't sent; the lock is let go as it is raised (#320).
        LoginRefused: If the account's login is refused, now or before (#238).
    """
    if vault and _vault(config):  # The lock first, as ever; the login, under it, doesn't wait.
        opened = open_vault(config.vault, check_mounts=backends.check_mounts)
        with (
            closing(connect_database(backends.data_dir / CACHE_FILE, CACHE)) as cache,
            vault_lock(backends.data_dir / LOCK_DIR, opened),
            closing(opened.open_db()) as vault_db,
            attach_vault(cache, opened),
            _log_in(backends, logins, account, waits=False) as session,
        ):
            body(session, cache, _Held(opened, vault_db))
        return
    with _log_in(backends, logins, account) as session:  # No lock to hold yet: it may wait.
        opened = (
            open_vault(config.vault, create=create, check_mounts=backends.check_mounts)
            if create or _vault(config)
            else None
        )
        with closing(connect_database(backends.data_dir / CACHE_FILE, CACHE)) as cache:
            if opened is None or not vault:
                with attach_vault(cache, opened):
                    body(session, cache, _Held(None, None))
                return
            with (
                vault_lock(backends.data_dir / LOCK_DIR, opened),
                closing(opened.open_db()) as vault_db,
                attach_vault(cache, opened),
            ):
                body(session, cache, _Held(opened, vault_db))


def _log_in(
    backends: Backends, logins: Logins, account: Account, *, waits: bool = True
) -> WritableSession:
    """Log in to change an account's mail, on the job's thread, through the run's refused logins
    (#238): taking the account's turn, and not with a password its server refused, until that
    refusal has ended. A refusal it meets is recorded, and said once; a login that works ends
    one.

    Args:
        backends: What the run works on: how it reads a password, and its writable opener.
        logins: How the run logs in.
        account: The account.
        waits: Wait for the account's turn while another login of it is on its way; one made
            under the vault's lock doesn't (#320).

    Returns:
        The session, to be used in a ``with`` block.

    Raises:
        LoginRefused: If the server refuses the login, now or before.
        LoginInFlight: If it doesn't wait, and another login of the account is on its way, so
            that this one wasn't sent (#320).
        ImapError: If the server can't be reached, or fails the login only for now; or another
            login of the account had no answer in time, so that this one wasn't sent.
        CredentialError: If the account's password can't be read.
    """
    return logins.refused.log_in(
        account.id,
        partial(backends.read_password, account),
        partial(_open_with, backends.open_writable_session, account),
        waits=waits,
    )


def log_in(
    backends: Backends, logins: Logins, account: Account, *, waits: bool = True
) -> WritableSession:
    """Log in to change an account's mail, as a write does (:func:`_log_in`): for archive &
    delete's delete step (#15), on the session of its job's own, which the engine hands only the
    UIDs whose vault copies it has verified (D9, invariant 1).

    Args:
        backends: What the run works on.
        logins: How the run logs in.
        account: The account: the one the job was journaled for.
        waits: Wait for the account's turn; one made under the vault's lock doesn't (#320).

    Returns:
        The session, to be used in a ``with`` block.
    """
    return _log_in(backends, logins, account, waits=waits)


def _open_with(
    open_session: WritableSessionOpener, account: Account, password: str
) -> WritableSession:
    """Log in to change an account's mail, with the password read for it.

    However the login ends, the password leaves this frame, which the traceback of a failed
    login keeps, as when the server can't be reached: a crash screen that shows local
    variables, as Textual's does, can't show it (D16).

    Args:
        open_session: The run's writable session opener.
        account: The account.
        password: The password.

    Returns:
        The session.
    """
    try:
        return open_session(account, password=password)
    finally:
        del password  # Out of tracebacks that show local variables (D16).


def _vault(config: Config) -> bool:
    """Whether the vault is there, so a write can read what it holds and rename its files.

    Args:
        config: The run's config.

    Returns:
        True when the vault's marker is there. Without a vault nothing is archived, so a flag
        change renames nothing and a delete keeps no copy; it still changes the server.
    """
    return (config.vault / MARKER).is_file()


def flag_change(row: Row, *, flag: str) -> tuple[frozenset[str], frozenset[str]]:
    """Work out which way a toggle goes for a row: add the flag, or take it away.

    Args:
        row: The message, as the list showed it.
        flag: ``\\Seen`` or ``\\Flagged``.

    Returns:
        The flags to add, and those to take away.
    """
    has = row.starred if flag == "\\Flagged" else not row.unread
    return (frozenset(), frozenset({flag})) if has else (frozenset({flag}), frozenset())


def shown_flags(row: Row, add: Iterable[str], remove: Iterable[str]) -> tuple[bool, bool]:
    """Work out what the list is to show at once for a flag change, before the server answers.

    Args:
        row: The message.
        add: The flags being added.
        remove: Those being taken away.

    Returns:
        Whether it reads as unread, and whether it reads as starred.
    """
    added, removed = frozenset(add), frozenset(remove)
    unread = row.unread
    starred = row.starred
    if "\\Seen" in added:
        unread = False
    if "\\Seen" in removed:
        unread = True
    if "\\Flagged" in added:
        starred = True
    if "\\Flagged" in removed:
        starred = False
    return unread, starred


def no_trash(name: str) -> str:
    """Say that an account has no Trash folder, so nothing can be deleted to it.

    Args:
        name: The account's name. Untrusted text (D20).

    Returns:
        The note.
    """
    return (
        f"Can't delete it: {one_line(name)}'s server names no Trash folder, and mail-archive "
        "never expunges mail you didn't ask it to (D9)."
    )
