"""What removing a message from the vault takes, and what to say before it does (#33).

"Remove from vault" moves a message's vault files to the vault bin
(:mod:`mail_archive.core.bin`). Before it asks, the TUI reads a :class:`RemovalPlan` here, on its
data thread: the files that hold the message, the folders each holds it for, and whether the
vault's copy is, or may be, the last copy anywhere, which takes a second confirmation.

**Which files.** For a vault row, its own file. For a server row, every vault file that counts as
its message's copy, as :mod:`mail_archive.core.state` matches them: by identity, by provenance,
by the archive journal, or by Message-ID and size. Once they are gone, the row reads server only.

**The folders a file holds.** An account's vault holds one file for the same bytes (D2, "Copies
with the same bytes"): the folder it was archived from, and the folders whose messages the
journal links to it, as when another client copied archived mail to another folder. Removing the
file removes it for all of them, and the confirmation says how many.

**The last copy** (:class:`Loss`), by the files' states, as the list shows them:

- only copy (⊘): the account's last complete sweep found the message in no folder;
- server copy unknown: it isn't known whether the server has it, as before a complete sweep;
- a retired account's (D7, #92): its states are as its last sync left them, and its server
  isn't checked any more, so a server copy it shows may be gone; it counts as unknown, never
  as a server copy;
- server copy in Trash still counts as on the server (D9, invariant 3), which the confirmation
  says the server may empty.

Another file of the account with the same bytes, as a vault from before #90 may hold, keeps the
message, so then no copy is the last.

Nothing here imports Textual or writes: it reads the header cache with ``vault.db`` attached
(:func:`~mail_archive.core.state.attach_vault`). Folder names are untrusted text (D20).

Typical usage example:

    with attach_vault(cache, vault):
        plan = plan_removal(cache, VAULT, row_id)
    if plan is not None and plan.asks_twice:
        ...  # say it is, or may be, the last copy, and ask again
"""

import json
import sqlite3
from dataclasses import dataclass
from enum import IntEnum

from mail_archive.core.db import read_transaction
from mail_archive.core.listing import SERVER, VAULT
from mail_archive.core.state import VAULT_SCHEMA, Detail, Place, vault_row_states
from mail_archive.core.vault import MAILDIR

#: The vault files that count as a server row's copy, as state counts them
#: (``state._server_copy_in_vault``), each way through an index of its own.
_COPIES = f"""
SELECT v.id FROM {VAULT_SCHEMA}.messages v
WHERE :identity IS NOT NULL AND v.account = :account AND v.identity = :identity
    AND v.missing_since IS NULL
UNION
SELECT v.id FROM {VAULT_SCHEMA}.folders vf JOIN {VAULT_SCHEMA}.messages v
    ON v.folder_id = vf.id AND v.uidvalidity = :uidvalidity AND v.uid = :uid
WHERE vf.account = :account AND vf.name = :folder AND v.missing_since IS NULL
UNION
SELECT v.id FROM {VAULT_SCHEMA}.job_items i
    JOIN {VAULT_SCHEMA}.jobs j ON j.id = i.job_id
    JOIN {VAULT_SCHEMA}.messages v ON v.id = i.message
WHERE i.folder = :folder AND i.uidvalidity = :uidvalidity AND i.uid = :uid AND i.state = 'done'
    AND j.account = :account AND v.missing_since IS NULL
UNION
SELECT v.id FROM {VAULT_SCHEMA}.messages v
WHERE :message_id IS NOT NULL AND v.account = :account AND v.message_id = :message_id
    AND v.identity IS NULL AND v.size = :size AND v.missing_since IS NULL
"""  # noqa: S608 - built from constants


class Loss(IntEnum):
    """What removing a message's vault files may lose, least first."""

    #: A server copy stands, as of the last sync.
    NONE = 0
    #: Its account is retired: the server copy its last sync saw may be gone.
    RETIRED = 1
    #: Whether the server has it isn't known.
    UNKNOWN = 2
    #: The last complete sweep found it on no folder of the server: only copy.
    LAST = 3


@dataclass(frozen=True, slots=True)
class VaultFile:
    """One vault file a removal takes.

    Attributes:
        row: Its row in ``vault.db``'s ``messages``.
        path: Where it is, relative to the vault. Untrusted text (D20).
        sha256: The sha256 that row records.
        folders: The server folders it holds the message for: the one it was archived from,
            then those the journal links to it, by name. Untrusted text.
    """

    row: int
    path: str
    sha256: str
    folders: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RemovalPlan:
    """What removing a message from the vault would take, and lose.

    Attributes:
        account: The message's account.
        files: The vault files that hold it; none when it isn't in the vault.
        loss: Whether it is, or may be, the last copy.
        in_trash: Whether its only server copies are in the server's Trash.
        kept: Whether another file of the account holds the same bytes, which keeps the
            message in the vault.
    """

    account: str
    files: tuple[VaultFile, ...]
    loss: Loss = Loss.NONE
    in_trash: bool = False
    kept: bool = False

    @property
    def folders(self) -> tuple[str, ...]:
        """Every folder the files hold the message for, each once, in their order."""
        return tuple(dict.fromkeys(name for file in self.files for name in file.folders))

    @property
    def asks_twice(self) -> bool:
        """Whether removing it takes a second confirmation: it is, or may be, the last copy."""
        return self.loss is not Loss.NONE and not self.kept


def plan_removal(cache: sqlite3.Connection, kind: int, row_id: int) -> RemovalPlan | None:
    """Work out what removing a row's message from the vault would take.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        kind: :data:`~mail_archive.core.listing.SERVER` or
            :data:`~mail_archive.core.listing.VAULT`.
        row_id: The row.

    Returns:
        The plan, or None when the row is gone.

    Raises:
        ValueError: If ``kind`` is neither.
    """
    with read_transaction(cache):
        if kind == SERVER:
            found = cache.execute(
                "SELECT s.account, f.name, s.uidvalidity, s.uid, s.identity, s.message_id, "
                "s.size FROM server_messages s JOIN folders f ON f.id = s.folder_id "
                "WHERE s.id = ?",
                (row_id,),
            ).fetchone()
            if found is None:
                return None
            names = ("account", "folder", "uidvalidity", "uid", "identity", "message_id", "size")
            account = found[0]
            found_by = dict(zip(names, found, strict=True))
            rows = sorted(row for (row,) in cache.execute(_COPIES, found_by))
        elif kind == VAULT:
            found = cache.execute(
                f"SELECT account, missing_since IS NULL FROM {VAULT_SCHEMA}.messages "  # noqa: S608
                "WHERE id = ?",
                (row_id,),
            ).fetchone()
            if found is None:
                return None
            account = found[0]
            rows = [row_id] if found[1] else []
        else:
            raise ValueError(f"a row is SERVER or VAULT, not {kind!r}")
        files = tuple(_file(cache, row) for row in rows)
        if not files:
            return RemovalPlan(account, ())
        retired = (
            cache.execute(
                f"SELECT 1 FROM {VAULT_SCHEMA}.retired_accounts WHERE account = ?",  # noqa: S608
                (account,),
            ).fetchone()
            is not None
        )
        states = vault_row_states(cache, rows).values()
        loss = min((_loss(state.place, state.detail) for state in states), default=Loss.UNKNOWN)
        if retired and loss is not Loss.LAST:
            loss = Loss.RETIRED
        in_trash = any(state.detail is Detail.SERVER_COPY_IN_TRASH for state in states)
        kept = (
            cache.execute(
                f"SELECT 1 FROM {VAULT_SCHEMA}.messages "  # noqa: S608 - a constant
                "WHERE account = ? AND sha256 IN (SELECT value FROM json_each(?)) "
                "AND missing_since IS NULL AND id NOT IN (SELECT value FROM json_each(?))",
                (account, json.dumps([file.sha256 for file in files]), json.dumps(rows)),
            ).fetchone()
            is not None
        )
    return RemovalPlan(account, files, loss, in_trash and loss is Loss.NONE, kept)


def _loss(place: Place, detail: Detail) -> Loss:
    """What a vault file's state says removing it may lose."""
    if place is Place.ONLY_COPY:
        return Loss.LAST
    if detail is Detail.SERVER_COPY_UNKNOWN:
        return Loss.UNKNOWN
    return Loss.NONE


def _file(cache: sqlite3.Connection, row: int) -> VaultFile:
    """Read a vault file's path, its sha256, and the folders it holds the message for."""
    account, path, file_name, sha256, name, segments, uidvalidity, uid = cache.execute(
        f"""SELECT v.account, vf.path, v.file_name, v.sha256, vf.name, vf.segments,
            v.uidvalidity, v.uid
        FROM {VAULT_SCHEMA}.messages v JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id
        WHERE v.id = ?""",  # noqa: S608 - built from constants
        (row,),
    ).fetchone()
    own = name if name is not None else "/".join(json.loads(segments))
    linked = [
        folder
        for (folder,) in cache.execute(
            f"SELECT DISTINCT folder FROM {VAULT_SCHEMA}.job_items "  # noqa: S608 - a constant
            "WHERE message = ? AND state = 'done' "
            "AND NOT (folder IS ? AND uidvalidity IS ? AND uid IS ?) ORDER BY folder",
            (row, name, uidvalidity, uid),
        )
    ]
    folders = tuple(dict.fromkeys((own, *linked)))
    return VaultFile(row, f"{MAILDIR}/{account}/{path}/cur/{file_name}", sha256, folders)
