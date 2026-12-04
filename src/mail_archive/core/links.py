"""Links by bytes: after a sweep, tie archived mail to the server rows that hold its bytes (#78).

State (:mod:`mail_archive.core.state`) matches a vault copy to the server's by identity, by
provenance (folder, UIDVALIDITY and UID), by the archive journal, and by Message-ID and size.
Off Gmail, where an identity holds a size, a copy that none of those matches is unknown while
the server holds a present message that only the bytes could tell from it
(:data:`~mail_archive.core.state.VAULT_UNTRACEABLE`). That happens to mail without a Message-ID
once it leaves the UID it was archived from, as when the server renumbers its folder or another
client moves it, and to any mail on a server that reports another size for what it renumbers.
Until then, such mail shows twice: its vault copy with "server copy unknown", and its server
copy as server only.

:func:`link_by_bytes` settles those doubts after a sweep, as the archive's ``_same_bytes()``
does within one folder. For each such copy it takes the present rows that could be it:

- one whose bytes the cache already knows to be the copy's;
- one with its Message-ID, of any size, in any folder;
- for a copy without a Message-ID, a row without one: of its size, in any folder; of any size,
  among the rows sync fetched after a renumbering; and of any size in the folder the copy came
  from, once the server has renumbered that folder.

A new cache.db sees no renumbering, since it has no rows from before one, so first the rows of
each folder the vault's copies say was renumbered are marked as sync marks the rows it fetches
after one (:func:`mark_renumbered`). That writes only the cache, so a caller runs it before it
takes the vault's lock, which another command may hold: the mark keeps such mail unknown, never
only copy, until a link can run.

Each row whose bytes the cache doesn't know is fetched once, with ``BODY.PEEK[]`` through the
read-only session, and its sha256 compared with the copies'. A row that holds a copy's bytes is
journaled in ``vault.db`` as a done item of a :data:`LINK` job, which links its folder,
UIDVALIDITY and UID to that copy, as an archive that finds a message's bytes already in the
vault journals them. No file is written, and nothing else in ``vault.db`` changes. State reads
such a link both ways, so the message shows once, in your vault, and an archive of its folder
finds it there already and writes no second file. Every row's sha256 is then kept in the
header cache (``server_messages.sha256``), so no row is fetched twice, and one whose bytes are
another message's no longer keeps any copy unknown.

A row that keeps a copy unknown for any other reason, as one of any size in another folder
after the copy's own folder was renumbered, isn't fetched: that doubt stays, as unknown, never
absent. Two messages that only share a size are never linked: proof is the sha256 of the bytes.

**Cost.** With no copy in doubt, it reads the cache and ``vault.db`` and sends the server
nothing, so a quiet sync still costs one ``STATUS`` per folder (D15); and a row it fetched once,
whatever it held, is never fetched again. A fetch is ``EXAMINE``, then ``UID FETCH`` in batches
of :data:`~mail_archive.core.jobs.BATCH_SIZE` messages and
:data:`~mail_archive.core.jobs.BATCH_BYTES`, as the archive's.

**Safety.** Nothing changes on the server: the session is read-only, and ``BODY.PEEK[]`` leaves
``\\Seen`` alone (D9, invariant 7). Nothing changes in the vault but the journal. The journal is
the whole of what this writes there, a batch's links in one transaction, so a crash leaves
nothing to resume: the next sweep links what is left, and fetches nothing whose bytes it has.
A folder renumbered since the sync is left for the next sync to fetch afresh, since its UIDs
may name other messages now.

Call it after each complete sweep, before :func:`~mail_archive.core.state.record_server_gone`,
as the CLI's sync does; the TUI's sync must too.

Typical usage example:

    with vault_lock(lock_dir, vault), closing(vault.open_db()) as vault_db:
        with attach_vault(cache, vault):
            linked = link_by_bytes(session, cache, vault_db, "work")
            gone = record_server_gone(cache, vault_db, "work")
"""

import hashlib
import json
import logging
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from mail_archive.core.db import read_transaction, transaction
from mail_archive.core.imap import ImapCommandError, ImapSession, refuse_writable
from mail_archive.core.jobs import BATCH_BYTES, BATCH_SIZE, ItemState, JobState
from mail_archive.core.models import RawMessage
from mail_archive.core.state import VAULT_ON_SERVER, VAULT_SCHEMA, VAULT_UNTRACEABLE
from mail_archive.core.text import safe_line

#: The kind of the jobs that journal links by bytes.
LINK = "link"

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class LinkProgress:
    """Progress through the fetches of a link by bytes, reported after each batch.

    Attributes:
        account: The account id.
        folder: The folder the batch came from. Untrusted text (D20).
        done: How many of the messages to fetch have been asked for.
        total: How many there are to fetch.
    """

    account: str
    folder: str
    done: int
    total: int


@dataclass(slots=True)
class Linked:
    """What :func:`link_by_bytes` did.

    Attributes:
        account: The account id.
        copies: Vault copies newly linked to a server row that holds their bytes: each shows
            once now, in your vault.
        links: The links journaled; a row holding the bytes of two copies links to each.
        fetched: Messages fetched to learn their bytes.
        skipped: Each folder some of whose messages it couldn't fetch, with why: they stay as
            they were, for the next sweep. Untrusted text, since it can quote the server.
    """

    account: str
    copies: int = 0
    links: int = 0
    fetched: int = 0
    skipped: list[tuple[str, str]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _Copy:
    """A vault copy that only the bytes of a server row could place."""

    id: int
    sha256: str
    message_id: str | None
    rfc822_size: int | None
    size: int
    folder: str | None
    uidvalidity: int | None


@dataclass(frozen=True, slots=True)
class _Row:
    """A present header cache row that could hold a copy's bytes."""

    id: int
    folder: str
    delimiter: str | None
    uidvalidity: int
    uid: int
    gm_msgid: int | None
    size: int
    internal_date: int | None
    labels: str | None
    sha256: str | None


def _now() -> datetime:
    """Tell the time.

    Returns:
        The current time, in UTC.
    """
    return datetime.now(UTC)


def link_by_bytes(
    session: ImapSession,
    cache: sqlite3.Connection,
    vault_db: sqlite3.Connection,
    account: str,
    *,
    progress: Callable[[LinkProgress], object] | None = None,
    batch_size: int = BATCH_SIZE,
    batch_bytes: int = BATCH_BYTES,
    clock: Callable[[], datetime] = _now,
) -> Linked:
    """Link an account's archived mail that state can't otherwise place to the server rows that
    hold its bytes, as the module docstring says.

    The caller holds :func:`~mail_archive.core.vault.vault_lock` and the account's sync lock,
    and owns the session and both connections. A folder the server won't open, or a message it
    won't send, is left for the next sweep, in :attr:`Linked.skipped`.

    Args:
        session: A logged-in, read-only session on the account's server.
        cache: The header cache, with ``vault.db`` attached
            (:func:`~mail_archive.core.state.attach_vault`), in autocommit mode with no
            transaction open: it is read, and the sha256 of each message fetched is written to
            it.
        vault_db: ``vault.db``'s own connection, which writes the journal.
        account: The account id.
        progress: Called with a :class:`LinkProgress` after each batch fetched, outside any
            transaction.
        batch_size: The most messages one fetch asks for.
        batch_bytes: The most bytes one fetch asks for, by RFC822.SIZE.
        clock: Tells the time, for the journal.

    Returns:
        What it linked and fetched.

    Raises:
        TypeError: If the session can write (:func:`~mail_archive.core.imap.refuse_writable`):
            then nothing is sent, and neither database is touched.
        ValueError: If a batch limit is below 1.
        ImapConnectionError: If the connection is lost. What was linked stays linked.
        sqlite3.Error: If ``vault.db`` or the cache can't be read or written.
    """
    refuse_writable(session, "a link by bytes")
    if batch_size < 1 or batch_bytes < 1:
        raise ValueError("a batch holds at least one message and one byte")
    mark_renumbered(cache, account)
    # One snapshot of both databases, ended before either is written: the attachment's read
    # lock would keep vault.db's own connection from committing.
    with read_transaction(cache):
        copies = _copies(cache, account)
        rows = _candidates(cache, account, copies) if copies else []
    run = _LinkRun(session, cache, vault_db, account, copies, progress, clock)
    if rows:
        run.go(rows, batch_size, batch_bytes)
    return run.result


def mark_renumbered(cache: sqlite3.Connection, account: str) -> int:
    """Mark the rows of each folder renumbered since mail was archived from it, as sync marks
    those it fetches after a renumbering it sees.

    A new cache.db, as after it was deleted or on another machine, sees no renumbering, since
    it holds no row from before one; the vault does, through the UIDVALIDITY its copies were
    archived under. So when copies came from a folder under another UIDVALIDITY than it has
    now, and none of its rows is marked yet, its present rows are marked: any of them without
    a Message-ID could be a copy whose message another client had moved there before the
    renumbering, under a size the server reported anew, so state keeps such a copy unknown
    until a link compares their bytes. Mail that arrives later isn't marked, since the folder
    has marked rows by then. :func:`link_by_bytes` runs it first; it writes only the cache,
    so a caller can run it without the vault's lock, as before taking it.

    Args:
        cache: The header cache, with ``vault.db`` attached, and no transaction open.
        account: The account id.

    Returns:
        How many rows it marked.
    """
    with read_transaction(cache):
        folders = [
            folder_id
            for (folder_id,) in cache.execute(
                f"""
                SELECT g.id FROM folders g
                WHERE g.account = ? AND g.listed = 1 AND g.uidvalidity IS NOT NULL
                    AND EXISTS (
                        SELECT 1 FROM {VAULT_SCHEMA}.folders wf
                            JOIN {VAULT_SCHEMA}.messages w ON w.folder_id = wf.id
                        WHERE wf.account = g.account AND wf.name = g.name
                            AND w.missing_since IS NULL
                            AND (w.uidvalidity < g.uidvalidity OR w.uidvalidity > g.uidvalidity)
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM server_messages r
                        WHERE r.folder_id = g.id AND r.renumbered = 1
                    )
                """,  # noqa: S608 - built from a constant
                (account,),
            )
        ]
    if not folders:
        return 0
    with transaction(cache):
        marked = cache.execute(
            "UPDATE server_messages SET renumbered = 1 "
            "WHERE folder_id IN (SELECT value FROM json_each(?)) AND present = 1 "
            "AND renumbered = 0",
            (_json(folders),),
        ).rowcount
    logger.info(
        "marked %d rows of %s as renumbered: the vault's copies of their folders came from "
        "before a renumbering this cache didn't see",
        marked,
        account,
    )
    return marked


def _copies(cache: sqlite3.Connection, account: str) -> list[_Copy]:
    """Find the account's vault copies that only the bytes of a server row could place.

    Args:
        cache: The header cache, with ``vault.db`` attached, in a read transaction.
        account: The account id.

    Returns:
        Each copy whose file is there, which nothing matches to a present server row, while
        the server has a present message only its bytes could tell from it.
    """
    return [
        _Copy(*values)
        for values in cache.execute(
            f"""
            SELECT v.id, v.sha256, v.message_id, v.rfc822_size, v.size, vf.name, v.uidvalidity
            FROM {VAULT_SCHEMA}.messages v JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id
            WHERE v.account = ? AND v.missing_since IS NULL AND NOT {VAULT_ON_SERVER}
                AND {VAULT_UNTRACEABLE}
            """,  # noqa: S608 - built from constant fragments
            (account,),
        )
    ]


#: The columns of a candidate row, as _Row holds them, over a server row "o" and its folder "f".
_ROW = (
    "o.id, f.name, f.delimiter, o.uidvalidity, o.uid, o.gm_msgid, o.size, o.internal_date, "
    "o.labels, o.sha256"
)


def _candidates(cache: sqlite3.Connection, account: str, copies: Sequence[_Copy]) -> list[_Row]:
    """Find the present rows that could hold the bytes of some of the copies.

    Each kind of row is read in a statement of its own, through an index of its own (cache
    migrations 0004 and 0005), and the rows are put together here.

    Args:
        cache: The header cache, in a read transaction.
        account: The account id.
        copies: The copies in doubt.

    Returns:
        The rows, by id: those whose bytes are known to be a copy's, and those whose bytes
        aren't known.
    """
    without = [copy for copy in copies if copy.message_id is None]
    sizes = {size for copy in without for size in (copy.rfc822_size, copy.size) if size is not None}
    # A copy without a UIDVALIDITY, as an import will be, has none its folder could still have.
    own = sorted(
        {(copy.folder, copy.uidvalidity) for copy in without if copy.folder is not None}, key=repr
    )
    queries: list[tuple[str, tuple[object, ...]]] = [
        (
            "o.account = ? AND o.present = 1 AND o.sha256 IN (SELECT value FROM json_each(?))",
            (account, _json(copy.sha256 for copy in copies)),
        ),
        (
            "o.account = ? AND o.present = 1 AND o.sha256 IS NULL "
            "AND o.message_id IN (SELECT value FROM json_each(?))",
            (account, _json(copy.message_id for copy in copies if copy.message_id is not None)),
        ),
    ]
    if without:
        queries += [
            (
                "o.account = ? AND o.message_id IS NULL AND o.present = 1 AND o.sha256 IS NULL "
                "AND o.size IN (SELECT value FROM json_each(?))",
                (account, _json(sizes)),
            ),
            (
                "o.account = ? AND o.renumbered = 1 AND o.message_id IS NULL AND o.present = 1 "
                "AND o.sha256 IS NULL",
                (account,),
            ),
            (
                # The folder a copy came from, renumbered since: by its name, and the
                # UIDVALIDITY the copy has, which the folder no longer has.
                "o.folder_id IN (SELECT g.id FROM folders g JOIN json_each(?) c "
                "ON g.name = c.value ->> 0 WHERE g.account = ? AND g.listed = 1 "
                "AND g.uidvalidity IS NOT c.value ->> 1) "
                "AND o.message_id IS NULL AND o.present = 1 AND o.sha256 IS NULL",
                (json.dumps(own, ensure_ascii=False), account),
            ),
        ]
    rows: dict[int, _Row] = {}
    for condition, parameters in queries:
        for values in cache.execute(
            f"SELECT {_ROW} FROM server_messages o JOIN folders f ON f.id = o.folder_id "  # noqa: S608
            f"WHERE {condition}",
            parameters,
        ):
            row = _Row(*values)
            rows[row.id] = row
    return [rows[row_id] for row_id in sorted(rows)]


def _json(values: Iterable[str | int]) -> str:
    """Write values as a JSON array, for ``json_each()``.

    Args:
        values: The values.

    Returns:
        The array, without repeats, in a stable order.
    """
    return json.dumps(sorted(set(values), key=repr), ensure_ascii=False)


class _LinkRun:
    """One link by bytes, from the rows that could hold copies' bytes to their links."""

    def __init__(
        self,
        session: ImapSession,
        cache: sqlite3.Connection,
        vault_db: sqlite3.Connection,
        account: str,
        copies: Sequence[_Copy],
        progress: Callable[[LinkProgress], object] | None,
        clock: Callable[[], datetime],
    ) -> None:
        """Set up a run.

        Args:
            session: The session.
            cache: The header cache, with ``vault.db`` attached.
            vault_db: ``vault.db``'s own connection.
            account: The account id.
            copies: The copies in doubt.
            progress: Called after each batch fetched, or None.
            clock: Tells the time, for the journal.
        """
        self.session = session
        self.cache = cache
        self.vault_db = vault_db
        self.account = account
        self.progress = progress
        self.clock = clock
        self.by_bytes: dict[str, list[int]] = {}
        for copy in copies:
            self.by_bytes.setdefault(copy.sha256, []).append(copy.id)
        self.result = Linked(account)
        self.linked: set[int] = set()
        self.done = 0
        self.total = 0

    def go(self, rows: Sequence[_Row], batch_size: int, batch_bytes: int) -> None:
        """Link the rows whose bytes are known to be copies', then fetch the rest, by folder.

        Args:
            rows: The candidate rows.
            batch_size: The most messages one fetch asks for.
            batch_bytes: The most bytes one fetch asks for, by RFC822.SIZE.

        Raises:
            ImapConnectionError: If the connection is lost.
        """
        self._record(
            [(row, self.by_bytes[row.sha256]) for row in rows if row.sha256 in self.by_bytes], {}
        )
        folders: dict[tuple[str, int], list[_Row]] = defaultdict(list)
        for row in rows:
            if row.sha256 is None:
                folders[(row.folder, row.uidvalidity)].append(row)
        self.total = sum(len(members) for members in folders.values())
        for (folder, uidvalidity), members in sorted(folders.items()):
            why = self._folder(folder, uidvalidity, members, batch_size, batch_bytes)
            if why is not None:
                self.result.skipped.append((folder, why))
                logger.warning(
                    "couldn't fetch messages of %s to match archived mail by its bytes: %s",
                    safe_line(folder),
                    safe_line(why),
                )
        self.result.copies = len(self.linked)
        if self.linked:
            logger.info(
                "linked %d archived messages of %s to the server rows that hold their bytes",
                len(self.linked),
                self.account,
            )

    def _folder(
        self,
        folder: str,
        uidvalidity: int,
        rows: Sequence[_Row],
        batch_size: int,
        batch_bytes: int,
    ) -> str | None:
        """Fetch one folder's rows, batch by batch, recording each batch's links and hashes.

        A message whose RFC822.SIZE disagrees with its bytes, and whose bytes are no copy's,
        is fetched again before its bytes are kept: some servers report sizes that differ
        from the bytes, and a fetch that sent other bytes would hide a copy. Bytes that come
        back the same are kept; others aren't, so the message is fetched on the next sweep.

        Args:
            folder: The folder.
            uidvalidity: The UIDVALIDITY the rows were synced under.
            rows: Its rows whose bytes aren't known.
            batch_size: The most messages one fetch asks for.
            batch_bytes: The most bytes one fetch asks for, by RFC822.SIZE.

        Returns:
            Why some of the folder's rows weren't fetched; None if all were.

        Raises:
            ImapConnectionError: If the connection is lost.
        """
        try:
            select = self.session.examine(folder)
        except ImapCommandError as error:
            self._advance(folder, len(rows))
            return f"the server won't open it: {error}"
        if select.uidvalidity != uidvalidity:
            self._advance(folder, len(rows))
            return "it was renumbered after the sync, which fetches it afresh next time"
        fetcher = _Fetcher(self.session)
        left = len(rows)
        for batch in _batches(sorted(rows, key=lambda row: row.uid), batch_size, batch_bytes):
            uids = [row.uid for row in batch]
            fetched = fetcher.fetch(uids)
            links: list[tuple[_Row, list[int]]] = []
            hashes: dict[int, str] = {}
            again: list[_Row] = []
            for row in batch:
                raw = fetched.get(row.uid)
                if raw is None:
                    continue  # Left out, or refused: the next sweep asks again.
                digest = hashlib.sha256(raw.data).hexdigest()
                if digest in self.by_bytes:
                    links.append((row, self.by_bytes[digest]))
                    hashes[row.id] = digest
                elif raw.size == len(raw.data):
                    hashes[row.id] = digest
                else:
                    again.append(row)
            if again:
                second = fetcher.fetch([row.uid for row in again])
                for row in again:
                    raw = second.get(row.uid)
                    if raw is None:
                        continue
                    digest = hashlib.sha256(raw.data).hexdigest()
                    if digest in self.by_bytes:
                        links.append((row, self.by_bytes[digest]))
                        hashes[row.id] = digest
                    elif raw.data == fetched[row.uid].data:
                        hashes[row.id] = digest
            self.result.fetched += len(fetched)
            self._record(links, hashes)
            self._advance(folder, len(batch))
            left -= len(batch)
            if not fetched and fetcher.refused.issuperset(uids):
                # It refused each of the batch's messages alone: the folder's trouble, not
                # theirs, so the rest of it waits for the next sweep. A batch it sent nothing of
                # for another reason, as when they all left the folder since the sync, doesn't.
                self._advance(folder, left)
                return f"the server refused to send them: {fetcher.why}"
        if fetcher.refused:
            return f"the server refused to send some of them: {fetcher.why}"
        return None

    def _advance(self, folder: str, count: int) -> None:
        """Count some rows as asked for, and report progress, if anyone is listening.

        Args:
            folder: The folder in hand.
            count: How many rows.
        """
        self.done += count
        if self.progress is not None:
            self.progress(LinkProgress(self.account, folder, self.done, self.total))

    def _record(self, links: Sequence[tuple[_Row, list[int]]], hashes: dict[int, str]) -> None:
        """Journal some links, then keep the sha256 of the rows fetched.

        The links are written first, so a row's bytes are kept only once any link they prove
        is in the journal. Each link is a done item of a :data:`LINK` job, made and finished
        in the same transaction. A job holds one item per row, so a row that holds the bytes
        of two copies links to the second in a job of its own.

        Args:
            links: Each row that holds copies' bytes, with those copies' vault rows.
            hashes: The sha256 of each row fetched, by row id.

        Raises:
            sqlite3.Error: If ``vault.db`` or the cache can't be written.
        """
        layers: list[list[tuple[_Row, int]]] = []
        for row, copies in links:
            for depth, copy in enumerate(sorted(copies)):
                if depth == len(layers):
                    layers.append([])
                layers[depth].append((row, copy))
        if layers:
            now = int(self.clock().timestamp())
            with transaction(self.vault_db):
                for layer in layers:
                    self._journal(layer, now)
            for row, copy in (pair for layer in layers for pair in layer):
                logger.info(
                    "UID %d of %s holds the bytes of archived message %d: linked",
                    row.uid,
                    safe_line(row.folder),
                    copy,
                )
                self.linked.add(copy)
            self.result.links += sum(len(layer) for layer in layers)
        if hashes:
            with transaction(self.cache):
                self.cache.executemany(
                    "UPDATE server_messages SET sha256 = ? WHERE id = ? AND sha256 IS NULL",
                    [(digest, row_id) for row_id, digest in hashes.items()],
                )

    def _journal(self, layer: Sequence[tuple[_Row, int]], now: int) -> None:
        """Write one job of links, each a done item, and finish the job.

        Args:
            layer: Each row, with the copy it holds the bytes of; one item per row.
            now: The time, in Unix seconds.
        """
        job = self.vault_db.execute(
            "INSERT INTO jobs (kind, account, params, created_at, updated_at) "
            "VALUES (?, ?, '{}', ?, ?)",
            (LINK, self.account, now, now),
        ).lastrowid
        self.vault_db.executemany(
            "INSERT INTO job_items (job_id, folder, delimiter, uidvalidity, uid, gm_msgid, size, "
            "internal_date, labels, state, message) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    job,
                    row.folder,
                    row.delimiter,
                    row.uidvalidity,
                    row.uid,
                    row.gm_msgid,
                    row.size,
                    row.internal_date,
                    row.labels,
                    ItemState.DONE,
                    copy,
                )
                for row, copy in layer
            ],
        )
        self.vault_db.execute(
            "UPDATE jobs SET state = ?, updated_at = ?, finished_at = ? WHERE id = ?",
            (JobState.DONE, now, now, job),
        )


class _Fetcher:
    """Fetches messages, splitting a fetch the server refuses down to single messages."""

    def __init__(self, session: ImapSession) -> None:
        """Start with no refusal.

        Args:
            session: The session, with the folder open.
        """
        self.session = session
        #: The UIDs the server refused to send, each alone.
        self.refused: set[int] = set()
        #: Its last refusal, or None.
        self.why: str | None = None

    def fetch(self, uids: list[int]) -> dict[int, RawMessage]:
        """Fetch messages, with ``BODY.PEEK[]``.

        Args:
            uids: The UIDs.

        Returns:
            Each message the server sent, by UID.

        Raises:
            ImapConnectionError: If the connection is lost.
        """
        if not uids:
            return {}
        try:
            replies = self.session.fetch_messages(uids)
        except ImapCommandError as error:
            if len(uids) == 1:
                self.refused.add(uids[0])
                self.why = str(error)
                return {}
            middle = len(uids) // 2
            return self.fetch(uids[:middle]) | self.fetch(uids[middle:])
        wanted = set(uids)
        return {raw.uid: raw for raw in replies if raw.uid in wanted}


def _batches(rows: Sequence[_Row], size: int, limit: int) -> Iterator[list[_Row]]:
    """Split rows into fetches of at most ``size`` messages and ``limit`` bytes.

    Args:
        rows: The rows, in order.
        size: The most messages in one.
        limit: The most bytes in one, by RFC822.SIZE; a larger message goes alone.

    Yields:
        Each batch, in order.
    """
    batch: list[_Row] = []
    total = 0
    for row in rows:
        if batch and (len(batch) == size or total + row.size > limit):
            yield batch
            batch, total = [], 0
        batch.append(row)
        total += row.size
    if batch:
        yield batch
