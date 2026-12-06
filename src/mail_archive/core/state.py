"""Per-message state: where each message lives, as the header cache and ``vault.db`` tell it.

Every message shows one of three places, and maybe a fourth mark beside it (docs/PLAN.md §5.4,
decisions D9 and D10):

- **Server only** (☁): on the server at its folder's last sync, with no vault copy.
- **In your vault** (▣): a verified vault copy exists, and the server has the message too. Two
  details qualify it:
  - *server copy in Trash*: the only copies the server has are in its Trash, which still counts
    as on the server (D9, invariant 3) until Trash is emptied;
  - *server copy unknown*: the vault has it, and the cache can't tell whether the server does,
    as before the account's first complete sweep. Unknown is never absent.
- **Only copy** (⊘): a vault copy exists, and the last **complete** sweep of the account found
  the message in no folder, Trash included.
- **On backup drive** (•): independent of the other three; the backup mirror (#16) has verified
  a copy. For now it is only ``vault.db``'s ``backed_up_at`` column, which #16 sets.

**The rule** is :func:`message_state`, a pure function of :class:`Evidence`: what the cache and
the vault say about one message. :func:`evidence_from_copies` builds that evidence from the
message's rows, and :func:`message_state` turns it into a :class:`MessageState`. Everything else
here gathers the same evidence with set-based SQL, for many rows at once, and passes it through
the same function, so the rule lives in one place.

**Matching a vault copy to the server's.** By identity (:mod:`mail_archive.core.identity`):
``X-GM-MSGID`` on Gmail, else the normalized Message-ID plus RFC822.SIZE. By provenance, too:
the vault row's folder, UIDVALIDITY and UID, which never mistakes one message for another. By
the archive journal: a job that found a message's bytes already in the vault, as after a
UIDVALIDITY change, links the UID it found them under to that copy, and so does
:func:`~mail_archive.core.links.link_by_bytes` after a sweep, for a copy nothing else matches
(#78). And a vault copy whose
identity isn't known, as one rebuild-index restored before its size was filled in, by its
Message-ID and the file's length, which stands in for the RFC822.SIZE it lacks. A row whose
file rebuild-index found missing is no copy.

**What "absent" needs.** A message is only copy only while the account reads as completely
swept (``accounts.last_complete_sweep`` set and ``dirty`` 0), and only when nothing says it may
still be there:

- a copy with an identity: a superseded row of it, from before a UIDVALIDITY change, counts as
  unknown, since the server may have it under a new UID that its identity doesn't match, as when
  the server reports another size after the reset. That doubt yields to ``server_gone_at``:
  when an earlier complete sweep found the message on no folder, which
  :func:`record_server_gone` records, a later renumbering can't have brought it back, so it
  stays only copy. The sweep that clears ``server_gone_at`` is one that finds it again.
- a copy off Gmail, where an identity holds a size, can't be traced once it leaves the UID it
  was archived from, unless its identity finds it: another client may have moved it to another
  folder, or the server renumbered its folder, and a server may report another size for what
  it renumbered. So it is unknown while the server has a message that could be it: one with its
  bytes; one with its Message-ID, of any size; or, for a copy without a Message-ID, one without
  one, of its size, or of any size if it came out of a renumbering (``renumbered``), or of any
  size at all when the copy's size isn't known, or its folder has been renumbered since, has no
  UID, or no server folder has confirmed it, or when a folder that held a message without a
  Message-ID of its size has been renumbered since, as after another client moved it there.
  Only the bytes can tell such messages apart, so nothing else resolves that doubt,
  ``server_gone_at`` included: :func:`~mail_archive.core.links.link_by_bytes` fetches them
  after a sweep, journals each that holds the copy's bytes, and keeps the sha256 of the rest,
  which then no longer count (#78).

**Staleness.** States are as of the last sync: a folder's present rows as of its own last sync,
and "only copy" as of the account's last complete sweep (:class:`Sweep`).

**Connections.** The SQL here reads the header cache's connection with ``vault.db`` attached as
the schema ``vault`` (:func:`attach_vault`), so one statement can join the two; what takes more
than one statement reads one snapshot of both
(:func:`~mail_archive.core.db.read_transaction`). Writing ``vault.db`` goes through its own
connection, which keeps the vault's durability settings (:func:`record_server_gone`).

Typical usage example:

    with attach_vault(cache, vault):
        for counts in folder_counts(cache, "work"):
            print(f"{counts.folder}: in your vault {counts.in_vault}/{counts.messages}")
"""

import json
import sqlite3
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from mail_archive.core.db import VAULT, connect, read_transaction, transaction
from mail_archive.core.vault import DB_FILE, Vault

#: The schema name ``vault.db`` is attached under, in the header cache's connection.
VAULT_SCHEMA = "vault"

#: The SPECIAL-USE attribute of the server's Trash.
TRASH = "\\Trash"

#: The page caches :func:`attach_vault` gives the connection that reads both databases, in KiB:
#: SQLite's default, 2 MiB, is far smaller than the tables that a search or a folder's counts
#: read, so pages would be read again within one statement.
CACHE_PAGES_KIB = 64 * 1024
VAULT_PAGES_KIB = 16 * 1024


class Place(StrEnum):
    """Where a message lives: one of the three per-message states (D10).

    The values are the words the query syntax uses, as in ``state:only``.
    """

    SERVER_ONLY = "server"
    IN_VAULT = "vault"
    ONLY_COPY = "only"


class Detail(StrEnum):
    """What qualifies "in your vault", in the words a row shows (D10)."""

    NONE = ""
    #: The server's only copies are in its Trash, which still counts as on the server (D9).
    SERVER_COPY_IN_TRASH = "server copy in Trash"
    #: The cache can't tell whether the server has the message: unknown, never absent (D9).
    SERVER_COPY_UNKNOWN = "server copy unknown"


#: The glyph for each place (docs/PLAN.md §5.4).
GLYPHS = {Place.SERVER_ONLY: "☁", Place.IN_VAULT: "▣", Place.ONLY_COPY: "⊘"}

#: The mark beside a message whose copy is on the backup drive.
BACKUP_GLYPH = "•"

#: Each place's name, as the legend shows it.
NAMES = {
    Place.SERVER_ONLY: "server only",
    Place.IN_VAULT: "in your vault",
    Place.ONLY_COPY: "only copy",
}


@dataclass(frozen=True, slots=True)
class MessageState:
    """Where one message lives.

    Attributes:
        place: Server only, in your vault, or only copy.
        detail: What qualifies "in your vault"; always NONE for the other two.
        backup: Whether the backup mirror has verified a copy (•).
    """

    place: Place
    detail: Detail = Detail.NONE
    backup: bool = False

    @property
    def glyph(self) -> str:
        """The place's glyph, with the backup mark after it when there is one."""
        return GLYPHS[self.place] + (BACKUP_GLYPH if self.backup else "")


@dataclass(frozen=True, slots=True)
class Evidence:
    """What the header cache and ``vault.db`` say about one message.

    Attributes:
        on_server: A present copy on the server, outside its Trash.
        in_trash: A present copy in the server's Trash.
        in_vault: A vault copy whose file is there.
        backed_up: One of those vault copies is verified on the backup drive.
        superseded: It has an identity, and the cache has a copy of it from before its folder's
            UIDVALIDITY changed, which it hasn't found again: the server may have it under a new
            UID that its identity doesn't match. An earlier sweep's record of it gone resolves
            this.
        untraceable: Off Gmail, nothing matches it, and the server has a present message that
            could be it, which only the bytes could tell apart and haven't yet: one with its
            bytes, one with its Message-ID, or, without one, one like it. Only the bytes
            resolve this (#78).
        swept: The account's last complete sweep stands: nothing has marked mail gone since
            (:attr:`Sweep.dirty`).
        recorded_gone: ``vault.db`` records that an earlier complete sweep found the message on
            no folder (``server_gone_at``), which no sweep has found it on since.
    """

    on_server: bool = False
    in_trash: bool = False
    in_vault: bool = False
    backed_up: bool = False
    superseded: bool = False
    untraceable: bool = False
    swept: bool = False
    recorded_gone: bool = False


def message_state(evidence: Evidence) -> MessageState | None:
    """Work out where a message lives: the rule of docs/PLAN.md §5.4.

    Args:
        evidence: What the cache and the vault say about it.

    Returns:
        Its state; or None when it is neither on the server nor in the vault, as for mail
        removed from the server before it was archived.
    """
    backup = evidence.in_vault and evidence.backed_up
    if evidence.on_server or evidence.in_trash:
        if not evidence.in_vault:
            return MessageState(Place.SERVER_ONLY)
        trash_only = not evidence.on_server
        detail = Detail.SERVER_COPY_IN_TRASH if trash_only else Detail.NONE
        return MessageState(Place.IN_VAULT, detail, backup)
    if not evidence.in_vault:
        return None
    absent = (
        evidence.swept
        and not evidence.untraceable
        and (evidence.recorded_gone or not evidence.superseded)
    )
    if absent:
        return MessageState(Place.ONLY_COPY, backup=backup)
    return MessageState(Place.IN_VAULT, Detail.SERVER_COPY_UNKNOWN, backup)


@dataclass(frozen=True, slots=True)
class ServerCopy:
    """One header cache row of a message: a copy on the server, or one it had.

    Attributes:
        present: Whether the last sync of its folder found it there.
        superseded: Whether its folder's UIDVALIDITY changed since, with no copy found again.
        in_trash: Whether its folder is the server's Trash.
    """

    present: bool
    superseded: bool = False
    in_trash: bool = False


@dataclass(frozen=True, slots=True)
class VaultCopy:
    """One ``vault.db`` row of a message.

    Attributes:
        missing: Whether rebuild-index found its file gone, which makes it no copy.
        backed_up: Whether the backup mirror has verified it.
    """

    missing: bool = False
    backed_up: bool = False


def evidence_from_copies(
    server: Iterable[ServerCopy],
    vault: Iterable[VaultCopy],
    *,
    swept: bool,
    identified: bool = True,
    untraceable: bool = False,
    recorded_gone: bool = False,
) -> Evidence:
    """Sum up a message's rows as evidence for :func:`message_state`.

    Args:
        server: Its header cache rows, in any folder of its account.
        vault: Its ``vault.db`` rows.
        swept: Whether the account's last complete sweep stands.
        identified: Whether it has an identity. A superseded row counts as a doubt only for a
            message that has one; without one, the doubt is ``untraceable``.
        untraceable: Whether, off Gmail, the server has a present message that could be it,
            which only the bytes could tell apart.
        recorded_gone: Whether ``vault.db`` records an earlier complete sweep finding it on no
            folder.

    Returns:
        The evidence.
    """
    server = list(server)
    vault = [copy for copy in vault if not copy.missing]
    present = [copy for copy in server if copy.present and not copy.superseded]
    return Evidence(
        on_server=any(not copy.in_trash for copy in present),
        in_trash=any(copy.in_trash for copy in present),
        in_vault=bool(vault),
        backed_up=any(copy.backed_up for copy in vault),
        superseded=identified and any(copy.superseded for copy in server),
        untraceable=untraceable,
        swept=swept,
        recorded_gone=recorded_gone,
    )


# --- The same evidence, in SQL ------------------------------------------------------------------
#
# The header cache is the connection's main schema and vault.db is attached as "vault". Each
# fragment is a boolean expression, never NULL, over a server row "s" with its folder "f", or a
# vault row "v" with its folder "vf"; message_state() reads what they say. Each way of matching
# a vault copy to a server copy is tested both ways, so that whatever makes a vault copy "on
# the server" also makes that server row "in your vault", and a search shows the message once.


def _server_copy_ways(copy: str) -> tuple[str, str, str, str]:
    """Build the tests for a vault copy of a server row's message, one per way.

    A copy is found by identity, by provenance, by the archive journal, which links the UID a
    job found a message under to the copy that held its bytes, or, for a copy whose identity
    isn't known, by Message-ID and size: its identity, with the file's length standing in for
    the RFC822.SIZE it lacks.

    Args:
        copy: What the vault row ``v`` must also meet to count.

    Returns:
        A boolean SQL expression over ``s`` and ``f`` for each way: by identity, by
        provenance, by the journal, and by Message-ID.
    """
    by_identity = f"""(s.identity IS NOT NULL AND EXISTS (
        SELECT 1 FROM {VAULT_SCHEMA}.messages v
        WHERE v.account = s.account AND v.identity = s.identity AND {copy}
    ))"""  # noqa: S608 - built from constants
    by_provenance = f"""EXISTS (
        SELECT 1 FROM {VAULT_SCHEMA}.folders vf JOIN {VAULT_SCHEMA}.messages v
            ON v.folder_id = vf.id AND v.uidvalidity = s.uidvalidity AND v.uid = s.uid
        WHERE vf.account = s.account AND vf.name = f.name AND {copy}
    )"""  # noqa: S608 - built from constants
    by_journal = f"""EXISTS (
        SELECT 1 FROM {VAULT_SCHEMA}.job_items i
            JOIN {VAULT_SCHEMA}.jobs j ON j.id = i.job_id
            JOIN {VAULT_SCHEMA}.messages v ON v.id = i.message
        WHERE i.folder = f.name AND i.uidvalidity = s.uidvalidity AND i.uid = s.uid
            AND i.state = 'done' AND j.account = s.account AND {copy}
    )"""  # noqa: S608 - built from constants
    by_message_id = f"""(s.message_id IS NOT NULL AND EXISTS (
        SELECT 1 FROM {VAULT_SCHEMA}.messages v
        WHERE v.account = s.account AND v.message_id = s.message_id AND v.identity IS NULL
            AND v.size = s.size AND {copy}
    ))"""  # noqa: S608 - built from constants
    return by_identity, by_provenance, by_journal, by_message_id


def _server_copy_in_vault(copy: str) -> str:
    """Build the test for a vault copy of a server row's message: any of its ways
    (:func:`_server_copy_ways`), by identity first.

    Args:
        copy: What the vault row ``v`` must also meet to count.

    Returns:
        A boolean SQL expression over ``s`` and ``f``.
    """
    return "(" + " OR ".join(_server_copy_ways(copy)) + ")"


#: A vault copy of the server row's message, whose file is there.
SERVER_IN_VAULT = _server_copy_in_vault("v.missing_since IS NULL")

#: Whether the vault holds a copy, whose file is there, that only its Message-ID can match:
#: one without an identity, as rebuild-index restores before its size is filled in. Evaluated
#: once a statement, as :data:`ANY_BACKED_UP` is, so that while there is none, the Message-ID
#: way costs a server row no lookup.
_ANY_COPY_WITHOUT_IDENTITY = f"""EXISTS (
    SELECT 1 FROM {VAULT_SCHEMA}.messages v
    WHERE v.identity IS NULL AND v.message_id IS NOT NULL AND v.missing_since IS NULL
)"""  # noqa: S608 - a constant


#: A vault copy of the server row's message, whose file is there, found by identity alone, and
#: by provenance alone: two of :data:`SERVER_IN_VAULT`'s ways.
SERVER_IN_VAULT_BY_IDENTITY, SERVER_IN_VAULT_BY_PROVENANCE = _server_copy_ways(
    "v.missing_since IS NULL"
)[:2]


def _server_copy_in_vault_by(*, provenance_first: bool) -> str:
    """Build :data:`SERVER_IN_VAULT` in another order: identity and provenance, either first,
    then the journal, then Message-ID, tested only while :data:`_ANY_COPY_WITHOUT_IDENTITY`
    holds, which any copy that way finds makes true, so the guard changes no answer."""
    by_identity, by_provenance, by_journal, by_message_id = _server_copy_ways(
        "v.missing_since IS NULL"
    )
    by_message_id = f"({_ANY_COPY_WITHOUT_IDENTITY} AND {by_message_id})"
    first = [by_provenance, by_identity] if provenance_first else [by_identity, by_provenance]
    return "(" + " OR ".join([*first, by_journal, by_message_id]) + ")"


#: :data:`SERVER_IN_VAULT`, exactly, tested in the orders that cost a level of a folder's rows,
#: as Explorer counts one (#227), the fewest lookups, whichever finds more of its rows first.
#: SQLite stops at the first way that finds a copy, so a row in the vault costs the lookups up
#: to it, and a row without one all of them. Where a folder's rows were archived from it,
#: provenance finds them, by numbers, in a lookup that costs well under the identity's by text;
#: where they were archived from another folder, as mail moved after it was archived, provenance
#: finds none, and testing it first would cost each of them a lookup. Either way, a row without
#: a copy is spared the Message-ID way's lookup while no copy can be found that way.
SERVER_IN_VAULT_PROVENANCE_FIRST = _server_copy_in_vault_by(provenance_first=True)
SERVER_IN_VAULT_IDENTITY_FIRST = _server_copy_in_vault_by(provenance_first=False)

#: Whether any vault copy at all is on the backup drive: evaluated once a statement, so that
#: the backup's probes cost nothing until the backup mirror (#16) has verified a copy. As a
#: term of its own in a WHERE clause, it skips the whole statement while there is none.
ANY_BACKED_UP = f"""EXISTS (
    SELECT 1 FROM {VAULT_SCHEMA}.messages WHERE backed_up_at IS NOT NULL
)"""  # noqa: S608 - a constant

_SERVER_COPY_BACKED_UP = _server_copy_in_vault(
    "v.missing_since IS NULL AND v.backed_up_at IS NOT NULL"
)

#: A vault copy of the server row's message that the backup mirror has verified.
SERVER_BACKED_UP = f"(CASE WHEN {ANY_BACKED_UP} THEN {_SERVER_COPY_BACKED_UP} ELSE 0 END)"

#: A present copy of the server row's message outside the server's Trash: the row itself, or
#: another with its identity.
SERVER_ON_SERVER = f"""(
    f.special_use IS NOT '{TRASH}'
    OR (s.identity IS NOT NULL AND EXISTS (
        SELECT 1 FROM server_messages o JOIN folders g ON g.id = o.folder_id
        WHERE o.account = s.account AND o.identity = s.identity AND o.present = 1
            AND g.special_use IS NOT '{TRASH}'
    ))
)"""  # noqa: S608 - built from constants


def _vault_copy_on_server(
    *, outside_trash: bool, v: str = "v", vf: str = "vf"
) -> tuple[str, str, str, str]:
    """Build the tests for a present server copy of a vault row's message, one per way.

    It matches by identity, by provenance, by the archive journal, or, for a copy whose
    identity isn't known, by Message-ID and size: the ways :func:`_server_copy_in_vault`
    matches, the other way round.

    Args:
        outside_trash: Whether only a copy outside the server's Trash counts.
        v: The vault row's alias.
        vf: Its folder's alias.

    Returns:
        A boolean SQL expression over ``v`` and ``vf`` for each way: by identity, by
        provenance, by the journal, and by Message-ID.
    """
    # Matched by identity or Message-ID, a row's folder is read only to leave Trash out.
    folder = "JOIN folders g ON g.id = o.folder_id" if outside_trash else ""
    where = f"g.special_use IS NOT '{TRASH}'" if outside_trash else "1"
    by_identity = f"""({v}.identity IS NOT NULL AND EXISTS (
        SELECT 1 FROM server_messages o {folder}
        WHERE o.account = {v}.account AND o.identity = {v}.identity AND o.present = 1 AND {where}
    ))"""  # noqa: S608 - built from constants
    by_provenance = f"""EXISTS (
        SELECT 1 FROM folders g JOIN server_messages o
            ON o.folder_id = g.id AND o.uidvalidity = {v}.uidvalidity AND o.uid = {v}.uid
        WHERE g.account = {vf}.account AND g.name = {vf}.name AND o.present = 1 AND {where}
    )"""  # noqa: S608 - built from constants
    # The archive's own item for the copy is its provenance, tested above: only the items that
    # link another UID to the copy are read further.
    by_journal = f"""EXISTS (
        SELECT 1 FROM {VAULT_SCHEMA}.job_items i
            JOIN folders g ON g.account = {v}.account AND g.name = i.folder
            JOIN server_messages o
                ON o.folder_id = g.id AND o.uidvalidity = i.uidvalidity AND o.uid = i.uid
        WHERE i.message = {v}.id AND i.state = 'done'
            AND NOT (i.folder IS {vf}.name AND i.uidvalidity IS {v}.uidvalidity
                AND i.uid IS {v}.uid)
            AND o.present = 1 AND {where}
    )"""  # noqa: S608 - built from constants
    by_message_id = f"""({v}.identity IS NULL AND {v}.message_id IS NOT NULL AND EXISTS (
        SELECT 1 FROM server_messages o {folder}
        WHERE o.account = {v}.account AND o.message_id = {v}.message_id AND o.size = {v}.size
            AND o.present = 1 AND {where}
    ))"""  # noqa: S608 - built from constants
    return by_identity, by_provenance, by_journal, by_message_id


def vault_copy_on_server(v: str, vf: str) -> str:
    """Build :data:`VAULT_ON_SERVER` for a vault row of another alias, as a subquery that
    compares two vault rows needs.

    Args:
        v: The vault row's alias.
        vf: Its folder's alias.

    Returns:
        A boolean SQL expression over ``v`` and ``vf``.
    """
    return "(" + " OR ".join(_vault_copy_on_server(outside_trash=False, v=v, vf=vf)) + ")"


(
    VAULT_ON_SERVER_BY_IDENTITY,
    VAULT_ON_SERVER_BY_PROVENANCE,
    VAULT_ON_SERVER_BY_JOURNAL,
    VAULT_ON_SERVER_BY_MESSAGE_ID,
) = _vault_copy_on_server(outside_trash=False)

#: A present copy of the vault row's message, anywhere on its account's server, found in any
#: of the four ways above. A search tests the first on its own, and the rest after its cheaper
#: terms, with the provenance's row already joined.
VAULT_ON_SERVER = (
    f"({VAULT_ON_SERVER_BY_IDENTITY} OR {VAULT_ON_SERVER_BY_PROVENANCE} "
    f"OR {VAULT_ON_SERVER_BY_JOURNAL} OR {VAULT_ON_SERVER_BY_MESSAGE_ID})"
)

#: Like VAULT_ON_SERVER, for a present copy outside the server's Trash; with VAULT_ON_SERVER,
#: says whether its only copies are there.
VAULT_ON_SERVER_OUTSIDE_TRASH = "(" + " OR ".join(_vault_copy_on_server(outside_trash=True)) + ")"

#: A superseded copy of the vault row's message, which has an identity: unknown, never absent,
#: unless an earlier sweep recorded it gone.
VAULT_SUPERSEDED = """(
    v.identity IS NOT NULL AND (
        EXISTS (
            SELECT 1 FROM server_messages o
            WHERE o.account = v.account AND o.identity = v.identity AND o.superseded = 1
        )
        OR EXISTS (
            SELECT 1 FROM folders g JOIN server_messages o
                ON o.folder_id = g.id AND o.uidvalidity = v.uidvalidity AND o.uid = v.uid
            WHERE g.account = vf.account AND g.name = vf.name AND o.superseded = 1
        )
    )
)"""

#: Off Gmail, where an identity holds a size, the vault row's message isn't matched, and the
#: server has a present message that could be it, which only the bytes could tell apart. A
#: server may report another size for what it renumbered, so that is: one whose bytes are its
#: own, which no link records yet; one with its Message-ID, of any size; or, for one without a
#: Message-ID, one without one: of its size, as the server reported it or as the file holds it;
#: of any size if it is marked renumbered, as sync marks the rows it fetches after a
#: renumbering, wherever another client had moved the copy's message before; or of any size at
#: all when the copy's size isn't known, or the folder
#: it came from is unconfirmed or has another UIDVALIDITY now, or it has no UID, or a message
#: without a Message-ID of its size was in a folder that has been renumbered since: its own
#: row, or one another client moved it to. A message whose bytes link_by_bytes() has fetched,
#: and found to be another's, isn't one of these (#78). Unknown, never absent, whatever an
#: earlier sweep recorded.
VAULT_UNTRACEABLE = """(
    v.gm_msgid IS NULL AND (
        EXISTS (
            SELECT 1 FROM server_messages o
            WHERE o.account = v.account AND o.sha256 = v.sha256 AND o.present = 1
        )
        OR (v.message_id IS NOT NULL AND EXISTS (
            SELECT 1 FROM server_messages o
            WHERE o.account = v.account AND o.message_id = v.message_id AND o.present = 1
                AND o.sha256 IS NULL
        ))
        OR (v.message_id IS NULL AND (
            EXISTS (
                SELECT 1 FROM server_messages o
                WHERE o.account = v.account AND o.message_id IS NULL AND o.present = 1
                    AND o.sha256 IS NULL AND o.size IN (v.rfc822_size, v.size)
            )
            OR EXISTS (
                SELECT 1 FROM server_messages o
                WHERE o.account = v.account AND o.renumbered = 1 AND o.message_id IS NULL
                    AND o.present = 1 AND o.sha256 IS NULL
            )
            OR (
                (
                    v.rfc822_size IS NULL OR vf.name IS NULL OR v.uid IS NULL
                    OR EXISTS (
                        SELECT 1 FROM folders g
                        WHERE g.account = vf.account AND g.name = vf.name AND g.listed = 1
                            AND g.uidvalidity IS NOT v.uidvalidity
                    )
                    OR EXISTS (
                        SELECT 1 FROM server_messages o
                        WHERE o.account = v.account AND o.message_id IS NULL
                            AND o.superseded = 1 AND o.size IN (v.rfc822_size, v.size)
                    )
                )
                AND EXISTS (
                    SELECT 1 FROM server_messages o
                    WHERE o.account = v.account AND o.message_id IS NULL AND o.present = 1
                        AND o.sha256 IS NULL
                )
            )
        ))
    )
)"""

#: The vault row's account reads as completely swept.
VAULT_SWEPT = """EXISTS (
    SELECT 1 FROM accounts a
    WHERE a.id = v.account AND a.last_complete_sweep IS NOT NULL AND a.dirty = 0
)"""

#: Whether the vault row, which has no present server copy, is only copy (⊘); otherwise its
#: server copy is unknown. As message_state() says: the last complete sweep stands, nothing
#: the cache can't tell from it is on the server, and either an earlier sweep found it gone or
#: no superseded row of it could hide it.
VAULT_ONLY_COPY = (
    f"({VAULT_SWEPT} AND NOT {VAULT_UNTRACEABLE} "
    f"AND (v.server_gone_at IS NOT NULL OR NOT {VAULT_SUPERSEDED}))"
)

#: Whether the vault row shows as only copy (⊘), whatever the server has of it: the whole rule
#: :func:`message_state` goes by, which takes the server's copies first, so a row the server
#: has a copy of is in your vault (▣) however the rest of the evidence reads. Use this wherever
#: a row may be on the server, such as a retired account's (D7); :data:`VAULT_ONLY_COPY` is the
#: evidence alone, for a row already known to have no present copy there.
VAULT_SHOWS_ONLY_COPY = f"(NOT {VAULT_ON_SERVER} AND {VAULT_ONLY_COPY})"

#: The name of the server folder the vault row was archived from; for a directory that
#: rebuild-index recorded and no server folder has confirmed, the levels its name decodes to,
#: with "/" between them. Untrusted text (D20).
VAULT_FOLDER_NAME = (
    "coalesce(vf.name, (SELECT group_concat(value, '/') FROM json_each(vf.segments)))"
)


@contextmanager
def attach_vault(cache: sqlite3.Connection, vault: Vault | None) -> Iterator[sqlite3.Connection]:
    """Make ``vault.db`` readable from the header cache's connection, for a block.

    It is attached as :data:`VAULT_SCHEMA`, after being opened once on its own connection, so
    that it is migrated and checked first. Statements read it through the attachment and never
    write it: :func:`record_server_gone` writes through ``vault.db``'s own connection, which
    flushes as the vault needs. With no vault, as before the first archive, an empty
    ``vault.db`` stands in, in a temporary directory, so that the same SQL finds no copies.

    The connection's page caches are made large enough for the tables a search reads
    (:data:`CACHE_PAGES_KIB` and :data:`VAULT_PAGES_KIB`); the cache's stays so after the
    block. Pages are cached only as they are read, so a small mailbox uses little.

    Opening ``vault.db`` may migrate it, and the stand-in is a file too, so the TUI attaches in
    a thread worker, never on the UI thread (D6). The attachment is per connection, and not
    reentrant: attach once.

    Args:
        cache: The header cache, in autocommit mode with no transaction open.
        vault: The vault, or None when there is none.

    Yields:
        The cache's connection.

    Raises:
        VaultError: If ``vault.db`` was made by an earlier build of mail-archive.
        sqlite3.Error: If ``vault.db`` can't be opened, migrated or attached.
    """
    with ExitStack() as stack:
        if vault is None:  # Only the stand-in needs a directory.
            scratch = stack.enter_context(tempfile.TemporaryDirectory(prefix="mail-archive-"))
            path = Path(scratch) / DB_FILE
            connect(path, VAULT).close()
        else:
            path = vault.db_path
            vault.open_db().close()
        cache.execute(f"ATTACH DATABASE ? AS {VAULT_SCHEMA}", (str(path),))
        try:
            cache.execute(f"PRAGMA main.cache_size = -{CACHE_PAGES_KIB:d}")
            cache.execute(f"PRAGMA {VAULT_SCHEMA}.cache_size = -{VAULT_PAGES_KIB:d}")
            yield cache
        finally:
            cache.execute(f"DETACH DATABASE {VAULT_SCHEMA}")


@dataclass(frozen=True, slots=True)
class Sweep:
    """How complete, and how recent, the cache's picture of an account's server is.

    Attributes:
        account: The account id.
        completed_at: When its last complete sweep finished, in Unix seconds, or None.
        dirty: Whether mail has been marked gone that the last complete sweep didn't confirm:
            by a sync since that didn't complete a sweep, or by a write, a move or a delete,
            made after that sweep began (#265).
    """

    account: str
    completed_at: int | None
    dirty: bool

    @property
    def complete(self) -> bool:
        """Whether the last complete sweep stands, so that "only copy" can be shown."""
        return self.completed_at is not None and not self.dirty


def sweeps(cache: sqlite3.Connection) -> dict[str, Sweep]:
    """Read how completely the cache has swept each account.

    Args:
        cache: The header cache.

    Returns:
        Each synced account's sweep, by account id. An account never synced has none.
    """
    return {
        account: Sweep(account, completed_at, bool(dirty))
        for account, completed_at, dirty in cache.execute(
            "SELECT id, last_complete_sweep, dirty FROM accounts"
        )
    }


def _ids(values: Iterable[int]) -> str:
    """Write row ids as a JSON array, for ``json_each()``.

    Args:
        values: The ids.

    Returns:
        The array.
    """
    return json.dumps(sorted(set(values)))


def server_row_states(cache: sqlite3.Connection, ids: Iterable[int]) -> dict[int, MessageState]:
    """Work out the state of some header cache rows, in one query.

    Args:
        cache: The header cache, with ``vault.db`` attached (:func:`attach_vault`).
        ids: Rows of ``server_messages``.

    Returns:
        Each present row's state, by id. A row no longer present has none: its message's
        state, if it has one, belongs to its vault copy.
    """
    states = {}
    for row_id, on_server, in_vault, backed_up in cache.execute(
        f"""
        SELECT s.id, {SERVER_ON_SERVER}, {SERVER_IN_VAULT}, {SERVER_BACKED_UP}
        FROM server_messages s JOIN folders f ON f.id = s.folder_id
        WHERE s.id IN (SELECT value FROM json_each(?)) AND s.present = 1
        """,  # noqa: S608 - the fragments are constants
        (_ids(ids),),
    ):
        evidence = Evidence(
            on_server=bool(on_server),
            in_trash=not on_server,
            in_vault=bool(in_vault),
            backed_up=bool(backed_up),
        )
        state = message_state(evidence)
        if state is not None:
            states[row_id] = state
    return states


def vault_row_states(cache: sqlite3.Connection, ids: Iterable[int]) -> dict[int, MessageState]:
    """Work out the state of some vault copies, in one query.

    Args:
        cache: The header cache, with ``vault.db`` attached (:func:`attach_vault`).
        ids: Rows of ``vault.db``'s ``messages``.

    Returns:
        Each row's state, by id; none for a row whose file rebuild-index found missing.
    """
    states = {}
    for row in cache.execute(
        f"""
        SELECT v.id, {VAULT_ON_SERVER}, {VAULT_ON_SERVER_OUTSIDE_TRASH},
            v.backed_up_at IS NOT NULL, {VAULT_SUPERSEDED}, {VAULT_UNTRACEABLE}, {VAULT_SWEPT},
            v.server_gone_at IS NOT NULL
        FROM {VAULT_SCHEMA}.messages v JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id
        WHERE v.id IN (SELECT value FROM json_each(?)) AND v.missing_since IS NULL
        """,  # noqa: S608 - the fragments are constants
        (_ids(ids),),
    ):
        row_id, on_server, outside_trash, backed_up, superseded, untraceable, swept, gone = row
        evidence = Evidence(
            on_server=bool(outside_trash),
            in_trash=bool(on_server) and not outside_trash,
            in_vault=True,
            backed_up=bool(backed_up),
            superseded=bool(superseded),
            untraceable=bool(untraceable),
            swept=bool(swept),
            recorded_gone=bool(gone),
        )
        state = message_state(evidence)
        if state is not None:
            states[row_id] = state
    return states


@dataclass(frozen=True, slots=True)
class FolderCounts:
    """How much of one folder is where: the list header's "in your vault 790/812".

    Attributes:
        account: The account id.
        folder: The folder's name, as the server lists it. Untrusted text (D20).
        messages: Its messages on the server at its last sync.
        in_vault: How many of those have a vault copy.
        backed_up: How many of those have a copy on the backup drive.
        only_copy: Its vault copies that the last complete sweep found nowhere on the server.
        unconfirmed: Its vault copies with no server copy the cache knows of, whose server copy
            is unknown: not counted as only copy.
        as_of: When the folder last synced without an error, in Unix seconds, or None.
        stale: Whether its last sync failed or is still going, so its rows may be out of date.
    """

    account: str
    folder: str
    messages: int = 0
    in_vault: int = 0
    backed_up: int = 0
    only_copy: int = 0
    unconfirmed: int = 0
    as_of: int | None = None
    stale: bool = False

    @property
    def server_only(self) -> int:
        """How many of its messages on the server have no vault copy."""
        return self.messages - self.in_vault


def folder_counts(cache: sqlite3.Connection, account: str) -> list[FolderCounts]:
    """Count where each of an account's folders' mail lives, in two set-based queries.

    One counts each swept folder's messages on the server, and how many of them have a vault
    copy. The other counts the vault copies that the server has no copy of, by the folder they
    were archived from, which may be one the server no longer lists. Both read one snapshot of
    the two databases.

    Args:
        cache: The header cache, with ``vault.db`` attached (:func:`attach_vault`).
        account: The account id.

    Returns:
        Each folder's counts, by name.
    """
    counts: dict[str, FolderCounts] = {}
    with read_transaction(cache):
        for name, as_of, stale, messages, in_vault, backed_up in cache.execute(
            f"""
            SELECT f.name, f.last_complete_sweep, f.stale, count(s.id),
                coalesce(sum(s.id IS NOT NULL AND {SERVER_IN_VAULT}), 0),
                coalesce(sum(s.id IS NOT NULL AND {SERVER_BACKED_UP}), 0)
            FROM folders f LEFT JOIN server_messages s ON s.folder_id = f.id AND s.present = 1
            WHERE f.account = ? AND f.listed = 1 AND f.swept = 1
            GROUP BY f.id
            """,  # noqa: S608 - the fragments are constants
            (account,),
        ):
            counts[name] = FolderCounts(
                account, name, messages, in_vault, backed_up, as_of=as_of, stale=bool(stale)
            )
        vault_side = cache.execute(
            f"""
            SELECT name, sum(only), count(*) - sum(only) FROM (
                SELECT vf.id AS folder, {VAULT_FOLDER_NAME} AS name, {VAULT_ONLY_COPY} AS only
                FROM {VAULT_SCHEMA}.messages v
                    JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id
                WHERE v.account = ? AND v.missing_since IS NULL AND NOT {VAULT_ON_SERVER}
            )
            GROUP BY folder
            """,  # noqa: S608 - the fragments are constants
            (account,),
        ).fetchall()
    for name, only_copy, unconfirmed in vault_side:
        known = counts.get(name, FolderCounts(account, name))
        counts[name] = FolderCounts(
            account,
            name,
            known.messages,
            known.in_vault,
            known.backed_up,
            known.only_copy + only_copy,
            known.unconfirmed + unconfirmed,
            known.as_of,
            known.stale,
        )
    return sorted(counts.values(), key=lambda folder: folder.folder)


@dataclass(frozen=True, slots=True)
class ServerGone:
    """What :func:`record_server_gone` changed in ``vault.db``.

    Attributes:
        gone: Vault copies newly found on no folder of the server: now only copy.
        back: Vault copies the server has again, as after a restore: no longer only copy.
    """

    gone: int = 0
    back: int = 0


def record_server_gone(
    cache: sqlite3.Connection, vault_db: sqlite3.Connection, account: str
) -> ServerGone:
    """Record, in ``vault.db``, which of an account's vault copies the server no longer has.

    Call it after a complete sweep of the account, as the CLI's sync does; the TUI's sync must
    too. It sets ``server_gone_at`` to the time of that sweep on each vault row of the account
    whose message the sweep found in no folder, Trash included, unless it is set already, and
    clears it on each row whose message the server has again. A message whose server copy is
    unknown, as one superseded by a UIDVALIDITY change, or one while the server has a message
    that only the bytes could tell from it, changes neither way; so does a row whose file
    rebuild-index found missing, which is no copy. While the account doesn't read as completely
    swept, nothing changes at all.

    The state itself is always worked out afresh from the cache and ``vault.db``; this records
    the finding with the mail, since ``vault.db`` travels with the vault and the cache doesn't.

    Args:
        cache: The header cache, with ``vault.db`` attached (:func:`attach_vault`), only read.
        vault_db: ``vault.db``'s own connection, which writes it. The caller holds
            :func:`~mail_archive.core.vault.vault_lock`.
        account: The account id.

    Returns:
        How many rows changed each way.
    """
    # One snapshot for both lists, ended before vault.db is written: the attachment's read
    # lock would keep vault.db's own connection from committing.
    with read_transaction(cache):
        sweep = sweeps(cache).get(account)
        if sweep is None or not sweep.complete:
            return ServerGone()
        gone = _vault_ids(
            cache,
            f"v.server_gone_at IS NULL AND NOT {VAULT_ON_SERVER} AND NOT {VAULT_SUPERSEDED} "
            f"AND NOT {VAULT_UNTRACEABLE}",
            account,
        )
        back = _vault_ids(cache, f"v.server_gone_at IS NOT NULL AND {VAULT_ON_SERVER}", account)
    if not gone and not back:
        return ServerGone()
    with transaction(vault_db):
        marked = vault_db.execute(
            "UPDATE messages SET server_gone_at = ? "
            "WHERE id IN (SELECT value FROM json_each(?)) AND server_gone_at IS NULL",
            (sweep.completed_at, _ids(gone)),
        ).rowcount
        cleared = vault_db.execute(
            "UPDATE messages SET server_gone_at = NULL "
            "WHERE id IN (SELECT value FROM json_each(?)) AND server_gone_at IS NOT NULL",
            (_ids(back),),
        ).rowcount
    return ServerGone(marked, cleared)


def _vault_ids(cache: sqlite3.Connection, condition: str, account: str) -> Sequence[int]:
    """Find an account's vault rows whose file is there that meet a condition.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        condition: A boolean SQL expression over ``v`` and ``vf``, built from this module's
            fragments.
        account: The account id.

    Returns:
        The rows' ids.
    """
    return [
        row_id
        for (row_id,) in cache.execute(
            f"""
            SELECT v.id
            FROM {VAULT_SCHEMA}.messages v JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id
            WHERE v.account = ? AND v.missing_since IS NULL AND {condition}
            """,  # noqa: S608 - built from constant fragments
            (account,),
        )
    ]
