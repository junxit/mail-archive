"""Archive & delete's server side (#14): verified mail taken off the server, by UID alone.

:func:`mail_archive.core.jobs.run_archive_delete` runs an archive & delete job. It archives and
verifies each batch through the read-only session, then hands the UIDs whose vault copies it has
verified against the disk, in the job, under their UIDVALIDITY, to the :class:`Remover` here,
which takes them off the server on a writable session of its own, opened for the job and used
for nothing else (D6; D9, invariant 1). This module stands apart from ``jobs.py``, which never
names a session that can write (``tests/core/test_read_only_sessions.py``).

**The delete step**, for each batch (:meth:`Remover.remove`):

1. ``SELECT`` the folder read-write, and check that its UIDVALIDITY is still the one the copies
   were verified under; if not, nothing more is sent, and the batch fails (D9, invariant 4).
2. ``UID SEARCH`` the UIDs, so that only the messages there now are named.
3. In trash mode (``server_delete = "trash"``, the default), ``UID MOVE`` them to the Trash
   folder SPECIAL-USE names, or on a server without MOVE, ``UID COPY`` then ``UID STORE
   \\Deleted`` and ``UID EXPUNGE`` of the copied UIDs; in expunge mode, ``UID STORE
   +FLAGS.SILENT (\\Deleted)`` then ``UID EXPUNGE`` of those UIDs. Never a plain ``EXPUNGE``
   (D9, invariant 2): the writable session's wire guard refuses one.
4. ``UID SEARCH`` again: what it no longer finds is what left the folder. A tagged ``OK`` is
   never taken as the answer, since a ``UID MOVE`` naming a message no longer there gets one too.

Then :meth:`Remover.written_down` writes it down in the header cache
(:func:`~mail_archive.core.writes.record_removed`): the rows out of the folder's list and, in
trash mode, into Trash's, so the vault copies read "server copy in Trash" (D9, invariant 3).

**Gmail.** Deleting moves mail from All Mail to ``[Gmail]/Trash``, whatever ``server_delete``
says (D2, :func:`deletes_by`): expunging from All Mail does what the account's Gmail settings
say, which may be to keep the mail, and isn't observed here.

**What the server must offer** (:func:`why_no_delete`): trash mode needs MOVE, or UIDPLUS for
the copy fallback; expunge mode needs UIDPLUS, whose ``UID EXPUNGE`` it sends. Without them, the
command line refuses archive & delete, with the reason, before anything is journaled, and
archiving still works (PLAN §5.6); the TUI's delete actions say the same (#15).

**Bulk Delete (#15)** is a plain delete, which needs no vault copy (D9, invariant 1), and it
goes through the same step, in the account's mode: :func:`delete_plainly` takes a batch off the
server with :meth:`Remover.remove`, then writes it down in the deleted-mail bin, with the vault
bin's copy of cached mail that was never archived, as ``#``'s plain delete does
(:func:`~mail_archive.core.writes.write_down_plain_deletes`).

Nothing here imports Textual, and nothing runs on the UI thread (D6). Folder names and server
messages are untrusted text (D20).
"""

import logging
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from mail_archive.core.body_cache import BodyCache
from mail_archive.core.imap import NO_UID_EXPUNGE, NO_UIDPLUS, ImapCommandError, WritableSession
from mail_archive.core.jobs import EXPUNGE, TRASH, Removal
from mail_archive.core.state import TRASH as TRASH_USE
from mail_archive.core.vault import Vault
from mail_archive.core.writes import ServerCopy, record_removed, write_down_plain_deletes

logger = logging.getLogger(__name__)

#: Why trash mode can't delete on Gmail when sync lists no Trash folder: there, deleting is
#: always a move to Trash (D2), so ``server_delete`` can't help.
_NO_TRASH_FOLDER = (
    "the server names no Trash folder (SPECIAL-USE \\Trash) that sync lists, so mail can't be "
    "moved there: sync first"
)

#: Why trash mode can't delete on an account whose server names no Trash folder.
NO_TRASH = _NO_TRASH_FOLDER + ', or set server_delete to "expunge" for this account'

#: The capability Gmail's IMAP offers, where deleting is a move to Trash (D2).
_GMAIL = "X-GM-EXT-1"

#: Why a batch's delete sent nothing: the folder was renumbered since its copies were verified.
_RENUMBERED = (
    "its folder was renumbered (a new UIDVALIDITY) between the check of its vault copy and the "
    "delete, so nothing was deleted: its UID may now name another message; sync, then archive "
    "& delete again"
)

#: Why a message the delete named is still in its folder, when the server didn't say.
_KEPT = "the server still has it in the folder after the delete; nothing else was sent for it"

#: What a refused delete may leave, when it flags before it expunges: in expunge mode, and by
#: the copy fallback of a server without MOVE.
MAY_BE_FLAGGED = (
    "; it may be left flagged \\Deleted, so another mail client's expunge or compact could still "
    "remove it: clear that flag there to keep it on the server"
)


def no_trash(capabilities: Collection[str]) -> str:
    """Say why trash mode can't delete when sync lists no Trash folder.

    Args:
        capabilities: What the server offers.

    Returns:
        :data:`NO_TRASH`; on Gmail without its advice, since deleting there is always a move to
        Trash (D2), whatever ``server_delete`` says.
    """
    return _NO_TRASH_FOLDER if _GMAIL in capabilities else NO_TRASH


def overridden_on_gmail(server_delete: str | None, capabilities: Collection[str]) -> bool:
    """Whether an account's ``server_delete = "expunge"`` gives way to Gmail's move to Trash.

    Args:
        server_delete: The account's ``server_delete`` setting, or None for the default.
        capabilities: What the server offers.

    Returns:
        Whether the setting asks to expunge on Gmail, where deleting moves mail to Trash (D2).
    """
    return server_delete == EXPUNGE and _GMAIL in capabilities


def deletes_by(server_delete: str | None, capabilities: Collection[str]) -> str:
    """Work out how archive & delete takes an account's mail off its server.

    Args:
        server_delete: The account's ``server_delete`` setting, or None for the default.
        capabilities: What the server offers.

    Returns:
        :data:`~mail_archive.core.jobs.TRASH` or :data:`~mail_archive.core.jobs.EXPUNGE`: on
        Gmail always TRASH, since deleting there moves mail from All Mail to Trash (D2).
    """
    if _GMAIL in capabilities:
        return TRASH
    return EXPUNGE if server_delete == EXPUNGE else TRASH


def why_no_delete(capabilities: Collection[str], server_delete: str) -> str | None:
    """Say why a server can't take mail off as archive & delete would, if it can't.

    Args:
        capabilities: What the server offers.
        server_delete: How it would: TRASH or EXPUNGE (:func:`deletes_by`).

    Returns:
        Why not, for the user; or None when it can.
    """
    if server_delete == EXPUNGE:
        return None if "UIDPLUS" in capabilities else NO_UID_EXPUNGE
    return None if {"MOVE", "UIDPLUS"} & set(capabilities) else NO_UIDPLUS


def trash_folder(cache: sqlite3.Connection, account: str) -> str | None:
    """Find an account's Trash folder, as SPECIAL-USE names it and sync lists it.

    Args:
        cache: The header cache.
        account: The account id.

    Returns:
        Its name, or None when sync lists none; the first by name, should two claim it.
    """
    row = cache.execute(
        "SELECT name FROM folders WHERE account = ? AND special_use = ? AND listed = 1 "
        "AND selectable = 1 ORDER BY name LIMIT 1",
        (account, TRASH_USE),
    ).fetchone()
    return None if row is None else row[0]


class Remover:
    """Archive & delete's delete step on a writable session
    (:class:`~mail_archive.core.jobs.DeleteStep`).

    The caller opens the session for the job, with ``open_writable_session``, and logs it out
    at the job's end, as each of #9's writes does (D6).
    """

    def __init__(
        self,
        session: WritableSession,
        cache: sqlite3.Connection,
        account: str,
        *,
        server_delete: str,
        trash: str | None,
    ) -> None:
        """Set the step up.

        Args:
            session: A writable session on the account's server.
            cache: The header cache, where what left is written down.
            account: The account id.
            server_delete: TRASH or EXPUNGE, as the job records it.
            trash: The Trash folder, as sync lists it, which trash mode needs.

        Raises:
            ValueError: If ``server_delete`` is neither, or trash mode has no Trash folder.
        """
        if server_delete not in (TRASH, EXPUNGE):
            raise ValueError(f"server_delete must be {TRASH!r} or {EXPUNGE!r}")
        if server_delete == TRASH and trash is None:
            raise ValueError("deleting to Trash needs the server's Trash folder")
        self._session = session
        self._cache = cache
        self._account = account
        self._server_delete = server_delete
        self._trash = trash if server_delete == TRASH else None

    @property
    def trash(self) -> str | None:
        """The Trash folder mail goes to, in trash mode; None in expunge mode."""
        return self._trash

    def remove(self, folder: str, uidvalidity: int, uids: Sequence[int]) -> Removal:
        """Take verified messages off the server, and confirm it with ``UID SEARCH``.

        Args:
            folder: Their folder, as sync lists it.
            uidvalidity: The UIDVALIDITY their copies were verified under.
            uids: Their UIDs.

        Returns:
            What left the folder, what is still there, and what wasn't there to begin with; or
            why nothing was sent.

        Raises:
            ImapConnectionError: If the connection is lost: the run stops, and the next run
                tries these messages again from where the journal left them.
        """
        capabilities = self._session.capabilities()
        why = why_no_delete(capabilities, self._server_delete)
        if why is not None:
            return Removal(refused=why)
        if self._trash is not None and folder == self._trash:
            return Removal(refused="it is in Trash already, so nothing was moved")
        try:
            opened = self._session.select(folder)
        except ImapCommandError as error:
            return Removal(refused=f"the server won't open its folder to delete it: {error}")
        if opened.uidvalidity != uidvalidity:
            return Removal(refused=_RENUMBERED)
        try:
            there = set(self._session.search_uids(uids))
        except ImapCommandError as error:
            return Removal(refused=f"the server couldn't say whether it is there: {error}")
        absent = frozenset(set(uids) - there)
        if not there:
            return Removal(absent=absent)
        wanted = sorted(there)
        refusal = None
        copied = None
        try:
            if self._trash is not None:
                copied = self._session.move(wanted, self._trash).copied
            else:
                self._session.expunge(wanted)
        except ImapCommandError as error:
            # It may have taken some of them, as a copy fallback cut short can: the search
            # below tells. What it kept may be left flagged, when a UID STORE went through
            # before a refused UID EXPUNGE.
            refusal = f"the server refused the delete: {error}"
            if self._trash is None or "MOVE" not in capabilities:
                refusal += MAY_BE_FLAGGED
        try:
            still = set(self._session.search_uids(wanted))
        except ImapCommandError as error:
            unknown = f"the server couldn't say whether it was deleted: {error}; a sync will tell"
            return Removal(kept=dict.fromkeys(wanted, unknown), absent=absent)
        gone: dict[int, tuple[int, int] | None] = {}
        for uid in wanted:
            if uid in still:
                continue
            new = None if copied is None else copied.uids.get(uid)
            gone[uid] = None if copied is None or new is None else (copied.uidvalidity, new)
        kept = {uid: refusal or _KEPT for uid in wanted if uid in still}
        return Removal(gone=gone, kept=kept, absent=absent)

    def written_down(
        self, folder: str, uidvalidity: int, gone: Mapping[int, tuple[int, int] | None]
    ) -> None:
        """Write down in the header cache what left the server.

        Args:
            folder: The folder it left.
            uidvalidity: Its UIDVALIDITY.
            gone: Each UID, with its Trash UIDVALIDITY and UID, where known.
        """
        record_removed(self._cache, self._account, folder, uidvalidity, gone, trash=self._trash)


@dataclass(frozen=True, slots=True)
class PlainDeleted:
    """What a plain delete of one batch did (Bulk Delete, #15).

    Attributes:
        deleted: How many messages left the server, as ``UID SEARCH`` confirmed.
        in_vault: Of those, how many the vault holds a copy of.
        kept: Of those, how many had their cached bytes copied into the vault bin.
        left: The UIDs the server still has, each with why. Untrusted text (D20).
        absent: How many weren't in the folder any more, so nothing was sent for them.
    """

    deleted: int = 0
    in_vault: int = 0
    kept: int = 0
    left: Mapping[int, str] = field(default_factory=dict)
    absent: int = 0


def delete_plainly(
    remover: Remover,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    copies: Sequence[ServerCopy],
    *,
    bodies: BodyCache | None,
    now: datetime,
) -> PlainDeleted:
    """Take a batch of mail the user chose to delete off the server: Bulk Delete's step (#15).

    A plain delete needs no vault copy (D9, invariant 1). It goes as archive & delete's delete
    step goes (:meth:`Remover.remove`): ``SELECT``, a check that the folder's UIDVALIDITY is
    the one the rows were read under, ``UID SEARCH``, the move to Trash or the expunge of those
    UIDs alone, then ``UID SEARCH`` again, whose answer says what left. Then what left is
    written down: the header cache's rows (:meth:`Remover.written_down`), then the deleted-mail
    bin (:func:`~mail_archive.core.writes.write_down_plain_deletes`). The caller holds the
    vault's lock.

    Args:
        remover: The delete step, on the job's writable session, in the account's mode.
        cache: The header cache, with ``vault.db`` attached.
        vault: The vault.
        vault_db: ``vault.db``.
        copies: The messages, all of one folder, under one UIDVALIDITY.
        bodies: The On Demand cache, whose bytes are kept for mail never archived; or None.
        now: When they are deleted.

    Returns:
        What it did.

    Raises:
        ValueError: If ``copies`` is empty, or spans folders or UIDVALIDITYs.
        ImapConnectionError: If the connection is lost; what the server took before then is
            found gone by the next sync.
    """
    places = {(copy.folder, copy.uidvalidity) for copy in copies}
    if len(places) != 1:
        raise ValueError("a batch is of one folder, under one UIDVALIDITY")
    ((folder, uidvalidity),) = places
    removal = remover.remove(folder, uidvalidity, [copy.uid for copy in copies])
    if removal.refused is not None:
        return PlainDeleted(left=dict.fromkeys((copy.uid for copy in copies), removal.refused))
    if removal.gone:
        remover.written_down(folder, uidvalidity, removal.gone)
    gone = [copy for copy in copies if copy.uid in removal.gone]
    _, kept = write_down_plain_deletes(
        vault,
        vault_db,
        gone,
        trash=remover.trash,
        places=removal.gone,
        bodies=bodies,
        now=now,
    )
    return PlainDeleted(
        deleted=len(gone),
        in_vault=sum(1 for copy in gone if copy.in_vault),
        kept=kept,
        left=dict(removal.kept),
        absent=len(removal.absent),
    )
