"""Server writes: flags, moves, plain deletes, appends, and the undo that reverses them (#9).

Everything here goes through a :class:`~mail_archive.core.imap.WritableSession`, which only its
own factory opens, so sync and archive can't reach one (D9, invariants 1 and 7). Every write
names UIDs, and the wire guard refuses a plain ``EXPUNGE``, so no command here can remove a
message the user didn't name (D9, invariant 2).

**What each write does, in order.**

- :func:`change_flags` opens the folder read-write, checks the UIDVALIDITY the caller read the
  rows under, sends one ``UID STORE ±FLAGS.SILENT``, writes the new flags to the header cache,
  and renames the vault file of each copy that has one
  (:func:`~mail_archive.core.vault.rename_for_flags`, D2) -- for the messages the server said
  it stored, which under CONDSTORE are the ones its untagged ``FETCH`` reported a MODSEQ for,
  and the ones a ``UID FETCH`` after it shows with the change made and changed since the
  write's ``SELECT``, by the store or by anything else (:func:`_changed_since`,
  :func:`_confirmed`). No write moves the folder's cached HIGHESTMODSEQ; only a sync does. So
  the next sync's ``CHANGEDSINCE`` reads the write's own change back, which changes nothing,
  and with it any other client's, one made between the write's ``SELECT`` and its ``STORE``
  included, even to a message the write changed (:func:`_write_flags`, #306).
- :func:`move_messages` moves mail to another folder. On Gmail a folder other than All Mail,
  Trash or Spam is a view over a label, so a move between two of those is a label change
  (``±X-GM-LABELS``) rather than a move (D2), written down for the messages its stores named,
  or a ``UID FETCH`` after them shows moved since its ``SELECT``, since Gmail names none, by
  the same rule (:func:`_confirmed`, :func:`_relabeled_since`, #311). One from All Mail
  itself, where a search's hit is listed, only adds the target view's label, so no ``UID
  MOVE`` ever takes mail out of All Mail to put it in a view, and no undo does either (#233).
  Anything touching Trash or Spam is a real ``UID MOVE``.
- :func:`plain_delete` is `#`: the user's explicit choice, which needs no vault copy (D9,
  invariant 1). It moves the mail to the Trash folder SPECIAL-USE names, records it in the
  deleted-mail bin (``vault.db``'s ``deleted_mail``, vault migration 0009) with the Trash UID
  from ``COPYUID``, and puts a copy of the bytes in the vault bin when they were cached but
  never archived, in batches whose flushes and commits are shared
  (:func:`mail_archive.core.bin.put_copies`, #339). It never touches a vault file.
  :func:`delete_warning` is what its confirmation says when the message isn't in the vault.
- :func:`append_message` is ``APPEND``, which the outbox (#18), drafts (#20) and restore (#31)
  need. It sends the caller's bytes as they are and reports the new UID under UIDPLUS.

**Undo.** Each write returns an :class:`Undoable`, a few :class:`Reversal` records that say
what to do to put the mail back. :func:`undo` applies them: it opens each folder read-write,
checks that its UIDVALIDITY is still the one the write saw, and moves or re-flags the message.
On Gmail it refuses to move mail back out of All Mail into a view (:func:`_into_a_view`).
The stack (:class:`UndoStack`) is in memory and goes with the run: undo across restarts is out
of scope, and a `#` that can't be undone is still written down in the deleted-mail bin.

**What stops a write.** :class:`WriteRefused` says why, in words for the user: the server can't
move mail, the folder was renumbered since the rows were read, the mail isn't on the server, a
Gmail label it would store can't be sent at all, which is found before anything is sent
(:func:`_sendable`, #232), or the server refused. It is never a traceback on the screen; the
TUI shows it as a note.

Nothing here imports Textual, and nothing runs on the UI thread (D6). The caller holds
:func:`~mail_archive.core.vault.vault_lock` around any write that may touch the vault: a flag
change with a vault copy, and a plain delete. Folder names, subjects and server messages are
untrusted text (D20).

Typical usage example:

    copy = server_copy(cache, SERVER, row.id)
    with vault_lock(lock_dir, vault), closing(vault.open_db()) as vault_db:
        done = change_flags(session, cache, copy, add={"\\Seen"}, vault=vault, vault_db=vault_db)
    stack.push(done.undo)
"""

import json
import logging
import sqlite3
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

from mail_archive.core import bin as vault_bin
from mail_archive.core.body_cache import BodyCache
from mail_archive.core.db import cache_transaction, transaction
from mail_archive.core.imap import (
    ImapCommandError,
    ImapError,
    WritableSession,
    check_flag,
    check_label,
)
from mail_archive.core.listing import SERVER, VAULT
from mail_archive.core.models import AppendResult, FlagRow, SelectInfo, normalize_flags
from mail_archive.core.state import VAULT_SCHEMA
from mail_archive.core.vault import (
    MAILDIR,
    SEPARATOR,
    Renamed,
    Vault,
    VaultError,
    VaultGone,
    encode_segment,
    find_vault_folder,
    flag_letters,
    folder_segments,
    rename_for_flags,
)

logger = logging.getLogger(__name__)

#: The Gmail folders a message lives in, rather than is labeled with (D2). A move to Trash or
#: Spam is a real ``UID MOVE``; one to a label view, from another or from All Mail, is a label
#: change.
GMAIL_LOCATIONS = frozenset({"\\All", "\\Trash", "\\Junk"})

#: The SPECIAL-USE attribute of Gmail's All Mail, where a message lives while it isn't in Trash
#: or Spam, and whose rows the label views list (D2).
_ALL_MAIL = "\\All"

#: What the confirmation of a plain delete says when the vault has no copy (D9, invariant 1).
NOT_IN_VAULT = "This mail isn't in your vault, so deleting it keeps no copy of your own."

#: What it says when the vault has one.
IN_VAULT = "Your vault keeps its copy: deleting it takes it off the server only."

#: The most copies of deleted mail one batch keeps in the vault bin (#339). A batch's entries
#: wait, moving, until it holds them all, so a crash leaves at most this many for the next bin
#: operation's recovery, which settles each with full flushes of its own. As many as an archive
#: fetches at once (:data:`mail_archive.core.jobs.BATCH_SIZE`).
KEEP_BATCH = 200

#: The most bytes one batch of copies holds in memory, as an archive's fetch holds at most
#: (:data:`mail_archive.core.jobs.BATCH_BYTES`). A message larger than this is kept alone.
KEEP_BATCH_BYTES = 32 * 2**20


class WriteRefused(Exception):
    """A write didn't happen, and the message says why, for the user.

    Nothing was changed on the server, in the header cache or in the vault, unless the message
    says what was. It can quote a server, so it is untrusted text (D20).
    """


@dataclass(frozen=True, slots=True)
class MoveFolder:
    """A folder a move or a delete names, as the sidebar knows it.

    Attributes:
        name: Its full name, as the server lists it. Untrusted text (D20).
        delimiter: The server's hierarchy delimiter, or None.
        special_use: Its SPECIAL-USE attribute, such as ``\\Trash``, or None.
        label: On Gmail, the X-GM-LABELS label it is a view of
            (:attr:`mail_archive.core.listing.Source.label`), or None.
        flag: On Gmail's Starred, the flag it is a view of, or None.
    """

    name: str
    delimiter: str | None = None
    special_use: str | None = None
    label: str | None = None
    flag: str | None = None

    @property
    def location(self) -> bool:
        """Whether a Gmail message lives in this folder, rather than being labeled with it."""
        return self.special_use in GMAIL_LOCATIONS


@dataclass(frozen=True, slots=True)
class ServerCopy:
    """One message on the server, as a list row names it, with what a write needs to record.

    Attributes:
        row: Its ``server_messages`` row in the header cache.
        account: The account id.
        folder: The folder it is in, as sync lists it. Untrusted text (D20).
        delimiter: That folder's hierarchy delimiter, or None.
        special_use: That folder's SPECIAL-USE attribute, or None.
        uidvalidity: The UIDVALIDITY its UID belongs to.
        uid: Its UID there.
        flags: Its flags, as the last sync saw them.
        labels: Its X-GM-LABELS on Gmail, else None.
        message_id: Its normalized Message-ID, or None.
        identity: Its identity, or None.
        gm_msgid: Its X-GM-MSGID on Gmail, else None.
        size: RFC822.SIZE as the server reported it.
        internal_date: Its INTERNALDATE, in Unix seconds.
        subject: Its subject. Untrusted text.
        from_name: Its sender's name, or None. Untrusted text.
        from_address: Its sender's address, or None. Untrusted text.
        vault_row: The ``messages`` row whose file's flags follow this copy, or None. A file
            that stands for several copies keeps the flags of the folder it was first archived
            from, so only that folder's copy has a row here (D2).
        in_vault: Whether the vault holds a copy of this message, by any of the rules state
            counts copies by.
    """

    row: int
    account: str
    folder: str
    delimiter: str | None
    special_use: str | None
    uidvalidity: int
    uid: int
    flags: frozenset[str]
    labels: frozenset[str] | None
    message_id: str | None
    identity: str | None
    gm_msgid: int | None
    size: int | None
    internal_date: int | None
    subject: str | None
    from_name: str | None
    from_address: str | None
    vault_row: int | None = None
    in_vault: bool = False

    @property
    def source(self) -> MoveFolder:
        """The folder it is in, for a move."""
        return MoveFolder(self.folder, self.delimiter, self.special_use)


@dataclass(frozen=True, slots=True)
class Reversal:
    """What :func:`undo` does to put one message back where it was.

    Attributes:
        account: The account id.
        folder: The folder to open read-write: where the message is now.
        uidvalidity: That folder's UIDVALIDITY as the write left it; undo refuses to run once
            the server has renumbered the folder, since the UID would name another message.
        uid: The message's UID there.
        move_to: Where to move it back, or None to leave it where it is.
        add_flags: Flags to add.
        remove_flags: Flags to take away.
        add_labels: Gmail labels to add.
        remove_labels: Gmail labels to take away.
        vault_row: The vault file whose name follows the flags, or None.
        cache_row: The ``server_messages`` row to write the change to, or None.
        present_again: Whether that row is to read as present again, as after a move or a
            delete; a flag change never took it out of its folder, nor does a Gmail label move.
        deleted_row: The ``deleted_mail`` row to mark undone, or None.
        bin_entry: The vault bin entry holding the deleted bytes, or None.
        relabeled: Whether it puts back a Gmail label move (D2). Its stores must then name the
            message, or a fetch after them show it put back, as the move's had to
            (:func:`_confirmed`, :func:`_relabeled_since`), and it writes the row's labels
            rather than its flags.
    """

    account: str
    folder: str
    uidvalidity: int
    uid: int
    move_to: str | None = None
    add_flags: frozenset[str] = frozenset()
    remove_flags: frozenset[str] = frozenset()
    add_labels: frozenset[str] = frozenset()
    remove_labels: frozenset[str] = frozenset()
    vault_row: int | None = None
    cache_row: int | None = None
    present_again: bool = False
    deleted_row: int | None = None
    bin_entry: int | None = None
    relabeled: bool = False


@dataclass(frozen=True, slots=True)
class Undoable:
    """One write that ``u`` can reverse.

    Attributes:
        kind: ``"flags"``, ``"move"`` or ``"delete"``.
        account: The account whose server the undo writes to.
        words: What the write did, for a note: ``"Marked it read."``
        undo_words: What undoing it does: ``"Marked it unread again."``
        reversals: What to do, one per message. None of them means the write can't be undone,
            and :attr:`why_not` says why.
        why_not: Why it can't be undone, for the user, or None when it can.
    """

    kind: str
    account: str
    words: str
    undo_words: str
    reversals: tuple[Reversal, ...] = ()
    why_not: str | None = None

    @property
    def undoable(self) -> bool:
        """Whether ``u`` can reverse it."""
        return bool(self.reversals) and self.why_not is None


class UndoStack:
    """The writes this run can undo, newest last. It lives in memory: undo across restarts is
    out of scope (#9), and a plain delete is written down in the deleted-mail bin either way.

    One thread uses it at a time, as the TUI's jobs do: a write pushes on its worker, and ``u``
    pops on the worker it starts.

    Attributes:
        limit: How many writes it keeps; the oldest are dropped.
    """

    def __init__(self, limit: int = 100) -> None:
        """Start an empty stack.

        Args:
            limit: How many writes to keep.

        Raises:
            ValueError: If ``limit`` is below 1.
        """
        if limit < 1:
            raise ValueError(f"an undo stack keeps at least one write, not {limit}")
        self.limit = limit
        self._steps: list[Undoable] = []

    def __len__(self) -> int:
        """How many writes it holds."""
        return len(self._steps)

    @property
    def last(self) -> Undoable | None:
        """The newest write it holds, or None when it holds none."""
        return self._steps[-1] if self._steps else None

    def push(self, step: Undoable, *, beneath: int = 0) -> None:
        """Remember a write.

        Args:
            step: What was written.
            beneath: How many of the newest writes it goes under, rather than on top: as the
                TUI's read mark of a message, which a change of the user's to the message kept
                from starting, goes under that change, so that ``u`` takes the change back
                first, as the user expects (#407). 0 for the top, as for any write made in turn.
        """
        self._steps.insert(len(self._steps) - min(max(0, beneath), len(self._steps)), step)
        del self._steps[: max(0, len(self._steps) - self.limit)]

    def pop(self) -> Undoable | None:
        """Take the newest write off the stack.

        Returns:
            It, or None when the stack is empty.
        """
        return self._steps.pop() if self._steps else None

    def clear(self) -> None:
        """Forget every write, as a sync that renumbered a folder makes undo unsafe."""
        self._steps.clear()


@dataclass(frozen=True, slots=True)
class FlagsChanged:
    """What :func:`change_flags` did.

    Attributes:
        uids: The UIDs the server confirmed it stored, one per copy, in the order the copies
            were given. Under CONDSTORE that is the UIDs its ``STORE`` reported a MODSEQ for,
            and those a fetch after it showed changed (:func:`_changed_since`), which can be
            fewer than were asked (:func:`_confirmed`); without CONDSTORE, all of them.
        flags: Each of those UIDs' flags afterwards: the flags the fetch showed, for a UID it
            confirmed, else the flags the list had with the change made.
        modseqs: The MODSEQs the ``STORE`` reported: empty without CONDSTORE, and from a
            server that sends none under ``.SILENT``.
        renamed: The vault files it renamed (D2).
        undo: How to reverse it.
    """

    uids: tuple[int, ...]
    flags: Mapping[int, frozenset[str]]
    modseqs: Mapping[int, int]
    renamed: tuple[Renamed, ...]
    undo: Undoable


@dataclass(frozen=True, slots=True)
class Moved:
    """What :func:`move_messages` did.

    Attributes:
        uids: The UIDs the messages had **where they were**, for the ones the server said it
            moved, ascending. On a server that can name them, that is the UIDs its ``COPYUID``
            maps *from*, or for a Gmail label change the ones a store named a MODSEQ for, or a
            fetch after the stores showed moved, which can be fewer than were asked
            (:func:`_confirmed`, :func:`_relabeled_since`); the UIDs they got where they went
            are :attr:`new_uids`' values. So this is the set to match a caller's own
            :class:`ServerCopy` list against, as :func:`plain_delete` does.
        target: Where they went.
        how: ``"move"`` for a ``UID MOVE``, ``"copy"`` for the fallback, ``"labels"`` for a
            Gmail label change.
        new_uids: Each UID's new UID in the target, from ``COPYUID``; empty when the server
            sent none, and for a label change, where the UIDs don't change.
        uidvalidity: The target's UIDVALIDITY, from the same ``COPYUID``; None when there was
            none, so that it is set exactly when ``new_uids`` holds something.
        undo: How to reverse it.
    """

    uids: tuple[int, ...]
    target: str
    how: str
    new_uids: Mapping[int, int]
    uidvalidity: int | None
    undo: Undoable


@dataclass(frozen=True, slots=True)
class Deleted:
    """What :func:`plain_delete` did.

    Attributes:
        uids: The UIDs it deleted, ascending.
        trash: The Trash folder they went to.
        rows: The ``deleted_mail`` rows it wrote, one per message.
        kept: The vault bin entries it wrote for mail that was cached but never archived.
        in_vault: How many of the messages the vault holds a copy of.
        undo: How to reverse it.
    """

    uids: tuple[int, ...]
    trash: str
    rows: tuple[int, ...]
    kept: tuple[int, ...] = ()
    in_vault: int = 0
    undo: Undoable = field(
        default_factory=lambda: Undoable("delete", "", "", "", (), "nothing was deleted")
    )


def _now() -> datetime:
    """Tell the time.

    Returns:
        The current time, in UTC.
    """
    return datetime.now(UTC)


# --- Finding a row's message on the server ------------------------------------------------------

#: The vault copies that count for a server row, as :mod:`mail_archive.core.state` counts them:
#: by identity, by provenance, by the archive journal, and for a copy without an identity by
#: Message-ID and size. Only the second says which file's flags follow this copy (D2).
_COUNTS = (
    f"""SELECT 1 FROM {VAULT_SCHEMA}.messages v
    WHERE :identity IS NOT NULL AND v.account = :account AND v.identity = :identity
        AND v.missing_since IS NULL LIMIT 1""",  # noqa: S608 - built from constants
    f"""SELECT 1 FROM {VAULT_SCHEMA}.job_items i JOIN {VAULT_SCHEMA}.jobs j ON j.id = i.job_id
        JOIN {VAULT_SCHEMA}.messages v ON v.id = i.message
    WHERE i.folder = :folder AND i.uidvalidity = :uidvalidity AND i.uid = :uid
        AND i.state = 'done' AND j.account = :account AND v.missing_since IS NULL LIMIT 1""",  # noqa: S608 - built from constants
    f"""SELECT 1 FROM {VAULT_SCHEMA}.messages v
    WHERE :message_id IS NOT NULL AND v.account = :account AND v.message_id = :message_id
        AND v.identity IS NULL AND v.size = :size AND v.missing_since IS NULL LIMIT 1""",  # noqa: S608 - built from constants
)

#: The ``messages`` row whose file's flags follow a server copy: the copy's own provenance, and
#: on Gmail the one file kept per X-GM-MSGID (D2).
_OWN_FILE = f"""SELECT v.id FROM {VAULT_SCHEMA}.messages v
    JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id
WHERE vf.account = :account AND vf.name = :folder AND v.uidvalidity = :uidvalidity
    AND v.uid = :uid AND v.missing_since IS NULL ORDER BY v.id LIMIT 1"""  # noqa: S608

_GMAIL_FILE = f"""SELECT v.id FROM {VAULT_SCHEMA}.messages v
WHERE :gm_msgid IS NOT NULL AND v.account = :account AND v.gm_msgid = :gm_msgid
    AND v.missing_since IS NULL LIMIT 1"""  # noqa: S608


def server_copy(cache: sqlite3.Connection, kind: int, row_id: int) -> ServerCopy | None:
    """Find the message a list row stands for on the server, and what writing to it takes.

    Args:
        cache: The header cache, with ``vault.db`` attached
            (:func:`~mail_archive.core.state.attach_vault`).
        kind: :data:`~mail_archive.core.listing.SERVER` or
            :data:`~mail_archive.core.listing.VAULT`.
        row_id: The row.

    Returns:
        The copy, or None when the row is gone, or is a vault copy the server has no present
        copy of: nothing on a server can then be changed for it.
    """
    if kind == VAULT:
        found = cache.execute(
            f"""SELECT s.id FROM {VAULT_SCHEMA}.messages v
                JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id
                JOIN folders f ON f.account = vf.account AND f.name = vf.name
                JOIN server_messages s ON s.folder_id = f.id AND s.uidvalidity = v.uidvalidity
                    AND s.uid = v.uid AND s.present = 1
            WHERE v.id = ?""",  # noqa: S608 - built from constants
            (row_id,),
        ).fetchone()
        if found is None:
            return None
        row_id, kind = found[0], SERVER
    if kind != SERVER:
        raise ValueError(f"a row is SERVER or VAULT, not {kind!r}")
    found = cache.execute(
        "SELECT s.id, s.account, f.name, f.delimiter, f.special_use, s.uidvalidity, s.uid, "
        "s.flags, s.labels, s.message_id, s.identity, s.gm_msgid, s.size, s.internal_date, "
        "s.subject, s.from_name, s.from_address "
        "FROM server_messages s JOIN folders f ON f.id = s.folder_id "
        "WHERE s.id = ? AND s.present = 1",
        (row_id,),
    ).fetchone()
    if found is None:
        return None
    copy = ServerCopy(
        row=found[0],
        account=found[1],
        folder=found[2],
        delimiter=found[3],
        special_use=found[4],
        uidvalidity=found[5],
        uid=found[6],
        flags=_flags(found[7]),
        labels=None if found[8] is None else _flags(found[8]),
        message_id=found[9],
        identity=found[10],
        gm_msgid=found[11],
        size=found[12],
        internal_date=found[13],
        subject=found[14],
        from_name=found[15],
        from_address=found[16],
    )
    values = {
        "account": copy.account,
        "folder": copy.folder,
        "uidvalidity": copy.uidvalidity,
        "uid": copy.uid,
        "identity": copy.identity,
        "message_id": copy.message_id,
        "gm_msgid": copy.gm_msgid,
        "size": copy.size,
    }
    own = cache.execute(_GMAIL_FILE if copy.gm_msgid is not None else _OWN_FILE, values).fetchone()
    in_vault = own is not None or any(
        cache.execute(statement, values).fetchone() is not None for statement in _COUNTS
    )
    return replace(copy, vault_row=None if own is None else own[0], in_vault=in_vault)


def _flags(value: str | None) -> frozenset[str]:
    """Read a JSON array of flags or labels from the cache, never failing on bad JSON.

    Args:
        value: The column's value.

    Returns:
        The flags, normalized; empty for anything that can't be read.
    """
    try:
        found = json.loads(value or "[]")
    except ValueError:
        return frozenset()
    if not isinstance(found, list):
        return frozenset()
    return normalize_flags(str(flag) for flag in found)


def delete_warning(in_vault: bool) -> str:
    """Say what a plain delete's confirmation must say about the vault (D9, invariant 1).

    Args:
        in_vault: Whether the vault holds a copy of the message, as its row's state says.

    Returns:
        :data:`NOT_IN_VAULT` when the vault has no copy, else :data:`IN_VAULT`.
    """
    return IN_VAULT if in_vault else NOT_IN_VAULT


# --- Flags --------------------------------------------------------------------------------------

#: Why a Gmail label move didn't happen: under CONDSTORE the server reported no mod-sequence
#: for the message, neither in a store's reply nor, with the move made, in the fetch after them
#: (:func:`_relabeled_since`, #311). It answers that way for a UID that no longer names one, and
#: for one whose labels are not what the list thinks, so there was nothing to change; either
#: way what the list says about it is out of date, and writing down what the list worked out
#: would record a change the server never took.
_NOTHING_STORED = (
    "the server changed nothing: its CONDSTORE reported no new mod-sequence for it, so this "
    "message isn't as the list says any more; sync, then try again."
)

#: Why a Gmail label move didn't happen when the fetch after its stores shows the message
#: changed since the move's ``SELECT``, but not as moved (:func:`_relabeled_since`): another
#: client changed it meanwhile, as by putting a label back, so the server did change it, and
#: what the list says about it is out of date.
_CHANGED_NOT_MOVED = (
    "the server shows it changed since the move began, but not as moved: another client may "
    "have changed it meanwhile; sync, then try again."
)

#: Why a flag change didn't happen: under CONDSTORE neither the store's reply nor the fetch
#: after it shows the message changed since the write opened the folder (#203). The fetch shows
#: nothing for a UID that no longer names a message, and shows a message whose flags were so
#: already as unchanged, the store having had nothing to change on it, unless something else
#: touched it in the meantime (:func:`_changed_since`); either way what the list says about it
#: is out of date, and writing down what the list worked out would record a change the server
#: never took.
_NOT_CHANGED = (
    "the server shows no change to it: it is gone, or its flags weren't as the list says; "
    "sync, then try again."
)

#: Why a flag change, a Gmail label move, or the undo of either, wasn't written down when the
#: fetch that checks it failed (:func:`_changed_since`, :func:`_relabeled_since`). The server
#: took the store, so the change may well be there; the next sync shows it. ``{error}`` is the
#: server's or the connection's, untrusted text (D20).
_UNCHECKED = (
    "the server took the command, but the fetch that checks what it changed failed: {error}; "
    "sync to see whether it changed."
)


def change_flags(
    session: WritableSession,
    cache: sqlite3.Connection,
    copies: Sequence[ServerCopy],
    *,
    add: Iterable[str] = (),
    remove: Iterable[str] = (),
    vault: Vault | None = None,
    vault_db: sqlite3.Connection | None = None,
) -> FlagsChanged:
    """Add or take away flags on messages of one folder, and keep the vault's names in step.

    Only the messages the server showed changed are written down, where it owes an answer
    (:func:`_confirmed`): a ``UID STORE`` has no ``COPYUID``, and a store naming a message that
    is no longer there is a tagged ``OK`` like any other, so without that answer the flags the
    caller worked out would go into the cache, and into the vault file's name, for a change the
    server never took.

    **What this can and cannot know.** Under CONDSTORE the answer is a MODSEQ for each message
    the store changed. A ``.SILENT`` store draws one in RFC 7162's Example 14 (section 3.1.4),
    and Dovecot's does in CI, but no RFC owes it: section 3.1.3's MUST is a store with
    ``UNCHANGEDSINCE``'s, and RFC 3501 section 6.4.6 says ``.SILENT`` prevents the ``FETCH``.
    So the messages the store's reply didn't name are fetched (:func:`_changed_since`), which
    every server answers, and one the fetch shows with the change made and a MODSEQ above the
    write's own ``SELECT``'s HIGHESTMODSEQ is written down with the flags it shows. One it
    doesn't show is gone, and one it shows unchanged since the ``SELECT`` had its flags
    already, so in both the list is out of date and the flags it worked out are wrong: such a
    message is refused.

    A new MODSEQ is read as this write's change, from the reply or the fetch alike, and it may
    not be. The fetch's says only that something changed the message since the ``SELECT``:
    another client's change to any of its flags, or on Gmail to its labels, raises it too. So
    a store with nothing to change on a message, as when the list is out of date about that
    flag, counts as this write's change whenever anything touched the message between the
    ``SELECT`` and the fetch. Section 3.1.11 also lets a server draw a MODSEQ for a store that
    changed nothing, from its reply or in the fetch (Dovecot draws none, as the contract suite
    checks). Then undo takes away a flag the message already had, though nothing reads as only
    copy, and from the fetch the row and the vault file's name still take the server's real
    flags.

    Without CONDSTORE nothing is owed and nothing can be told apart, so nothing is fetched, the
    server's word stands, and a stale row's flags can still be written, and its vault file
    renamed, for a message that is no longer there. Nothing else is at stake there: a flag
    change never clears ``present``, so unlike a move it can't make a vault copy read as only
    copy, and the next sync's flag sweep puts the row and the name right.

    Args:
        session: A writable session on the account's server.
        cache: The header cache, with ``vault.db`` attached.
        copies: The messages, all of one account and folder, from :func:`server_copy`.
        add: Flags to add, such as ``\\Seen``.
        remove: Flags to take away.
        vault: The vault, to rename the files of the copies that have one; None renames none.
        vault_db: ``vault.db``, with the caller holding the vault's lock.

    Returns:
        What it did, over the messages the server confirmed, and how to undo it.

    Raises:
        ValueError: If ``copies`` is empty, names more than one folder, or ``add`` and
            ``remove`` share a flag or are both empty.
        WriteRefused: If the server renumbered the folder since the rows were read, it refused
            the write, or, under CONDSTORE, it showed none of the messages changed, as it
            answers for a UID that no longer names one (:func:`_confirmed`), or the fetch that
            shows it failed. Nothing was written down.
    """
    folder, uids = _one_folder(copies)
    added, removed = _one_change(add, remove)
    account = copies[0].account
    owed = "CONDSTORE" in session.capabilities()
    opened = _open(session, folder, copies[0].uidvalidity)
    stored: Mapping[int, int] = {}
    try:
        if added:
            stored = dict(session.store_flags(uids, added, add=True).modseqs)
        if removed:
            stored = {**stored, **session.store_flags(uids, removed, add=False).modseqs}
    except ImapError as error:
        raise WriteRefused(f"the server refused the change: {error}") from None
    # A STORE has no COPYUID; under CONDSTORE a MODSEQ names a UID instead, from the store's
    # own reply where the server sends one (RFC 7162, section 3.1.4, Example 14), else from a
    # fetch, whose newer MODSEQ may be another change's (_changed_since), and the same rule
    # reads both. Either store naming a UID is enough: the message is there, and the other
    # store had nothing to change on it.
    unnamed = [uid for uid in uids if uid not in stored]
    before = opened.highest_modseq
    try:
        shown = _changed_since(session, unnamed, added, removed, before=before) if owed else {}
    except ImapError as error:
        raise WriteRefused(_UNCHECKED.format(error=error)) from None
    confirmed = _confirmed(stored.keys() | shown.keys(), owed=owed)
    changed = list(copies) if confirmed is None else [c for c in copies if c.uid in confirmed]
    if not changed:
        raise WriteRefused(_NOT_CHANGED)
    kept = tuple(copy.uid for copy in changed)
    # A fetch shows the server's own flags, so those are written; else the list's, changed.
    now = {copy.uid: shown.get(copy.uid, (copy.flags | added) - removed) for copy in changed}
    _write_flags(cache, changed, now)
    renamed = _rename(vault, vault_db, changed, now)
    return FlagsChanged(
        uids=kept,
        flags=now,
        modseqs=stored,
        renamed=renamed,
        undo=Undoable(
            kind="flags",
            account=account,
            words=_flag_words(added, removed, len(kept)),
            undo_words=_flag_words(removed, added, len(kept)),
            reversals=tuple(
                Reversal(
                    account=account,
                    folder=folder,
                    uidvalidity=copy.uidvalidity,
                    uid=copy.uid,
                    add_flags=copy.flags & removed,
                    remove_flags=added - copy.flags,
                    vault_row=copy.vault_row,
                    cache_row=copy.row,
                )
                for copy in changed
            ),
        ),
    )


def _changed_since(
    session: WritableSession,
    uids: Sequence[int],
    added: frozenset[str],
    removed: frozenset[str],
    *,
    before: int | None,
) -> dict[int, frozenset[str]]:
    """Fetch the messages a flag store's reply didn't name, and keep those that changed (#203).

    A ``.SILENT`` store owes no untagged ``FETCH`` (:func:`change_flags`), so a server may send
    none, and then its reply names nothing it changed. ``UID FETCH (FLAGS MODSEQ)`` is answered
    for every message the folder holds, so it is read instead: a message it shows with the
    change made, and with a MODSEQ above the HIGHESTMODSEQ the write's own ``SELECT`` reported,
    changed after that ``SELECT``, and is taken as changed by this write.

    That takes in more than the store changed. The MODSEQ says that something changed the
    message after the ``SELECT``, not what: another client's change to any of its flags, or on
    Gmail to its labels, raises it as well. So a store with nothing to change on a message, its
    flags being so already, as when the list is out of date about them, counts as this write's
    change whenever anything touched the message between the ``SELECT`` and the fetch: the
    same change made by another client before the store, or any change to it before the fetch.
    The row and the vault file's name still take the server's real flags, and nothing reads as
    only copy, but undo then takes away a flag the message already had.

    Any other message is left out:

    - one the fetch doesn't show: the folder holds no message under that UID any more;
    - one it shows with a MODSEQ no higher: nothing has touched it since the ``SELECT``, so the
      store had nothing to change on it, its flags being so already, and left its MODSEQ alone,
      as RFC 7162 section 3.1.11 says a server should and Dovecot does (the contract suite
      checks it). Read as changed, undo would take away a flag it had before;
    - one it shows without the change: the server didn't keep it, or another client changed the
      flags again since.

    A folder whose ``SELECT`` reported no HIGHESTMODSEQ, such as one with NOMODSEQ (section
    3.1.2.2), leaves nothing to compare with, and a server refuses a ``FETCH`` of ``MODSEQ``
    there, so nothing is fetched.

    Each fetch is logged with its counts alone, so the log shows which answer a server gives a
    ``.SILENT`` store: on Gmail, unobserved before #203.

    Args:
        session: The session, with the folder open for writing, on a server with CONDSTORE.
        uids: The UIDs the store's reply didn't name.
        added: The flags the store added.
        removed: The flags it took away.
        before: The folder's HIGHESTMODSEQ as the ``SELECT`` before the store reported it, or
            None when it reported none.

    Returns:
        Each UID the fetch shows changed, with the flags it shows.

    Raises:
        ImapError: If the fetch fails.
    """
    if not uids or before is None:
        return {}
    shown = {
        row.uid: row.flags
        for row in session.fetch_flags(uids)
        if row.modseq is not None
        and row.modseq > before
        and added <= row.flags
        and not removed & row.flags
    }
    logger.info(
        "a flag store's reply didn't name %d of its messages; a fetch showed %d of those changed",
        len(uids),
        len(shown),
    )
    return shown


def _flag_words(added: frozenset[str], removed: frozenset[str], count: int) -> str:
    """Say what a flag change did, in words the TUI shows.

    Args:
        added: The flags added.
        removed: The flags taken away.
        count: How many messages.

    Returns:
        The words, such as ``"Marked read"``.
    """
    what = "it" if count == 1 else f"{count:,} messages"
    if added == {"\\Seen"} and not removed:
        return f"Marked {what} read"
    if removed == {"\\Seen"} and not added:
        return f"Marked {what} unread"
    if added == {"\\Flagged"} and not removed:
        return f"Starred {what}"
    if removed == {"\\Flagged"} and not added:
        return f"Unstarred {what}"
    return f"Changed the flags of {what}"


def _write_flags(
    cache: sqlite3.Connection,
    copies: Sequence[ServerCopy],
    now: Mapping[int, frozenset[str]],
) -> None:
    """Write new flags to the header cache, so the list shows them without waiting for a sync.

    The folder's cached HIGHESTMODSEQ is left as the last sync left it, whatever the ``STORE``'s
    MODSEQ (#306). It says that the cache has read every change up to it, which only a sync can
    know. Between the write's ``SELECT`` and its last ``STORE`` another client may change the
    folder, under a smaller mod-sequence: another message's flags, or the flags or Gmail labels
    of a message the write changes, which its one MODSEQ covers too, so no reply tells the two
    changes apart. Moved to the ``STORE``'s, the next sync's ``STATUS`` would match it, and every
    later ``CHANGEDSINCE`` would start after that change: it would never be read. Left alone, the
    next sync's ``CHANGEDSINCE`` reads the write's own change back with any other.

    The flags are written as sync writes them (:func:`_flags_json`), so reading the write's own
    change back changes no row, counts no change and renames no vault file: nothing the list
    shows moves. What it costs that sync is an ``EXAMINE`` and a ``CHANGEDSINCE`` for the folder,
    with a row for each message written since, beside its ``STATUS`` (D15).

    Args:
        cache: The header cache.
        copies: The messages.
        now: Each UID's flags afterwards.
    """
    rows = [
        {"id": copy.row, "flags": _flags_json(now[copy.uid])} for copy in copies if copy.uid in now
    ]
    with transaction(cache):
        cache.executemany("UPDATE server_messages SET flags = :flags WHERE id = :id", rows)


def _flags_json(flags: Iterable[str]) -> str:
    """Spell a header cache row's flags as sync writes them: sorted, in compact JSON.

    The next sync's ``CHANGEDSINCE`` reads a write's own change back (:func:`_write_flags`),
    and sync rewrites, counts and renames for only a row whose JSON differs from what it reads,
    character for character.

    Args:
        flags: The flags.

    Returns:
        The JSON array.
    """
    return json.dumps(sorted(flags), ensure_ascii=False, separators=(",", ":"))


def _rename(
    vault: Vault | None,
    vault_db: sqlite3.Connection | None,
    copies: Sequence[ServerCopy],
    now: Mapping[int, frozenset[str]],
) -> tuple[Renamed, ...]:
    """Rename each copy's vault file so its letters match its flags (D2).

    A file that can't be renamed is logged and left: the flags are the server's, and its name
    waits for a later flag change of the message, since the next sync reads this one back as no
    change, and ``doctor`` compares no name with its flags (#400). The write itself has happened
    already.

    Args:
        vault: The vault, or None to rename nothing.
        vault_db: ``vault.db``.
        copies: The messages.
        now: Each UID's flags afterwards.

    Returns:
        What was renamed.
    """
    if vault is None or vault_db is None:
        return ()
    done: list[Renamed] = []
    for copy in copies:
        if copy.vault_row is None or copy.uid not in now:
            continue
        try:
            renamed = rename_for_flags(vault, vault_db, copy.vault_row, now[copy.uid])
        except (VaultError, OSError, sqlite3.Error) as error:
            logger.warning(
                "couldn't rename the vault file of message %d for its flags: %s",
                copy.vault_row,
                error,
            )
            continue
        if renamed is not None:
            done.append(renamed)
    return tuple(done)


def flags_for_vault(
    vault: Vault,
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    account: str,
    changes: Iterable[tuple[str, int, int, Iterable[str]]],
    *,
    stopping: Callable[[], bool] | None = None,
) -> tuple[Renamed, ...]:
    """Rename vault files for flag changes a sync found, such as ones made in webmail (D2, #9),
    and make every rename owed since the vault's lock turned one away (#420).

    The caller holds the vault's lock, as the sync command, the TUI's sync job and each
    live-updates watcher do once they have it, and as each of the TUI's jobs does as it ends.
    The changes are noted as owed first (:func:`owe_renames`), so that one this doesn't get to
    stays owed, then every owed rename is made (:func:`_make_owed`): each file takes the flags
    the header cache holds for its message now, not the flags the sync read, so that no rename
    puts back flags older than the cache's, such as those a write of the app's own changed
    since, under the same lock. A file that can't be renamed is logged and left, as in a
    write's own rename.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        cache: The header cache, with ``vault.db`` attached, which says which copy has a file.
        account: The account id of ``changes``.
        changes: ``(folder, uidvalidity, uid, flags)`` for each message whose flags a sync
            changed; the flags it read aren't used. Empty to make only the renames owed.
        stopping: Says whether to stop between two renames, leaving the rest owed, as the TUI's
            jobs do when asked to; None never stops.

    Returns:
        What was renamed, of every account.

    Raises:
        VaultGone: If the vault's directory or its marker is gone; the renames not made stay
            owed.
        sqlite3.Error: If the header cache can't be read or written.
    """
    owe_renames(cache, account, changes)
    return _make_owed(vault, vault_db, cache, stopping)


# --- Renames owed (#420) ------------------------------------------------------------------------

#: How many renames are noted as owed, or let go of once made, in one transaction of the header
#: cache, so that a big flag change, as webmail's "mark all read", holds its write lock no longer
#: at a time than a batch of a sync's flags does.
OWED_BATCH = 500

#: How many times a holder of the vault's lock reads what is owed and makes it: the renames
#: owed as it starts, then those owed by the syncs its hold turned away meanwhile, and so on.
_PASSES = 3

#: Every rename owed, by header cache row.
_OWED = "SELECT message FROM owed_renames ORDER BY message"

#: Notes that one message's vault file owes a rename for its flags, by its header cache row.
_OWE = """INSERT INTO owed_renames (message)
SELECT s.id FROM server_messages s JOIN folders f ON f.id = s.folder_id
WHERE f.account = :account AND f.name = :folder AND s.uidvalidity = :uidvalidity
    AND s.uid = :uid
ON CONFLICT (message) DO NOTHING"""

#: What an owed rename needs of its row: the account and the numbers the message's vault file
#: was named for, its flags now, and whether they count: the server still has the message, and
#: its row holds flags, as a minimal row doesn't (docs/PLAN.md §5.5, step 3).
_OWED_ROW = """SELECT s.account, f.name, s.uidvalidity, s.uid, s.flags,
    s.present = 1 AND s.unreadable_headers = 0
FROM server_messages s JOIN folders f ON f.id = s.folder_id WHERE s.id = ?"""

#: Lets an owed rename go once it is made, unless its row's flags changed since they were read:
#: a sync that wrote newer ones meanwhile found the vault busy, and the rename is owed again.
_MADE = """DELETE FROM owed_renames WHERE message = :message
    AND (SELECT flags FROM server_messages WHERE id = :message) IS :flags"""


def owe_renames(
    cache: sqlite3.Connection,
    account: str,
    changes: Iterable[tuple[str, int, int, Iterable[str]]],
) -> None:
    """Note that the vault files of some messages owe a rename for their flags (D2, #420).

    A sync notes the flag changes it read so when another command holds the vault's lock, which
    it never waits for: once the cache holds a change, no later sync finds it changed, so the
    rename would otherwise never be made. :func:`flags_for_vault` notes them too, before it
    makes them, so that one it doesn't get to, as the TUI quits, stays owed. Whoever holds the
    lock next makes them, to the flags the cache holds then. A message the cache has no row of,
    or owes a rename already, adds nothing. Only ``cache.db`` is locked, a batch at a time.

    Args:
        cache: The header cache, ``vault.db`` attached or not.
        account: The account id.
        changes: ``(folder, uidvalidity, uid, flags)`` for each message whose flags a sync
            changed; the flags aren't used.

    Raises:
        sqlite3.Error: If the header cache can't be written.
    """
    values = [
        {"account": account, "folder": folder, "uidvalidity": uidvalidity, "uid": uid}
        for folder, uidvalidity, uid, _ in changes
    ]
    for start in range(0, len(values), OWED_BATCH):
        with cache_transaction(cache):
            cache.executemany(_OWE, values[start : start + OWED_BATCH])


def renames_owed(cache: sqlite3.Connection) -> bool:
    """Say whether any vault file owes a rename for its flags (#420), reading the header cache
    alone, with no lock: so that a sync, or a job's end, takes the vault's lock only when there
    is something to rename.

    Args:
        cache: The header cache.

    Returns:
        True if any does, of any account.
    """
    return cache.execute("SELECT 1 FROM owed_renames LIMIT 1").fetchone() is not None


def _make_owed(
    vault: Vault,
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    stopping: Callable[[], bool] | None,
) -> tuple[Renamed, ...]:
    """Make every rename owed, of every account, each to the flags the header cache holds for
    its message now, read just before it (D2, #420).

    Each is the file whose flags follow the message's server copy: the one its folder,
    UIDVALIDITY and UID were archived under (:data:`_OWN_FILE`), so a file standing for copies
    in other folders keeps its first folder's flags. It is renamed only while the server still
    has that copy and its row holds flags; once the copy has gone, only the user's own actions
    change the name (D2). A rename never replaces a file and never touches its bytes
    (:func:`~mail_archive.core.vault.rename_for_flags`). One that fails, as when its name is
    taken, is logged and let go, as a write's own rename is. The rest are let go once made, a
    batch at a time, unless their rows' flags changed since they were read: those stay owed.

    A pass makes what is owed as it starts; while it holds the vault, a sync it turns away owes
    more, or writes newer flags for what it made, so another pass follows for those, up to
    :data:`_PASSES` in all, before the lock goes.

    Args:
        vault: The vault, whose lock the caller holds.
        vault_db: ``vault.db``.
        cache: The header cache, with ``vault.db`` attached.
        stopping: Says whether to stop between two renames, leaving the rest owed; None never
            stops.

    Returns:
        What was renamed.

    Raises:
        VaultGone: If the vault's directory or its marker is gone; the renames not made stay
            owed.
        sqlite3.Error: If the header cache can't be read or written.
    """
    done: list[Renamed] = []
    made: list[dict[str, object]] = []
    try:
        for _ in range(_PASSES):
            _let_go(cache, made)  # So that this pass reads only what is still owed.
            made = []
            owed = [message for (message,) in cache.execute(_OWED)]
            if not owed:
                break
            for message in owed:
                if stopping is not None and stopping():
                    return tuple(done)
                row = cache.execute(_OWED_ROW, (message,)).fetchone()
                if row is None:  # Gone with its row, since it was read.
                    continue
                account, folder, uidvalidity, uid, flags, held = row
                if held:
                    renamed = _rename_owed(
                        vault, vault_db, cache, account, folder, uidvalidity, uid, flags
                    )
                    if renamed is not None:
                        done.append(renamed)
                made.append({"message": message, "flags": flags})
                if len(made) >= OWED_BATCH:
                    _let_go(cache, made)
                    made = []
    finally:
        _let_go(cache, made)
    return tuple(done)


def _rename_owed(
    vault: Vault,
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    account: str,
    folder: str,
    uidvalidity: int,
    uid: int,
    flags: str,
) -> Renamed | None:
    """Rename the vault file whose flags follow one server copy to the flags its row holds.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        cache: The header cache, with ``vault.db`` attached.
        account: The copy's account.
        folder: Its folder, as the server lists it.
        uidvalidity: The folder's UIDVALIDITY.
        uid: The copy's UID.
        flags: Its flags, as its row holds them: a JSON array.

    Returns:
        What was renamed, or None when the copy has no file of its own, or it couldn't be
        renamed, which is logged.

    Raises:
        VaultGone: If the vault's directory or its marker is gone.
    """
    values = {"account": account, "folder": folder, "uidvalidity": uidvalidity, "uid": uid}
    own = cache.execute(_OWN_FILE, values).fetchone()
    if own is None:
        return None
    try:
        return rename_for_flags(vault, vault_db, own[0], _flags(flags))
    except VaultGone:
        raise
    except (VaultError, OSError, sqlite3.Error) as error:
        logger.warning("couldn't rename the vault file of message %d: %s", own[0], error)
        return None


def _let_go(cache: sqlite3.Connection, made: Sequence[Mapping[str, object]]) -> None:
    """Let go of the renames made, but those whose rows' flags changed since they were read.

    Args:
        cache: The header cache, ``vault.db`` attached or not: only ``cache.db`` is locked.
        made: ``{"message": row, "flags": the flags read}`` for each.

    Raises:
        sqlite3.Error: If the header cache can't be written.
    """
    if not made:
        return
    with cache_transaction(cache):
        cache.executemany(_MADE, made)


# --- Moving -------------------------------------------------------------------------------------


def move_messages(
    session: WritableSession,
    cache: sqlite3.Connection,
    copies: Sequence[ServerCopy],
    target: MoveFolder,
    *,
    source: MoveFolder | None = None,
) -> Moved:
    """Move messages of one folder into another, or change their Gmail labels (D2).

    On Gmail a folder other than All Mail, Trash or Spam is a view over a label, not a place,
    so no move takes mail out of All Mail to put it in one (#233). What Gmail does with such a
    ``UID MOVE`` is unobserved, and were it to take the mail out of All Mail as a delete, ``m``
    would delete mail without ``#``'s question or its record (D9, invariant 1). So:

    - a move between two views changes labels: the target's goes on every message, changing
      nothing on one that has it already, and the source's comes off; undo never takes off a
      label a message had before the move, as the list has it (#268);
    - a move from All Mail itself, where a search's hit, a row of All Mail opened in the
      sidebar and a conversation's message are listed, only adds the target view's label, or
      for Starred its flag, as Gmail's "Label as" does. The mail stays in every view it was in,
      and undo takes that label away. A message the list shows in that view already is left
      out (:func:`_not_in_view`);
    - a move to or from Trash or Spam is a real ``UID MOVE``, as ``#`` sends one.

    Args:
        session: A writable session on the account's server.
        cache: The header cache.
        copies: The messages, all of one account and folder.
        target: Where they go.
        source: The folder they are listed in, when the caller knows its Gmail label; None
            takes the name and SPECIAL-USE the copies carry.

    Returns:
        What it did, and how to undo it.

    Raises:
        ValueError: If ``copies`` is empty or names more than one folder.
        WriteRefused: If the target is the folder they are in; on Gmail, a folder that is
            neither a place nor a view, as one only the vault has, or from All Mail, a view
            the list shows all of them in already, or a label move holding a label that can't
            be sent at all (:func:`_sendable`), each before anything is sent; the server can't
            move mail, it renumbered the folder since the rows were read, it refused the
            write, or it took the command and moved nothing, as it answers for a UID that no
            longer names a message: a ``COPYUID`` naming none of them, or on Gmail, under
            CONDSTORE, label stores naming none and a fetch after them showing none moved
            (:func:`_confirmed`, :func:`_relabeled_since`), or that fetch failed.
    """
    folder, uids = _one_folder(copies)
    here = source if source is not None else copies[0].source
    if target.name == folder:
        raise WriteRefused("that is the folder it is in already, so nothing was moved.")
    capabilities = session.capabilities()
    gmail = "X-GM-EXT-1" in capabilities
    # Where the mail is decides, not only where it is listed: mail in All Mail never leaves it
    # for a view, whatever the caller says it was listed in.
    in_all_mail = gmail and copies[0].special_use == _ALL_MAIL
    by_label = gmail and not target.location and (in_all_mail or not here.location)
    if not by_label and (why := session.why_no_move()) is not None:
        raise WriteRefused(why)
    if by_label and target.label is None and target.flag is None:
        # No place and no view, as a folder only the vault has, so there is no label to add,
        # and the source's coming off alone would leave the mail in no view at all.
        raise WriteRefused(f"{target.name} isn't a label on the server, so nothing was changed.")
    if by_label and here.location:
        # From All Mail itself there is no view to leave, so nothing is taken away: All Mail
        # as the rows name it has no label or flag to take.
        here = copies[0].source
        copies = _not_in_view(copies, target)
    if by_label:
        # A label no session can send refuses the whole move before anything is sent, even
        # the SELECT, rather than once the stores before its own have gone out (#232).
        _sendable((labels, value) for labels, value, _ in _label_stores(here, target))
    opened = _open(session, folder, copies[0].uidvalidity)
    if by_label:
        return _move_by_label(
            session,
            cache,
            copies,
            here,
            target,
            owed="CONDSTORE" in capabilities,
            before=opened.highest_modseq,
        )
    account = copies[0].account
    try:
        result = session.move(uids, target.name)
    except ImapError as error:
        raise WriteRefused(f"the server refused the move: {error}") from None
    new_uids = dict(result.copied.uids) if result.copied is not None else {}
    # Only the messages the server said it moved leave the folder's list, and only they are
    # written down (D9, invariant 1). MoveResult.uids is the UIDs asked for, which for a UID
    # MOVE naming a message that is no longer there is a tagged OK all the same (RFC 3501
    # §6.4.8), so it is COPYUID that says what really moved.
    confirmed = _confirmed(new_uids, owed="UIDPLUS" in capabilities)
    moved = list(copies) if confirmed is None else [c for c in copies if c.uid in confirmed]
    if not moved:
        raise WriteRefused(_NOTHING_MOVED)
    _mark_moved(
        cache,
        moved,
        destination=_Destination(target.name, result.copied.uidvalidity, new_uids)
        if result.copied is not None
        else None,
    )
    reversals = (
        tuple(
            Reversal(
                account=account,
                folder=target.name,
                uidvalidity=result.copied.uidvalidity,
                uid=new_uids[copy.uid],
                move_to=folder,
                cache_row=copy.row,
                present_again=True,
            )
            for copy in moved
            if copy.uid in new_uids
        )
        if result.copied is not None
        else ()
    )
    # Undo puts back all of it or none: a partial map would leave the user guessing.
    whole = len(reversals) == len(moved) and len(moved) == len(copies)
    # Said over what moved, not over what was asked: a batch holding a UID the server didn't
    # move would otherwise be counted as if it had.
    count = len(moved)
    words = f"Moved {'it' if count == 1 else f'{count:,} messages'} to {target.name}"
    back = f"Moved {'it' if count == 1 else 'them'} back to {folder}"
    return Moved(
        uids=tuple(sorted(copy.uid for copy in moved)),
        target=target.name,
        how=result.how,
        new_uids=new_uids,
        uidvalidity=None if result.copied is None else result.copied.uidvalidity,
        undo=Undoable(
            kind="move",
            account=account,
            words=words,
            undo_words=back,
            reversals=reversals if whole else (),
            why_not=None if whole and reversals else _NO_COPYUID,
        ),
    )


#: Why a move or a delete can't be undone: the server said nothing about where the mail went.
_NO_COPYUID = (
    "the server didn't say which UIDs the mail got where it went, so there is nothing to put "
    "back by UID; it is in the folder it was moved to"
)

#: Why a move or a delete didn't happen: the server took the command but moved nothing, which
#: is what it answers for a UID that no longer names a message.
_NOTHING_MOVED = (
    "the server moved nothing: its UIDPLUS named no copy, so this message isn't where the "
    "list says it is any more; sync, then try again."
)


def _confirmed(named: Collection[int], *, owed: bool) -> set[int] | None:
    """Work out which UIDs the server said a write really took, by the one rule both read.

    A tagged ``OK`` is never the answer. A ``UID MOVE`` naming a message that is no longer
    there is a tagged ``OK`` all the same (RFC 3501 §6.4.8, RFC 6851), and so is a ``UID
    STORE``. What a UID can be read in is a per-message reply, and each write has one, owed by
    one capability:

    ============  ==========================================  ===========
    Write         Reply that names a UID                       Owed by
    ============  ==========================================  ===========
    move          ``COPYUID``                                  UIDPLUS
    flag change   the untagged ``FETCH``'s MODSEQ, or a newer  CONDSTORE
                  MODSEQ a fetch after it shows
    label move    each store's untagged ``FETCH`` MODSEQ, or   CONDSTORE
                  a newer MODSEQ a fetch after them shows
    ============  ==========================================  ===========

    Three cases, the same for all three:

    - **Some UIDs named.** Taken as complete: a server that reports at all reports for
      everything the write took (RFC 4315 section 3; RFC 7162 section 3.1.4, whose Example 14
      shows the ``FETCH`` even under ``.SILENT``; for a flag change, a fetch of every UID the
      store's reply left out, :func:`_changed_since`, and for a label move, of every UID no
      store's reply named, :func:`_relabeled_since`). So a UID missing from it didn't take.
    - **None named, and the capability is advertised.** The write took nothing, by the same
      rule. The caller refuses, and writes nothing down.
    - **None named, and it isn't advertised.** Nothing was owed, so the silence says nothing:
      None, and the server's word stands. What that costs is the caller's to say
      (:data:`_NO_COPYUID`, :func:`change_flags`).

    **A Gmail label move** (:func:`_move_by_label`) sends up to four stores, ``+X-GM-LABELS``
    of the target's label, ``+FLAGS`` into Starred, ``-X-GM-LABELS`` of the source's label and
    ``-FLAGS`` out of Starred, or from All Mail itself one of the first two alone (#233), and
    this rule reads each one's reply on its own. Every store goes to every message, but the
    first two count as changing only the messages whose rows lacked the label, or the flag, so
    undo never reverses them for the others (#268). A store with nothing to change on a
    message draws no new mod-sequence for it (RFC 7162 section 3.1.11), so it names the
    messages it changed. For each message:

    - **Every store sent for it named it.** It moved. Its row takes its new labels; undo
      reverses every store that counts as changing it.
    - **Some did and some didn't.** It moved all the same. A store that named it shows the
      message is there, so one that didn't had nothing to change on it: the label it adds was
      there already, or the one it takes away wasn't. Undo reverses only the stores that named
      it, since reversing the others would take away a label the message had before the move,
      or add one it never had.
    - **None did, and a fetch after them shows it moved.** A ``.SILENT`` store owes no untagged
      ``FETCH``, and Gmail sends none (the owner's check, #311), so the messages no store named
      are fetched (:func:`_relabeled_since`). One the fetch shows with every store sent for it
      made, and changed since the move's ``SELECT``, moved: its row takes the labels the fetch
      shows, and undo reverses every store that counts as changing it, since the fetch can't
      say which of them changed it (:func:`_took`).
    - **None did, and the fetch doesn't show it moved.** It is gone, or labeled as the move
      would leave it already, or changed back since; either way the list is out of date.
      Nothing is written down for it, and undo has nothing for it. When that is every message,
      the move is refused, saying the message changed since the move began, but not as moved,
      when the fetch shows a MODSEQ above the ``SELECT``'s. A fetch that fails refuses the
      move too, saying it may be on the server.

    The undo reads its own stores the same way: one that names nothing, and whose fetch doesn't
    show it put back, is refused, and its row is left as the move left it. Without CONDSTORE
    nothing is named or owed, and nothing is fetched, so every store took every message it was
    sent for, as the server's word has it.

    Where the stores' replies name each message, as Dovecot's name what a store changed and RFC
    7162's Example 14 shows, nothing is fetched, so a server that reports costs no extra round
    trip. A server that named some stores and not others, as one naming flag stores and not
    label stores would, reads as **Some did and some didn't**: a move into Starred would be
    confirmed by its flag store alone, and its undo take ``\\Flagged`` away but not put
    ``\\Inbox`` back. Gmail names neither.

    Args:
        named: The UIDs the server's per-message reply named.
        owed: Whether the server advertises the capability that makes it name them.

    Returns:
        The UIDs the server confirmed, or None when it said nothing to go by.
    """
    if named:
        return set(named)
    return set() if owed else None


@dataclass(frozen=True, slots=True)
class _Destination:
    """Where a move put mail, as its ``COPYUID`` named it.

    Attributes:
        folder: The folder it went to, as the server lists it.
        uidvalidity: That folder's UIDVALIDITY.
        new_uids: Each source UID mapped to the UID it got there.
    """

    folder: str
    uidvalidity: int
    new_uids: Mapping[int, int]


@dataclass(frozen=True, slots=True)
class _LabelStore:
    """One store a Gmail label move sent, the messages it was sent for, those it counts as
    changing, and those its reply named.

    Attributes:
        labels: Whether it stored ``X-GM-LABELS``; False for a flag store, as Starred's.
        values: What it stored: one label, or one flag.
        add: Whether it added them, rather than took them away.
        sent: The UIDs it was sent for: every message of the move.
        changing: The UIDs it changes as the list has it, the only ones undo may reverse it
            for: every message, but for the target's store only those whose row lacked its
            label, or flag, so that undo never takes off one a message had (:func:`_relabel`,
            #268).
        named: The UIDs its reply named with a MODSEQ (:attr:`StoreResult.modseqs`).
    """

    labels: bool
    values: frozenset[str]
    add: bool
    sent: frozenset[int]
    changing: frozenset[int]
    named: frozenset[int]


def _move_by_label(
    session: WritableSession,
    cache: sqlite3.Connection,
    copies: Sequence[ServerCopy],
    here: MoveFolder,
    target: MoveFolder,
    *,
    owed: bool,
    before: int | None,
) -> Moved:
    """Move Gmail mail between two label views, or label mail in All Mail with a view's label,
    and write down what the server confirmed (D2).

    From a view, the target's label goes on every message and the view's comes off
    (:func:`_relabel`): a message the target's list shows already leaves the view as asked,
    keeps the label it had, and its undo puts back only the view's (#268), while one whose row
    is out of date about it still lands in the target's view.
    From All Mail itself (#233), ``here`` is All Mail, which has neither a label nor a flag, so
    only the target's goes on: the mail stays in every view it was in, the words say it was
    labeled rather than moved, and undo takes that one label off.

    Each store's reply is read by :func:`_confirmed`, as its table has it for a label move, and
    under CONDSTORE the messages no store's reply named are fetched (:func:`_relabeled_since`,
    #311), since Gmail names none. A message a store named, or the fetch shows moved, moved:
    its row takes its new labels, so it leaves the list of the view it was in and joins the
    other's at once. From a reply the labels are the row's with the move made; from the fetch,
    the labels it shows, which may hold another client's changes too. The row stays present,
    since the message never left All Mail, where it lives and keeps its UID; so its vault copy
    keeps reading as the server's, and no ``dirty`` mark is owed (D9, invariant 3). Taking the
    row out of the list instead would keep it out after the next sweep too, which searches All
    Mail again only when mail arrives or leaves, and its vault copy would then read as only
    copy.

    A flag, as Starred's, isn't written: the next sync finds it as a change and renames the
    vault file to match (D2), where a flag written now would read to it as no change at all.
    It finds it because no write moves the folder's cached HIGHESTMODSEQ, which only a sync
    does, so its ``CHANGEDSINCE`` starts below every change it hasn't read, a flag change made
    in between included (:func:`_write_flags`, #306). The fetch's MODSEQs never go into it
    either.

    Args:
        session: The session, with the folder the rows are synced from open for writing.
        cache: The header cache.
        copies: The messages, all of one account and folder.
        here: The view they are listed in, or All Mail itself, as a location (#233).
        target: The view they go to.
        owed: Whether the server advertises CONDSTORE, which owes each store's MODSEQs.
        before: The folder's HIGHESTMODSEQ as the move's own ``SELECT`` reported it, or None
            when it reported none, which leaves nothing to fetch by.

    Returns:
        What it did, over the messages a store named or the fetch showed moved, and how to
        undo it.

    Raises:
        WriteRefused: If the server refused a store, or, under CONDSTORE, no store named any
            of the messages and the fetch after them showed none moved, or that fetch failed.
            Nothing was written down.
    """
    folder, uids = _one_folder(copies)
    stores = _relabel(session, copies, here, target)
    named = frozenset(uid for store in stores for uid in store.named)
    try:
        relabeled = (
            _relabeled_since(
                session, [uid for uid in uids if uid not in named], stores, before=before
            )
            if owed
            else _Relabeled()
        )
    except ImapError as error:
        raise WriteRefused(_UNCHECKED.format(error=error)) from None
    shown = relabeled.moved
    confirmed = _confirmed(named | shown.keys(), owed=owed)
    moved = list(copies) if confirmed is None else [c for c in copies if c.uid in confirmed]
    if not moved:
        raise WriteRefused(_CHANGED_NOT_MOVED if relabeled.changed else _NOTHING_STORED)
    added = frozenset({target.label} if target.label else ())
    removed = frozenset({here.label} if here.label else ())
    with transaction(cache):
        for copy in moved:
            if copy.uid in shown:
                # A fetch shows the server's own labels, so those are written, as a flag change
                # writes the flags its fetch shows (#203).
                _set_labels(cache, copy.row, shown[copy.uid])
            else:
                _change_labels(cache, copy.row, add=added, remove=removed)
    account = copies[0].account
    # What each store took is worked out once for the move: worked out for each message, as a
    # new set of every UID the store named, it took time growing with the move's square (#231).
    fetched = frozenset(shown)
    took = [(store, _took(store, fetched, owed=owed)) for store in stores]
    # The labels were stored in the folder the rows are synced from, All Mail, where a Gmail
    # message lives and keeps its UID (D2); the label views have UIDs of their own, which no
    # reply named, so the undo works here.
    reversals = tuple(
        Reversal(
            account=account,
            folder=folder,
            uidvalidity=copy.uidvalidity,
            uid=copy.uid,
            cache_row=copy.row,
            relabeled=True,
            **_undoing(took, copy.uid),
        )
        for copy in moved
    )
    count = len(moved)
    what = "it" if count == 1 else f"{count:,} messages"
    them = "it" if count == 1 else "them"
    if here.location:
        # From All Mail nothing came off, so nothing moved: the mail is in every view it was
        # in and in the target's too, and undo takes off the one label it put on (#233).
        words = f"Labeled {what} {target.name}"
        back = f"Took the {target.name} label off {them}"
    else:
        # Undo reverses what the stores changed. That puts the mail back in the view it left,
        # unless the label or flag of that view was gone before the move; then undo leaves it
        # out of that view, as it was, and its words mustn't say otherwise.
        listed = {here.label, here.flag} - {None}
        returns = all(listed <= r.add_labels | r.add_flags for r in reversals)
        words = f"Moved {what} to {target.name}"
        back = (
            f"Moved {them} back to {here.name}"
            if returns
            else f"Put {them} back as {'it was' if count == 1 else 'they were'}"
        )
    return Moved(
        uids=tuple(sorted(copy.uid for copy in moved)),
        target=target.name,
        how="labels",
        new_uids={},
        uidvalidity=None,
        undo=Undoable(
            kind="move",
            account=account,
            words=words,
            undo_words=back,
            reversals=reversals,
        ),
    )


def _took(store: _LabelStore, fetched: frozenset[int], *, owed: bool) -> set[int] | None:
    """Work out which messages one of a Gmail label move's stores took, for its undo.

    Its reply is read by :func:`_confirmed`. A message no store's reply named, which the fetch
    after them shows moved (:func:`_relabeled_since`, #311), counts as taken by every store
    sent for it: the fetch shows each one's change made, but can't say which of them made it,
    and which found it made already. Undo reverses only the stores that count as changing it
    (:func:`_undoing`), and as the list has it each of those did change it: the target's
    counts only where the message's row lacked what it adds (:func:`_relabel`, #268), and the
    message is listed in the view whose label, or flag, the other takes away. Where the list is
    out of date, as when webmail gave the message the target's label since the last sync, a
    store that changed nothing counts all the same, and undo takes that label away.

    Args:
        store: The store.
        fetched: The messages the fetch showed moved, none of which any store's reply named.
        owed: Whether the server advertises CONDSTORE.

    Returns:
        The UIDs it took, or None when nothing tells, as without CONDSTORE.
    """
    took = _confirmed(store.named, owed=owed)
    if took is None or not fetched:
        return took
    return took | (store.sent & fetched)


@dataclass(frozen=True, slots=True)
class _Relabeled:
    """What the fetch after a Gmail label move's stores, or its undo's, showed (#311).

    Attributes:
        moved: Each UID it shows moved, with the labels it shows.
        changed: The UIDs it shows changed since the write's own ``SELECT``, but not as moved:
            another client changed them meanwhile, so the refusal says so rather than that the
            server changed nothing.
    """

    moved: dict[int, frozenset[str]] = field(default_factory=dict)
    changed: frozenset[int] = frozenset()


def _relabeled_since(
    session: WritableSession,
    uids: Sequence[int],
    stores: Sequence[_LabelStore],
    *,
    before: int | None,
) -> _Relabeled:
    """Fetch the messages no store of a Gmail label move, or of its undo, named, and keep those
    it shows moved (#311).

    A ``.SILENT`` store owes no untagged ``FETCH`` (:func:`change_flags`), and Gmail sends none
    for a store of labels or of flags: on the owner's account, ``m`` into a label and into
    Starred, and their ``u``, each said the server changed nothing while Gmail's web view
    showed the change made (2026-12-11). So the messages no store's reply named are read as a
    flag change's are (:func:`_changed_since`, #203), with ``UID FETCH (FLAGS MODSEQ
    X-GM-LABELS)``, which is answered for every message the folder holds. A message it shows
    with every store sent for it made, the label or flag each added there and the one each
    took away gone, and with a MODSEQ above the HIGHESTMODSEQ the write's own ``SELECT``
    reported, changed after that ``SELECT``, and is taken as moved by this write.

    That takes in more than the stores changed, as for a flag change. The MODSEQ says that
    something changed the message after the ``SELECT``, not what: another client's change to
    its labels or flags raises it as well. So a store with nothing to change on a message, as
    when the list is out of date about it, counts whenever anything touched the message between
    the ``SELECT`` and the fetch, and the fetch can't say which of a message's stores changed
    it (:func:`_took`). Nothing reads as only copy either way: a label move never clears
    ``present``.

    Every store sent for a message is checked, the target's included where the message's row
    carried its label already and it doesn't count as changing it (:func:`_relabel`, #268):
    after the move the message must be in the target's view and out of the source's, as asked.

    Any other message is left out:

    - one the fetch doesn't show: All Mail holds no message under that UID any more;
    - one it shows with a MODSEQ no higher: nothing has touched it since the ``SELECT``, so the
      stores had nothing to change on it, its labels being as the move would leave them
      already, and left its MODSEQ alone (RFC 7162 section 3.1.11);
    - one it shows without a store's change: the server didn't keep it, or another client
      changed the labels again since. With a MODSEQ above the ``SELECT``'s, it is reported as
      changed, so the refusal says the message changed since, but not as moved;
    - one whose labels it can't read, which the adapter leaves out of the fetch, or shows
      without them.

    A folder whose ``SELECT`` reported no HIGHESTMODSEQ leaves nothing to compare with, so
    nothing is fetched, and the stores' replies alone decide, as for a flag change.

    Each fetch is logged with its counts alone, so the log shows which answer Gmail gives.

    Args:
        session: The session, with All Mail open for writing, on a server with CONDSTORE.
        uids: The UIDs no store's reply named.
        stores: The stores sent, each with the UIDs it was sent for.
        before: The folder's HIGHESTMODSEQ as the ``SELECT`` before the stores reported it, or
            None when it reported none.

    Returns:
        Each UID the fetch shows moved, with the labels it shows, and those it shows changed
        since the ``SELECT`` but not as moved.

    Raises:
        ImapError: If the fetch fails.
    """
    if not uids or before is None:
        return _Relabeled()
    moved: dict[int, frozenset[str]] = {}
    changed: set[int] = set()
    for row in session.fetch_flags(uids):
        if row.modseq is None or row.modseq <= before or row.gm_labels is None:
            continue
        sent = [store for store in stores if row.uid in store.sent]
        if sent and all(_shows(store, row) for store in sent):
            moved[row.uid] = row.gm_labels
        else:
            changed.add(row.uid)
    logger.info(
        "a label move's stores didn't name %d of its messages; a fetch showed %d of those moved",
        len(uids),
        len(moved),
    )
    return _Relabeled(moved, frozenset(changed))


def _shows(store: _LabelStore, row: FlagRow) -> bool:
    """Say whether a fetched message shows a label move's store made.

    Args:
        store: The store.
        row: The message, as the fetch shows it.

    Returns:
        Whether what the store adds is there, or what it takes away is gone; False when the
        fetch shows no labels.
    """
    held = row.gm_labels if store.labels else row.flags
    if held is None:
        return False
    return store.values <= held if store.add else not store.values & held


def _not_in_view(copies: Sequence[ServerCopy], view: MoveFolder) -> list[ServerCopy]:
    """Leave out the messages a Gmail view's list shows already, before labeling mail in All
    Mail with the view's label (#233).

    Its label, or Starred's flag, would change nothing on them. Gmail's answer to a store that
    changes nothing is unobserved, and were it to name the message with a MODSEQ all the same,
    the label would read as put on by ``m``, and undo would take away a label the message had
    before. So a message whose row carries it, as the view's list reads rows, gets no store.
    A move between two views sends the target's store to such a message all the same, since
    its source's store would otherwise leave it in no view, and only counts it as changing the
    others (:func:`_relabel`, #268); from All Mail nothing comes off, so a message left out
    stays in every view it was in. A row that lacks it while the server has it is left to the
    store's own reply (:func:`_confirmed`); one that carries it while the server no longer
    does, as after webmail took it off since the last sync, is refused like the others, and the
    refusal says to sync, as the other refusals of a list out of date do.

    Args:
        copies: The messages, in All Mail.
        view: The view they are to be labeled with.

    Returns:
        The others, in the order given.

    Raises:
        WriteRefused: If the list shows every one of them in the view already. Nothing was
            sent.
    """
    wanted = [copy for copy in copies if not _in_view(copy, view)]
    if not wanted:
        what, isnt = ("it is", "it isn't") if len(copies) == 1 else ("they are", "they aren't")
        raise WriteRefused(
            f"{what} in {view.name} already, as far as the list knows, so nothing was changed; "
            f"if {isnt}, sync, then try again."
        )
    return wanted


def _in_view(copy: ServerCopy, view: MoveFolder) -> bool:
    """Say whether a Gmail view's list shows a message already.

    It does when the message's row carries the view's label, or for Starred its flag, as
    :mod:`~mail_archive.core.listing` reads rows into a view. A row whose labels were never
    read carries none.

    Args:
        copy: The message, in All Mail.
        view: The view.

    Returns:
        Whether it does; False for a folder that is no view.
    """
    if view.label is None and view.flag is None:
        return False
    labeled = view.label is None or _carries(copy, labels=True, value=view.label)
    flagged = view.flag is None or _carries(copy, labels=False, value=view.flag)
    return labeled and flagged


def _carries(copy: ServerCopy, *, labels: bool, value: str) -> bool:
    """Say whether a message's row carries a Gmail label, or a flag, as a view's list reads
    rows (:mod:`~mail_archive.core.listing`).

    Args:
        copy: The message, in All Mail.
        labels: Whether ``value`` is a label rather than a flag.
        value: The label, or the flag.

    Returns:
        Whether it does; for a label, False on a row whose labels were never read.
    """
    if labels:
        return copy.labels is not None and value in copy.labels
    return value in copy.flags


def _label_stores(here: MoveFolder, target: MoveFolder) -> tuple[tuple[bool, str, bool], ...]:
    """Work out a Gmail label move's stores, in the order they go out (D2).

    The target's label goes on before the source's comes off, so the mail is never listed in
    neither folder, not even for the moment between the two commands. Gmail's Starred folder
    is a view of the ``\\Flagged`` flag rather than of a label, so it is moved into and out of
    with a flag store. All Mail has neither a label nor a flag, so from it only the target's
    store goes out (#233).

    Args:
        here: The folder the mail is in.
        target: Where it goes.

    Returns:
        Each store: whether it stores a label rather than a flag, the value, and whether it
        adds it.
    """
    planned = (
        (True, target.label, True),
        (False, target.flag, True),
        (True, here.label, False),
        (False, here.flag, False),
    )
    return tuple((labels, value, add) for labels, value, add in planned if value)


def _relabel(
    session: WritableSession,
    copies: Sequence[ServerCopy],
    here: MoveFolder,
    target: MoveFolder,
) -> tuple[_LabelStore, ...]:
    """Send a Gmail label move's stores, with ``±X-GM-LABELS`` (D2), in the order
    :func:`_label_stores` gives. :func:`move_messages` has checked their values already, before
    anything was sent (:func:`_sendable`, #232).

    Every store goes to every message. The target's label, or Starred's flag, goes on a message
    whose row carries it already too, where it changes nothing: the row may be out of date, as
    after webmail took the label off since the last sync, or after this app's own move out of
    Starred, whose flag only the next sync writes into the row, and with only the source's
    store the message would leave the view it was in for no other. But the target's store
    counts as changing only the messages whose rows lacked its label, or flag
    (:attr:`_LabelStore.changing`, #268), so undo never reverses it for the others: were its
    reply to name them all the same, as a Gmail that names a store with nothing to change
    would, or were nothing owed to tell them apart, as without CONDSTORE, or did a fetch stand
    in for the reply (:func:`_took`), undo would take away a label they had before the move.
    The source's label, or flag, comes off every message, so each leaves the view as asked,
    and counts as changing them all.

    Args:
        session: The session, with the folder the rows are synced from open for writing.
        copies: The messages, all of one folder.
        here: The folder the mail is in.
        target: Where it goes.

    Returns:
        The stores it sent, in order, each with the UIDs it was sent for, those it counts as
        changing, and those its reply named.

    Raises:
        WriteRefused: If the server refused a store.
    """
    uids = tuple(sorted({copy.uid for copy in copies}))
    sent: list[_LabelStore] = []
    try:
        for labels, value, add in _label_stores(here, target):
            changing = frozenset(
                copy.uid
                for copy in copies
                if not (add and _carries(copy, labels=labels, value=value))
            )
            store = session.store_labels if labels else session.store_flags
            reply = store(uids, (value,), add=add)
            sent.append(
                _LabelStore(
                    labels,
                    frozenset({value}),
                    add,
                    frozenset(uids),
                    changing,
                    frozenset(reply.modseqs),
                )
            )
    except ImapError as error:
        raise WriteRefused(f"the server refused the label change: {error}") from None
    return tuple(sent)


def _undoing(
    stores: Sequence[tuple[_LabelStore, set[int] | None]], uid: int
) -> dict[str, frozenset[str]]:
    """Work out what undo must store to put one message's labels back.

    It is the reverse of each store that counts as changing the message and took it, by
    :func:`_confirmed`. A store that doesn't count as changing it, as the target's on a message
    whose row carried the target's label already (:func:`_relabel`, #268), changed nothing on
    it as the list has it, so its reverse is left out whatever :func:`_confirmed` reads, even
    where it can't tell, as without CONDSTORE. So is the reverse of a store that didn't name a
    message another store named: it had nothing to change on it. Either reverse would take away
    a label the message had before the move, or add one it never had.

    Args:
        stores: The stores the move sent, from :func:`_relabel`, each with the UIDs it took,
            as :func:`_took` reads its reply and the fetch after it, or None when it can't
            tell: worked out once for the whole move, not for each message (#231).
        uid: The message's UID.

    Returns:
        :class:`Reversal`'s ``add_labels``, ``remove_labels``, ``add_flags`` and
        ``remove_flags``.
    """
    back: dict[str, frozenset[str]] = {
        "add_labels": frozenset(),
        "remove_labels": frozenset(),
        "add_flags": frozenset(),
        "remove_flags": frozenset(),
    }
    for store, took in stores:
        if uid not in store.changing or (took is not None and uid not in took):
            continue
        key = f"{'remove' if store.add else 'add'}_{'labels' if store.labels else 'flags'}"
        back[key] = back[key] | store.values
    return back


def _change_labels(
    cache: sqlite3.Connection, row: int, *, add: frozenset[str], remove: frozenset[str]
) -> None:
    """Add and take away Gmail labels in one header cache row, in the caller's transaction.

    The labels are read from the row as sync wrote them, and written back the way sync writes
    them, so the next sync reads the server's same labels as no change. A row whose labels were
    never read, or can't be, is left as it is.

    Args:
        cache: The header cache.
        row: The ``server_messages`` row.
        add: Labels to add.
        remove: Labels to take away.
    """
    found = cache.execute("SELECT labels FROM server_messages WHERE id = ?", (row,)).fetchone()
    if found is None or found[0] is None:
        return
    try:
        held = json.loads(found[0])
    except ValueError:
        return
    if not isinstance(held, list):
        return
    _set_labels(cache, row, ({str(label) for label in held} | add) - remove)


def _set_labels(cache: sqlite3.Connection, row: int, labels: Iterable[str]) -> None:
    """Write Gmail labels into one header cache row, in the caller's transaction.

    They are written the way sync writes them, sorted, in compact JSON, so the next sync reads
    the server's same labels as no change. A fetch that confirms a label move, or its undo,
    shows the server's own labels (:func:`_relabeled_since`), which are written as they are,
    even into a row whose labels were never read.

    Args:
        cache: The header cache.
        row: The ``server_messages`` row.
        labels: The labels.
    """
    cache.execute(
        "UPDATE server_messages SET labels = ? WHERE id = ?",
        (json.dumps(sorted(labels), ensure_ascii=False, separators=(",", ":")), row),
    )


# Writes a moved message's row in the folder it went to, from the row it had in the folder it
# left: the same message, whose headers and flags the move didn't change. `renumbered` stays 0,
# since the UID is the server's own from COPYUID rather than one this cache worked out, and
# `thread` comes along, since the message belongs to the conversation it belonged to before,
# with what threads a minimal row, and which version of the minimal fetch read it (cache
# migrations 0010 and 0011). A row the cache already has under that UID, from an earlier sweep,
# is overwritten and present again, as sync's own insert does (sync._INSERT).
_COPY_ROW = """
INSERT INTO server_messages (
    account, folder_id, uidvalidity, uid, identity, message_id, gm_msgid, gm_thrid, labels,
    flags, internal_date, size, subject, from_name, from_address, to_names, to_addresses,
    cc_names, cc_addresses, date, has_attachment, in_reply_to, refs, list_unsubscribe,
    precedence, auto_submitted, unreadable_headers, minimal_in_reply_to, minimal_refs,
    minimal_date, minimal_gm_thrid, minimal_fetch, sha256, thread
)
SELECT
    account, :folder_id, :uidvalidity, :uid, identity, message_id, gm_msgid, gm_thrid, labels,
    flags, internal_date, size, subject, from_name, from_address, to_names, to_addresses,
    cc_names, cc_addresses, date, has_attachment, in_reply_to, refs, list_unsubscribe,
    precedence, auto_submitted, unreadable_headers, minimal_in_reply_to, minimal_refs,
    minimal_date, minimal_gm_thrid, minimal_fetch, sha256, thread
FROM server_messages WHERE id = :row
ON CONFLICT (folder_id, uidvalidity, uid) DO UPDATE SET
    identity = excluded.identity,
    message_id = excluded.message_id,
    gm_msgid = excluded.gm_msgid,
    gm_thrid = excluded.gm_thrid,
    labels = excluded.labels,
    flags = excluded.flags,
    internal_date = excluded.internal_date,
    size = excluded.size,
    subject = excluded.subject,
    from_name = excluded.from_name,
    from_address = excluded.from_address,
    to_names = excluded.to_names,
    to_addresses = excluded.to_addresses,
    cc_names = excluded.cc_names,
    cc_addresses = excluded.cc_addresses,
    date = excluded.date,
    has_attachment = excluded.has_attachment,
    in_reply_to = excluded.in_reply_to,
    refs = excluded.refs,
    list_unsubscribe = excluded.list_unsubscribe,
    precedence = excluded.precedence,
    auto_submitted = excluded.auto_submitted,
    unreadable_headers = excluded.unreadable_headers,
    minimal_in_reply_to = excluded.minimal_in_reply_to,
    minimal_refs = excluded.minimal_refs,
    minimal_date = excluded.minimal_date,
    minimal_gm_thrid = excluded.minimal_gm_thrid,
    minimal_fetch = excluded.minimal_fetch,
    sha256 = excluded.sha256,
    thread = excluded.thread,
    present = 1,
    superseded = 0
"""


def _mark_moved(
    cache: sqlite3.Connection,
    copies: Sequence[ServerCopy],
    *,
    destination: _Destination | None = None,
) -> None:
    """Move the messages in the header cache too: out of the folder's list, and into the one
    they went to.

    Taking a row out of its folder's list is not enough on its own. Every test
    :data:`~mail_archive.core.state.VAULT_ON_SERVER` makes needs a present ``server_messages``
    row, so a vault copy whose only row has just gone would read as "nowhere on the server",
    and an account that still read as completely swept would call it only copy, which D9's
    invariant 3 forbids while the mail sits in the server's Trash. Two things stop that:

    - the destination's row is written where ``COPYUID`` named its UID, so the message reads
      "server copy in Trash" (D9, D10) at once rather than after the next sync;
    - the account is marked dirty, as sync marks it when it finds mail gone
      (:meth:`~mail_archive.core.sync._AccountSync._mark_dirty`), so that nothing can be
      called only copy until a sweep that began after the move completes
      (:func:`_mark_written`). It covers what the first can't: a move the server gave no
      ``COPYUID`` for, and a destination this cache has never listed. A sweep already under
      way when the move is written down, whose last round may have read the ``STATUS`` of both
      folders just before the move and so seen nothing move, completes without clearing it
      (#265).

    Args:
        cache: The header cache.
        copies: The messages.
        destination: Where they went, when ``COPYUID`` said; None writes no row there.
    """
    with transaction(cache):
        cache.executemany(
            "UPDATE server_messages SET present = 0 WHERE id = ?",
            [(copy.row,) for copy in copies],
        )
        if destination is not None:
            _list_at_destination(cache, copies, destination)
        # A message that left one folder may be in another no sweep has reached since.
        _mark_written(cache, copies[0].account)


def _mark_written(cache: sqlite3.Connection, account: str) -> None:
    """Mark the account dirty for a write that took a message's row out of its folder's list,
    in the caller's transaction.

    The message may be in a folder no sweep has found it in since, so until one does, nothing
    can be called only copy (D9, invariant 3). The write counts its mark in
    ``accounts.write_marks`` too (cache migration 0013), and a sweep clears the mark only if
    that count is what it was as the sweep's run began (#265): a sweep already under way may
    have read the folders the write changed just before it, so it leaves the mark for one that
    began after. Both are in ``cache.db``, so this holds across connections and processes, as
    for the TUI's writes beside its own sweeps, or beside the CLI's sync.

    Args:
        cache: The header cache, in a transaction.
        account: The account id.
    """
    cache.execute(
        "UPDATE accounts SET dirty = 1, write_marks = write_marks + 1 WHERE id = ?", (account,)
    )


def _list_at_destination(
    cache: sqlite3.Connection, copies: Sequence[ServerCopy], destination: _Destination
) -> None:
    """Write each moved message's row in the folder it went to, in the caller's transaction.

    The row is the source row's own columns under the new folder, UIDVALIDITY and UID: the
    message is the same one, and its headers and flags came off the server unchanged by the
    move. A folder this cache has never listed has no row to hang one on, so those messages
    are left to the next sync, which the dirty mark waits for: a sweep that began after the
    move (#265).

    A Gmail view's own folder, where a move out of Trash or Spam puts mail, gets one too,
    though sync doesn't sweep it: no list of the view reads it, and the next sync drops it,
    keeping the account dirty until its sweep has found the message in All Mail. Until then it
    is the one present row the message has, so its vault copy reads as in your vault. The
    dirty mark the move set would keep the copy from reading as only copy without the row too
    (D9, invariant 3), even past a sweep that read the source folder's ``STATUS`` just before
    the move and completes after it: that sweep leaves the mark for one that began after the
    move (#265). A move from that row to All Mail can't be undone back into the view: undo
    refuses to move mail out of All Mail into a view (:func:`_into_a_view`, #233).

    Args:
        cache: The header cache.
        copies: The messages that moved.
        destination: Where they went.
    """
    folder_id = cache.execute(
        "SELECT id FROM folders WHERE account = ? AND name = ?",
        (copies[0].account, destination.folder),
    ).fetchone()
    if folder_id is None:
        return
    cache.executemany(
        _COPY_ROW,
        [
            {
                "row": copy.row,
                "folder_id": folder_id[0],
                "uidvalidity": destination.uidvalidity,
                "uid": destination.new_uids[copy.uid],
            }
            for copy in copies
            if copy.uid in destination.new_uids
        ],
    )


def record_removed(
    cache: sqlite3.Connection,
    account: str,
    folder: str,
    uidvalidity: int,
    gone: Mapping[int, tuple[int, int] | None],
    *,
    trash: str | None,
) -> None:
    """Write down in the header cache mail that archive & delete took off a folder (#14).

    Each message's row leaves the folder's list, as after a move (:func:`_mark_moved`). In
    trash mode, ``trash`` names the folder it went to: the row is written there too, under the
    UIDVALIDITY and UID the server's ``COPYUID`` gave, so the vault copy reads "server copy in
    Trash" at once (D9, invariant 3), and the account is marked dirty, as after any move
    (:func:`_mark_written`), since a message the server named no copy of is somewhere no sweep
    has found it yet. In expunge mode the message is gone, as ``UID SEARCH`` confirmed, so the
    account isn't marked: its vault copy reads as only copy at once, while the account's last
    complete sweep stands. Written twice, as after a crash, it changes nothing the second time.

    Args:
        cache: The header cache.
        account: The account id.
        folder: The folder the messages left, as sync lists it.
        uidvalidity: Its UIDVALIDITY.
        gone: Each message's UID there, with its Trash UIDVALIDITY and UID, where known.
        trash: The Trash folder they went to, in trash mode; None in expunge mode.
    """
    with transaction(cache):
        rows = cache.execute(
            "SELECT s.id, s.uid FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE s.account = ? AND f.name = ? AND s.uidvalidity = ? "
            "AND s.uid IN (SELECT value FROM json_each(?))",
            (account, folder, uidvalidity, json.dumps(sorted(gone))),
        ).fetchall()
        cache.executemany(
            "UPDATE server_messages SET present = 0 WHERE id = ?", [(row,) for row, _ in rows]
        )
        if trash is None:
            return
        target = cache.execute(
            "SELECT id FROM folders WHERE account = ? AND name = ?", (account, trash)
        ).fetchone()
        if target is not None:
            cache.executemany(
                _COPY_ROW,
                [
                    {"row": row, "folder_id": target[0], "uidvalidity": where[0], "uid": where[1]}
                    for row, uid in rows
                    if (where := gone.get(uid)) is not None
                ],
            )
        _mark_written(cache, account)


# --- Plain delete -------------------------------------------------------------------------------


def plain_delete(
    session: WritableSession,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    copies: Sequence[ServerCopy],
    trash: MoveFolder,
    *,
    bodies: BodyCache | None = None,
    now: datetime | None = None,
) -> Deleted:
    """Delete mail the user chose to delete: to Trash, and into the deleted-mail bin (D9).

    No vault copy is needed, and no vault file is touched. The caller holds the vault's lock.

    Args:
        session: A writable session on the account's server.
        cache: The header cache, with ``vault.db`` attached.
        vault: The vault, for the deleted-mail bin's records and copies.
        vault_db: ``vault.db``.
        copies: The messages, all of one account and folder.
        trash: The Trash folder, as SPECIAL-USE names it.
        bodies: The On Demand cache, whose bytes are copied to the vault bin for mail that was
            never archived; None copies none.
        now: When it is deleted; the current time when None.

    Returns:
        What it did, and how to undo it.

    Raises:
        ValueError: If ``copies`` is empty or names more than one folder.
        WriteRefused: If the mail is in Trash already, the server can't move mail, it
            renumbered the folder since the rows were read, it refused the move, or it took
            the move and moved nothing, in which case nothing is written down.
    """
    folder, _ = _one_folder(copies)
    moment = now or _now()
    when = int(moment.timestamp())
    moved = move_messages(session, cache, copies, trash)
    # Only what the move really moved is written down: on a server without MOVE, a message its
    # UID COPY didn't name is still in its folder, so nothing says it was deleted. The set is
    # made once, not once a message (#231).
    took = set(moved.uids)
    gone = [copy for copy in copies if copy.uid in took]
    # Now that the mail has left the folder, so a move the server refuses leaves no entry
    # behind. The bytes are in the On Demand cache, on this machine, so the move doesn't
    # take them away.
    kept = _keep_bytes(vault, vault_db, gone, bodies, now=moment)
    rows = _record_deletes(vault_db, gone, trash, moved, kept, when)
    # Both are keyed by the UID the message had before the move, which is the one every
    # reversal can be traced back to; its own UID is the Trash UID, which a message the move
    # gave no COPYUID for has none of.
    old_uids = _uids_by_row(gone)
    reversals = tuple(
        replace(
            reversal,
            deleted_row=rows.get(_uid_of(old_uids, reversal)),
            bin_entry=kept.get(_uid_of(old_uids, reversal)),
        )
        for reversal in moved.undo.reversals
    )
    count = "it" if len(gone) == 1 else f"{len(gone):,} messages"
    return Deleted(
        uids=tuple(moved.uids),
        trash=trash.name,
        rows=tuple(rows.values()),
        kept=tuple(kept.values()),
        in_vault=sum(1 for copy in gone if copy.in_vault),
        undo=Undoable(
            kind="delete",
            account=copies[0].account,
            words=f"Deleted {count}: it is in {trash.name}",
            undo_words=f"Put {count} back in {folder}",
            reversals=reversals,
            why_not=moved.undo.why_not,
        ),
    )


def _uids_by_row(copies: Sequence[ServerCopy]) -> dict[int, int]:
    """Map each message's header cache row to the UID it had before it was moved.

    It is made once for a delete, so that each reversal's old UID is a lookup in it rather
    than a scan of every message, which took time growing with the delete's square (#231).
    Where two copies name one row, the first one's UID is kept, as a scan in order finds it.

    Args:
        copies: The messages.

    Returns:
        Each row's UID.
    """
    uids: dict[int, int] = {}
    for copy in copies:
        uids.setdefault(copy.row, copy.uid)
    return uids


def _uid_of(uids: Mapping[int, int], reversal: Reversal) -> int:
    """Find the UID a reversal's message had before it was moved.

    Args:
        uids: Each message's header cache row, mapped to its UID (:func:`_uids_by_row`).
        reversal: The reversal, whose UID is the one in Trash.

    Returns:
        The old UID, or 0 when none matches, which keeps the lookup harmless.
    """
    if reversal.cache_row is None:
        return 0
    return uids.get(reversal.cache_row, 0)


def _keep_bytes(
    vault: Vault,
    vault_db: sqlite3.Connection,
    copies: Sequence[ServerCopy],
    bodies: BodyCache | None,
    *,
    now: datetime,
) -> dict[int, int]:
    """Copy into the vault bin the bytes of mail that was cached but never archived (#33).

    Mail already in the vault keeps its vault file, so nothing is copied for it. Bytes that
    aren't cached can't be copied: the delete is the user's choice either way (D9). The copies
    go in batches of at most :data:`KEEP_BATCH` messages and :data:`KEEP_BATCH_BYTES`, each
    with its flushes and ``vault.db``'s commits shared (:func:`mail_archive.core.bin.put_copies`,
    #339). A copy that can't be kept is logged and costs no other its entry, and one batch
    that fails as a whole is logged and costs the next nothing.

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        copies: The messages.
        bodies: The On Demand cache, or None.
        now: When the entries are made.

    Returns:
        Each UID's vault bin entry, for those that got one.
    """
    if bodies is None:
        return {}
    kept: dict[int, int] = {}
    batch: list[tuple[int, vault_bin.Copy]] = []
    size = 0
    for copy in copies:
        if copy.in_vault:
            continue
        data = bodies.get(copy.account, copy.folder, copy.uidvalidity, copy.uid)
        if data is None:
            continue
        if batch and (len(batch) == KEEP_BATCH or size + len(data) > KEEP_BATCH_BYTES):
            kept.update(_keep_batch(vault, vault_db, batch, now))
            batch, size = [], 0
        note = {
            "account": copy.account,
            "folder": copy.folder,
            "uidvalidity": copy.uidvalidity,
            "uid": copy.uid,
            "flags": sorted(copy.flags),
        }
        path = _bin_path(vault, vault_db, copy)
        batch.append((copy.uid, vault_bin.Copy(data, path, vault_bin.Reason.DELETED, note)))
        size += len(data)
    if batch:
        kept.update(_keep_batch(vault, vault_db, batch, now))
    return kept


def _keep_batch(
    vault: Vault,
    vault_db: sqlite3.Connection,
    batch: Sequence[tuple[int, vault_bin.Copy]],
    now: datetime,
) -> dict[int, int]:
    """Keep one batch of copies in the vault bin (:func:`_keep_bytes`).

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        batch: Each copy, with the UID of the message it is a copy of.
        now: When the entries are made.

    Returns:
        Each UID's vault bin entry, for those that got one.
    """
    try:
        results = vault_bin.put_copies(vault, vault_db, [copy for _, copy in batch], now=now)
    except (vault_bin.BinError, VaultError, OSError, sqlite3.Error) as error:
        logger.warning(
            "couldn't keep copies of %d deleted messages in the vault bin: %s", len(batch), error
        )
        return {}
    kept: dict[int, int] = {}
    for (uid, _), result in zip(batch, results, strict=True):
        if isinstance(result, vault_bin.Entry):
            kept[uid] = result.id
        else:
            logger.warning("couldn't keep a copy of deleted mail in the vault bin: %s", result)
    return kept


def _bin_path(vault: Vault, vault_db: sqlite3.Connection, copy: ServerCopy) -> str:
    """Say where a deleted message's copy belongs in the vault, for its bin entry.

    It is the path the message would have been archived to: the folder's recorded directory
    where ``vault.db`` has one, else the directory its name encodes to (D2).

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        copy: The message.

    Returns:
        The path, relative to the vault, with ``/`` between levels.
    """
    folder_id = find_vault_folder(vault_db, copy.account, copy.folder, copy.delimiter)
    path: str | None = None
    if folder_id is not None:
        found = vault_db.execute("SELECT path FROM folders WHERE id = ?", (folder_id,)).fetchone()
        path = None if found is None else found[0]
    if path is None:
        try:
            segments = folder_segments(copy.folder, copy.delimiter)
        except ValueError:
            segments = (copy.folder,)
        path = "/".join(encode_segment(segment) for segment in segments)
    name = f"{copy.uidvalidity}-{copy.uid}{SEPARATOR}2,{flag_letters(copy.flags)}.eml"
    return "/".join((MAILDIR, copy.account, path, "cur", name))


def _record_deletes(
    vault_db: sqlite3.Connection,
    copies: Sequence[ServerCopy],
    trash: MoveFolder,
    moved: Moved,
    kept: Mapping[int, int],
    when: int,
) -> dict[int, int]:
    """Write a deleted-mail row for each message, with the Trash UID from ``COPYUID``.

    Args:
        vault_db: ``vault.db``.
        copies: The messages.
        trash: The Trash folder.
        moved: What the move did.
        kept: Each UID's vault bin entry.
        when: When they were deleted, in Unix seconds.

    Returns:
        Each message's ``deleted_mail`` row, by the UID it had before the move: the Trash UID
        is missing for a message the move gave no ``COPYUID`` for, so it can't key these.
    """
    places = {uid: (moved.uidvalidity, new) for uid, new in moved.new_uids.items()}
    return _record_plain(vault_db, copies, trash.name, places, kept, when)


def write_down_plain_deletes(
    vault: Vault,
    vault_db: sqlite3.Connection,
    copies: Sequence[ServerCopy],
    *,
    trash: str | None,
    places: Mapping[int, tuple[int, int] | None],
    bodies: BodyCache | None,
    now: datetime,
) -> tuple[int, int]:
    """Write down mail a plain delete took off the server by UID (Bulk Delete, #15), as
    :func:`plain_delete` writes down its own (D9, invariant 1): the bytes of mail cached but
    never archived copied into the vault bin, then a deleted-mail row for each message, with
    where it went in Trash. In expunge mode (``trash`` None) each message's own vault row, the
    one archived from its folder, UIDVALIDITY and UID, or on Gmail its X-GM-MSGID's, then reads
    as only copy at once, as archive & delete's expunge mode has it (D9, invariant 3).

    The caller holds the vault's lock, and has written the header cache down
    (:func:`record_removed`).

    Args:
        vault: The vault.
        vault_db: ``vault.db``.
        copies: The messages the server no longer has, all of one account and folder.
        trash: The Trash folder they went to; None when they were expunged.
        places: Each UID's Trash UIDVALIDITY and UID, as the server's ``COPYUID`` named them;
            a UID without one has None, or none at all.
        bodies: The On Demand cache, whose bytes are copied to the vault bin for mail that was
            never archived; None copies none.
        now: When they were deleted.

    Returns:
        How many deleted-mail rows were written, and how many copies the vault bin kept.
    """
    if not copies:
        return 0, 0
    kept = _keep_bytes(vault, vault_db, copies, bodies, now=now)
    known = {uid: where for uid, where in places.items() if where is not None}
    rows = _record_plain(vault_db, copies, trash, known, kept, int(now.timestamp()))
    if trash is None:
        when = int(now.timestamp())
        with transaction(vault_db):
            vault_db.executemany(
                "UPDATE messages SET server_gone_at = ? WHERE id = ? AND server_gone_at IS NULL",
                [(when, copy.vault_row) for copy in copies if copy.vault_row is not None],
            )
    return len(rows), len(kept)


def _record_plain(
    vault_db: sqlite3.Connection,
    copies: Sequence[ServerCopy],
    trash: str | None,
    places: Mapping[int, tuple[int | None, int]],
    kept: Mapping[int, int],
    when: int,
) -> dict[int, int]:
    """Write a deleted-mail row for each message: :func:`_record_deletes`, for a move or an
    expunge.

    Args:
        vault_db: ``vault.db``.
        copies: The messages.
        trash: The Trash folder they went to; None when they were expunged.
        places: Each UID's Trash UIDVALIDITY and UID, where the server named them.
        kept: Each UID's vault bin entry.
        when: When they were deleted, in Unix seconds.

    Returns:
        Each message's ``deleted_mail`` row, by the UID it had before the delete.
    """
    rows: dict[int, int] = {}
    with transaction(vault_db):
        for copy in copies:
            where = places.get(copy.uid)
            new_uid = None if where is None else where[1]
            cursor = vault_db.execute(
                """INSERT INTO deleted_mail (
                    account, folder, uidvalidity, uid, message_id, identity, gm_msgid, flags,
                    subject, from_name, from_address, internal_date, size, deleted_at,
                    trash_folder, trash_uidvalidity, trash_uid, bin_entry, in_vault
                ) VALUES (
                    :account, :folder, :uidvalidity, :uid, :message_id, :identity, :gm_msgid,
                    :flags, :subject, :from_name, :from_address, :internal_date, :size,
                    :deleted_at, :trash_folder, :trash_uidvalidity, :trash_uid, :bin_entry,
                    :in_vault
                )""",
                {
                    "account": copy.account,
                    "folder": copy.folder,
                    "uidvalidity": copy.uidvalidity,
                    "uid": copy.uid,
                    "message_id": copy.message_id,
                    "identity": copy.identity,
                    "gm_msgid": copy.gm_msgid,
                    "flags": json.dumps(sorted(copy.flags)),
                    "subject": copy.subject,
                    "from_name": copy.from_name,
                    "from_address": copy.from_address,
                    "internal_date": copy.internal_date,
                    "size": copy.size,
                    "deleted_at": when,
                    "trash_folder": trash,
                    "trash_uidvalidity": None if where is None or new_uid is None else where[0],
                    "trash_uid": new_uid,
                    "bin_entry": kept.get(copy.uid),
                    "in_vault": int(copy.in_vault),
                },
            )
            if cursor.lastrowid is not None:
                rows[copy.uid] = cursor.lastrowid
    return rows


# --- APPEND -------------------------------------------------------------------------------------


def append_message(
    session: WritableSession,
    folder: str,
    raw: bytes,
    *,
    flags: Iterable[str] = (),
    internal_date: datetime | None = None,
) -> AppendResult:
    """Add a message to a server folder, for the outbox (#18), drafts (#20) and restore (#31).

    The bytes go to the server as they are, so what it holds is what the caller passed.

    Args:
        session: A writable session on the account's server.
        folder: The folder to add it to.
        raw: The message's bytes, with CRLF line endings.
        flags: The flags to give it.
        internal_date: The INTERNALDATE to give it, which must have a time zone.

    Returns:
        The new UID, under UIDPLUS.

    Raises:
        ValueError: If the bytes or the date can't be sent.
        WriteRefused: If the server refused the append.
    """
    try:
        return session.append(folder, raw, flags=flags, internal_date=internal_date)
    except ImapError as error:
        raise WriteRefused(f"the server refused to add the message to {folder}: {error}") from None


# --- Undo ---------------------------------------------------------------------------------------


def undo(
    session: WritableSession,
    cache: sqlite3.Connection,
    step: Undoable,
    *,
    vault: Vault | None = None,
    vault_db: sqlite3.Connection | None = None,
    now: datetime | None = None,
) -> str:
    """Reverse one write: the newest on the stack.

    Each reversal opens its folder read-write and checks that its UIDVALIDITY is the one the
    write saw: a folder the server renumbered since is refused, because the UID would name
    another message.

    Args:
        session: A writable session on the account's server.
        cache: The header cache.
        step: What to reverse, from :meth:`UndoStack.pop`.
        vault: The vault, to rename files a flag change renamed; None renames none.
        vault_db: ``vault.db``, with the caller holding the vault's lock.
        now: When it was undone; the current time when None.

    Returns:
        What it did, for a note.

    Raises:
        WriteRefused: If it can't be undone, a label or a flag one of its stores would send
            can't be sent at all (:func:`_sendable`), which is found before anything is sent,
            or the server refused. Each reversal is all or nothing; a later one that fails
            leaves the ones before it done, and says so.
    """
    if not step.undoable:
        raise WriteRefused(step.why_not or "there is nothing to undo.")
    # Every value of every message's stores, checked before anything is sent: one no session
    # can send refuses the whole undo, rather than once the messages before it are put back
    # (#232). A label move's undo always passes, since the move's own stores were checked so.
    _sendable(
        (labels, value)
        for reversal in step.reversals
        for labels, values in (
            (True, reversal.add_labels),
            (False, reversal.add_flags),
            (True, reversal.remove_labels),
            (False, reversal.remove_flags),
        )
        for value in sorted(values)
    )
    done = 0
    for reversal in step.reversals:
        try:
            _reverse(session, cache, reversal, vault, vault_db, now or _now())
        except WriteRefused as error:
            if done:
                raise WriteRefused(f"{error} {done:,} of them were put back.") from None
            raise
        done += 1
    return f"{step.undo_words}."


def _reverse(
    session: WritableSession,
    cache: sqlite3.Connection,
    reversal: Reversal,
    vault: Vault | None,
    vault_db: sqlite3.Connection | None,
    now: datetime,
) -> None:
    """Apply one reversal.

    Args:
        session: The session.
        cache: The header cache.
        reversal: What to do.
        vault: The vault, or None.
        vault_db: ``vault.db``, or None.
        now: When it was undone.

    Raises:
        WriteRefused: If putting the mail back would move it out of Gmail's All Mail into a
            view (:func:`_into_a_view`), the folder was renumbered, the server refused, it took
            the move back and moved nothing, as it answers once the message it names is gone,
            or, under CONDSTORE, neither a Gmail label move's undo stores nor the fetch after
            them show it put back, or a flag change's undo shows no change to it, or the fetch
            that shows it failed.
    """
    if reversal.move_to is not None and _into_a_view(session, cache, reversal):
        raise WriteRefused(
            f"putting it back would move it out of {reversal.folder} into {reversal.move_to}, "
            "which mail-archive never does on Gmail; nothing was changed."
        )
    opened = _open(session, reversal.folder, reversal.uidvalidity)
    moved_to: tuple[int, int] | None = None
    one = (reversal.uid,)
    stores: list[_LabelStore] = []
    try:
        # What goes on goes on first, so a label move's mail is never in neither view on its
        # way back, as on its way (:func:`_relabel`).
        for labels, values, add in (
            (True, reversal.add_labels, True),
            (False, reversal.add_flags, True),
            (True, reversal.remove_labels, False),
            (False, reversal.remove_flags, False),
        ):
            if values:
                store = session.store_labels if labels else session.store_flags
                reply = store(one, values, add=add)
                stores.append(
                    _LabelStore(
                        labels,
                        values,
                        add,
                        frozenset(one),
                        frozenset(one),
                        frozenset(reply.modseqs),
                    )
                )
        if reversal.move_to is not None:
            moved_to = _put_back(session, reversal.uid, reversal.move_to)
    except ImapError as error:
        raise WriteRefused(f"the server refused to put it back: {error}") from None
    named = {uid for store in stores for uid in store.named}
    owed = "CONDSTORE" in session.capabilities()
    shown: dict[int, frozenset[str]] = {}
    relabeled = _Relabeled()
    if reversal.relabeled:
        # A label move's undo is read as the move was (:func:`_move_by_label`): by its stores'
        # replies, or else by a fetch that shows it put back since the undo's own SELECT (#311).
        unnamed = [uid for uid in one if uid not in named]
        try:
            if owed:
                relabeled = _relabeled_since(session, unnamed, stores, before=opened.highest_modseq)
        except ImapError as error:
            raise WriteRefused(_UNCHECKED.format(error=error)) from None
        confirmed = _confirmed(named | relabeled.moved.keys(), owed=owed)
        if confirmed is not None and reversal.uid not in confirmed:
            raise WriteRefused(_CHANGED_NOT_PUT_BACK if relabeled.changed else _NOT_PUT_BACK)
    elif reversal.add_flags or reversal.remove_flags:
        # A flag change's undo is read as the change was (:func:`change_flags`): by its store's
        # MODSEQ, or else by a fetch that shows it changed since the undo's own SELECT (#203).
        unnamed = [uid for uid in one if uid not in named]
        try:
            shown = (
                _changed_since(
                    session,
                    unnamed,
                    reversal.add_flags,
                    reversal.remove_flags,
                    before=opened.highest_modseq,
                )
                if owed
                else {}
            )
        except ImapError as error:
            raise WriteRefused(_UNCHECKED.format(error=error)) from None
        confirmed = _confirmed(named | shown.keys(), owed=owed)
        if confirmed is not None and reversal.uid not in confirmed:
            raise WriteRefused(_FLAGS_NOT_PUT_BACK)
    _undo_records(
        cache,
        reversal,
        vault,
        vault_db,
        now,
        moved_to=moved_to,
        shown=shown.get(reversal.uid),
        labels=relabeled.moved.get(reversal.uid),
    )


def _into_a_view(session: WritableSession, cache: sqlite3.Connection, reversal: Reversal) -> bool:
    """Say whether putting mail back would move it out of Gmail's All Mail into a view (#233).

    No write sends that move: what Gmail does with one is unobserved, and were it to take the
    mail out of All Mail as a delete, it would delete mail without ``#``'s question or its
    record (D9, invariant 1). :func:`move_messages` never makes one, since a move out of All
    Mail into a view only labels the mail, but an undo could. A row in a view's own folder,
    which a move out of Trash or Spam writes there and the next sync drops
    (:func:`_list_at_destination`), can be moved to All Mail, a real move out of the view's
    folder, and putting that back would be one. The folders are told apart as the header
    cache lists them; one it doesn't list counts as a view.

    Args:
        session: The session.
        cache: The header cache.
        reversal: A reversal that moves mail back.

    Returns:
        Whether it would.
    """
    if "X-GM-EXT-1" not in session.capabilities():
        return False
    uses = dict(
        cache.execute(
            "SELECT name, special_use FROM folders WHERE account = ? AND name IN (?, ?)",
            (reversal.account, reversal.folder, reversal.move_to),
        ).fetchall()
    )
    into = uses.get(reversal.move_to)
    return uses.get(reversal.folder) == _ALL_MAIL and into not in GMAIL_LOCATIONS


#: Why the undo of a Gmail label move didn't happen: under CONDSTORE none of its stores reported
#: a mod-sequence for the message, nor did the fetch after them with it put back
#: (:func:`_relabeled_since`, #311), so it is gone, or another client has put its labels back
#: already. Either way nothing changed, so the row is left as the move left it.
_NOT_PUT_BACK = (
    "the server changed nothing: its CONDSTORE reported no new mod-sequence for it, so this "
    "message is gone, or another client has put it back already; sync to see where it is."
)

#: Why the undo of a Gmail label move didn't happen when the fetch after its stores shows the
#: message changed since the undo's ``SELECT``, but not as put back (:func:`_relabeled_since`):
#: another client changed it meanwhile. The row is left as the move left it.
_CHANGED_NOT_PUT_BACK = (
    "the server shows it changed since the undo began, but not as put back: another client "
    "may have changed it meanwhile; sync to see where it is."
)

#: Why the undo of a flag change didn't happen: under CONDSTORE neither its store's reply nor
#: the fetch after it shows the message changed (:func:`_changed_since`), so it is gone, or
#: another client has put its flags back already. Either way the row and the vault file's name
#: are left as the change left them (#203).
_FLAGS_NOT_PUT_BACK = (
    "the server shows no change to it: it is gone, or another client has put its flags back "
    "already; sync to see how it is."
)


def _put_back(session: WritableSession, uid: int, move_to: str) -> tuple[int, int] | None:
    """Move one message back where it was, and check that the server really did it.

    A ``UID MOVE`` naming no existing message is a tagged ``OK`` with no ``COPYUID`` (RFC 3501
    §6.4.8, RFC 6851), so the reply alone can't tell "put back" from "there was nothing left to
    put back": the Trash the delete moved it to may have been emptied in webmail since. Undoing
    on that answer would tell the user the mail is back, put the row in the list under a UID
    that names nothing, and mark the one record of the delete undone. So an unconfirmed move
    back is a refusal, and :func:`_undo_records` is never reached for it.

    Args:
        session: The session, with the folder the message is in open for writing.
        uid: Its UID there.
        move_to: The folder to move it back to.

    Returns:
        The UIDVALIDITY and UID the message got where it went back to, or None when the server
        named none and never owed one (no UIDPLUS).

    Raises:
        WriteRefused: If the server moved nothing.
    """
    result = session.move([uid], move_to)
    named = result.copied.uids if result.copied is not None else {}
    confirmed = _confirmed(named, owed="UIDPLUS" in session.capabilities())
    if confirmed is not None and uid not in confirmed:
        raise WriteRefused(
            "the server moved nothing: it has no message under that UID where the mail was "
            "put, so nothing was put back and the record stands; sync to see where it is."
        )
    if result.copied is None:
        return None
    return result.copied.uidvalidity, result.copied.uids[uid]


def _undo_records(
    cache: sqlite3.Connection,
    reversal: Reversal,
    vault: Vault | None,
    vault_db: sqlite3.Connection | None,
    now: datetime,
    *,
    moved_to: tuple[int, int] | None = None,
    shown: frozenset[str] | None = None,
    labels: frozenset[str] | None = None,
) -> None:
    """Bring the cache, the vault's names and the deleted-mail bin back in step after an undo.

    The flags go into the cache as a flag change writes them, so the list shows the undo at
    once, and the vault file is renamed to the flags that are now the server's. A Gmail label
    move's undo writes the row's labels back instead, and leaves a flag to the next sync, as
    the move did (:func:`_move_by_label`): the labels a fetch after its stores showed, where
    one confirmed it, else the row's with the reversal made.

    Args:
        cache: The header cache.
        reversal: What was undone.
        vault: The vault, or None.
        vault_db: ``vault.db``, or None.
        now: When it was undone.
        moved_to: The UIDVALIDITY and UID the message got where it went back to, from the
            undo's own ``COPYUID``; None when it wasn't moved, or the server named none.
        shown: The message's flags as a fetch after the undo's store showed them
            (:func:`_changed_since`), which are written as they are; None to write the cache's
            flags with the reversal made.
        labels: For a Gmail label move's undo, the message's labels as a fetch after its
            stores showed them (:func:`_relabeled_since`), which are written as they are; None
            to write the row's labels with the reversal made.
    """
    if reversal.relabeled:
        flags = None
    elif shown is not None:
        flags = shown
    else:
        flags = _undo_flags(cache, reversal)
    if reversal.cache_row is not None:
        with transaction(cache):
            if flags is not None:
                cache.execute(
                    "UPDATE server_messages SET flags = ? WHERE id = ?",
                    (_flags_json(flags), reversal.cache_row),
                )
            if reversal.relabeled and labels is not None:
                _set_labels(cache, reversal.cache_row, labels)
            elif reversal.relabeled:
                _change_labels(
                    cache,
                    reversal.cache_row,
                    add=reversal.add_labels,
                    remove=reversal.remove_labels,
                )
            _list_again(cache, reversal, moved_to)
    if vault is None or vault_db is None:
        return
    if reversal.vault_row is not None and flags is not None:
        try:
            rename_for_flags(vault, vault_db, reversal.vault_row, flags)
        except (VaultError, OSError, sqlite3.Error) as error:
            logger.warning("couldn't rename a vault file after an undo: %s", error)
    if reversal.deleted_row is not None:
        with transaction(vault_db):
            vault_db.execute(
                "UPDATE deleted_mail SET undone_at = ? WHERE id = ? AND undone_at IS NULL",
                (int(now.timestamp()), reversal.deleted_row),
            )


def _list_again(
    cache: sqlite3.Connection, reversal: Reversal, moved_to: tuple[int, int] | None
) -> None:
    """Put an undone message's row back in its folder's list, in the caller's transaction.

    A move gives the message a new UID where it goes, so the row's old UID names nothing once
    it is put back: listing it under that UID would aim the next write on that row at a retired
    UID. The undo's own ``COPYUID`` has the new one, so the row takes it along with its folder's
    UIDVALIDITY. Without one, as from a server that no longer offers UIDPLUS, the row is left
    out of the list for the next sync to find, rather than listed under a UID that names
    nothing. The message then has no present row, so the account is marked dirty, as the move
    marked it (:func:`_mark_written`, #265): until a sweep that began after the undo finds it,
    its vault copy reads "server copy unknown", never only copy (D9, invariant 3). A Gmail
    label change moves nothing, so the UID it keeps is still its own.

    The row the move wrote where the mail went (:func:`_list_at_destination`) is taken out of
    that folder's list in the same step, since the mail isn't there any more.

    Args:
        cache: The header cache.
        reversal: What was undone.
        moved_to: The UIDVALIDITY and UID it got where it went back to, or None.
    """
    if not reversal.present_again or reversal.cache_row is None:
        return
    if reversal.move_to is None:
        cache.execute("UPDATE server_messages SET present = 1 WHERE id = ?", (reversal.cache_row,))
        return
    cache.execute(
        """UPDATE server_messages SET present = 0
        WHERE folder_id = (SELECT id FROM folders WHERE account = ? AND name = ?)
            AND uidvalidity = ? AND uid = ?""",
        (reversal.account, reversal.folder, reversal.uidvalidity, reversal.uid),
    )
    if moved_to is None:
        _mark_written(cache, reversal.account)
        return
    uidvalidity, uid = moved_to
    try:
        cache.execute(
            "UPDATE server_messages SET present = 1, uidvalidity = ?, uid = ? WHERE id = ?",
            (uidvalidity, uid, reversal.cache_row),
        )
    except sqlite3.IntegrityError:
        # The cache already lists a row under that UID, so it, not this one, is the message's.
        logger.warning("a row for the UID an undo gave back is there already; leaving both")


def _undo_flags(cache: sqlite3.Connection, reversal: Reversal) -> frozenset[str] | None:
    """The flags a message has once a reversal has put them back.

    Args:
        cache: The header cache.
        reversal: What was undone.

    Returns:
        The cache's flags for the row, with the reversal's change applied; None when the
        reversal changed no flags, or the cache no longer has the row.
    """
    if reversal.cache_row is None or not (reversal.add_flags or reversal.remove_flags):
        return None
    found = cache.execute(
        "SELECT flags FROM server_messages WHERE id = ?", (reversal.cache_row,)
    ).fetchone()
    if found is None:
        return None
    return (_flags(found[0]) | reversal.add_flags) - reversal.remove_flags


# --- Shared checks ------------------------------------------------------------------------------


def _one_folder(copies: Sequence[ServerCopy]) -> tuple[str, tuple[int, ...]]:
    """Check that some messages are all of one account, folder and UIDVALIDITY.

    Args:
        copies: The messages.

    Returns:
        Their folder, and their UIDs, ascending without repeats.

    Raises:
        ValueError: If there are none, or they aren't all of one folder.
    """
    if not copies:
        raise ValueError("a write needs at least one message")
    first = copies[0]
    for copy in copies:
        if (copy.account, copy.folder, copy.uidvalidity) != (
            first.account,
            first.folder,
            first.uidvalidity,
        ):
            raise ValueError("a write works on one account's folder, under one UIDVALIDITY")
    return first.folder, tuple(sorted({copy.uid for copy in copies}))


def _sendable(values: Iterable[tuple[bool, str]]) -> None:
    """Refuse a Gmail label move, or an undo, any of whose stores holds a value no session can
    send, before it sends anything (#232).

    Each value is checked as the session checks it, a label by
    :func:`~mail_archive.core.imap.check_label` and a flag by
    :func:`~mail_archive.core.imap.check_flag`, and each only once, however many messages'
    stores hold it. Checked only by the session, as each store goes out, a value of a later
    store is refused once an earlier store has gone: a move out of a label that can't be sent
    added the target's label, then stopped on a ``ValueError`` no caller expected, leaving the
    mail in both views with nothing to undo.

    Args:
        values: What the stores will send, in order: for each value, whether it is a label
            rather than a flag, and the value.

    Raises:
        WriteRefused: If one of them can't be sent. Nothing was sent.
    """
    for labels, value in dict.fromkeys(values):
        try:
            if labels:
                check_label(value)
            else:
                check_flag(value)
        except ValueError:
            raise WriteRefused(_unsendable(value, labels=labels)) from None


def _unsendable(value: str, *, labels: bool) -> str:
    """Say why a write didn't happen: a label or a flag it would store can't be sent (#232).

    Args:
        value: The label or the flag. Untrusted text (D20): the name of a server's folder.
        labels: Whether it is a label rather than a flag.

    Returns:
        The words, for a note.
    """
    if not labels:
        return f"the flag {value} can't be sent to the server, so nothing was changed."
    if not value:
        return "a label with no name can't be sent to the server, so nothing was changed."
    return (
        f"the label {value} can't be sent to the server, since a label's name can't hold a "
        "control character, a line break or invalid Unicode; nothing was changed."
    )


def _one_change(add: Iterable[str], remove: Iterable[str]) -> tuple[frozenset[str], frozenset[str]]:
    """Check a flag change.

    Args:
        add: The flags to add.
        remove: The flags to take away.

    Returns:
        Them, normalized.

    Raises:
        ValueError: If both are empty, or a flag is in both.
    """
    added, removed = normalize_flags(add), normalize_flags(remove)
    if not added and not removed:
        raise ValueError("a flag change adds or takes away at least one flag")
    if shared := added & removed:
        raise ValueError(f"a flag change can't both add and take away {', '.join(sorted(shared))}")
    return added, removed


def _open(session: WritableSession, folder: str, uidvalidity: int) -> SelectInfo:
    """Open a folder read-write, and refuse to write once the server has renumbered it.

    Args:
        session: The session.
        folder: The folder.
        uidvalidity: The UIDVALIDITY the caller's UIDs belong to.

    Returns:
        What the server said about the folder as it opened it, its HIGHESTMODSEQ included.

    Raises:
        WriteRefused: If the folder can't be opened read-write, or its UIDVALIDITY has
            changed. Nothing is written.
    """
    try:
        info = session.select(folder)
    except ImapCommandError as error:
        raise WriteRefused(f"the server wouldn't open {folder} for writing: {error}") from None
    except ImapError as error:
        raise WriteRefused(f"the server can't be reached: {error}") from None
    if info.uidvalidity != uidvalidity:
        raise WriteRefused(
            f"the server renumbered {folder} since this mail was listed, so its UIDs may name "
            "other messages now; sync, then try again."
        )
    return info
