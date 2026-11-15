"""Conversations: the JWZ threading algorithm, and the thread each message belongs to (#10).

**Threading** (:func:`thread`) is Jamie Zawinski's algorithm, written from his published
description (https://www.jwz.org/doc/threading.html), which RFC 5256 restates. A message's
place comes from its Message-ID and its References, with the first ID in In-Reply-To added
at the end, as the description says, for clients that put the parent only there
(:func:`parent_ids`). Briefly, step by step:

1. Each message gets a container, indexed by its Message-ID; each ID it refers to gets one
   too, empty until its message turns up. Its References' containers are linked in order,
   oldest first, unless the child has a parent already or the link would make a loop; then
   the message's container is put under its last reference, dropping any parent an earlier
   message's References had given it, again unless that would make a loop.
2. The containers without a parent are the roots.
3. Empty containers are pruned: one with no children goes, and one with children gives way to
   them, except at the top, where it stays to hold two or more siblings whose parent never
   arrived.
4. Off by default, roots with the same subject, ``Re:`` set aside, are joined (``subjects``):
   mail without References still threads by subject then, which can join unrelated mail.
5. Siblings and roots are sorted by date.

A message whose Message-ID another message already holds, a duplicate, gets a container of its
own, as RFC 5256 says, and finds its place by its own References. Messages are taken oldest
first, so the result doesn't depend on the order they are given in: mail that arrives before
its parent threads as if it had come after. However its input is crafted, :func:`thread`
never loops, never recurses, and puts every message in exactly one thread.

**Thread ids** (``cache.db``'s ``threads``, migration 0007). Each conversation of an account
has an integer id, which a row of the header cache carries in ``server_messages.thread``: every
row, present or not, so that a vault copy shows in its message's thread through the rows that
are its server copies, by identity or by provenance (:data:`VAULT_THREAD`). With its account
(:class:`ThreadKey`), it is what the list, the thread view, Explorer (#11), saved views (#12),
compose (#19) and the chat view (#22) key on, and it stays the same across syncs: a message
that joins a thread takes its id, and when JWZ joins two threads, the joined one keeps the id
of the thread whose root is older, by its earliest date (``started``). A thread JWZ splits keeps
its id for the part with its oldest message. No id is given twice: the id of a thread that a
join removes, the newest's too, names no later one.

**Gmail** gives every message the X-GM-THRID of its conversation, so a Gmail row is threaded
by that alone, never by JWZ, and its thread keeps the X-GM-THRID beside its id. A row without
one, as a row whose headers sync couldn't read, takes the thread of the message's other rows,
or goes through JWZ with the account's other such rows.

**Keeping threads.** :func:`update` threads the rows that have none yet, which sync calls after
each folder. It recomputes only the threads they touch: a row that is a copy of a message
already threaded, as after a move, takes its thread at once; the others are threaded with the
messages of every thread that names one of the IDs they carry or refer to, and of every thread
that names an ID those messages name, until no other thread does (``thread_mentions``, JWZ's
table of IDs, kept). JWZ takes no account of messages that share no ID, so that gives the same
threads as recomputing the account, which :func:`rethread` does.

Nothing here imports Textual (D6). Subjects are untrusted text (D20); nothing here shows them.

Typical usage example:

    update(cache, "work")  # As sync does after each folder.
    for each in thread([Message("a", "<a@x>"), Message("b", "<b@x>", ("<a@x>",))]):
        print([message.key for message in each.messages])  # ['a', 'b']
"""

import json
import logging
import re
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import NamedTuple

from mail_archive.core.db import transaction
from mail_archive.core.identity import normalize_message_id

logger = logging.getLogger(__name__)

#: The most IDs a message's References give it: its first, its root, and the nearest of the
#: rest. RFC 5322 lets a client cut a long References the same way, and a crafted one can't
#: cost more than this.
MAX_REFERENCES = 100

#: One ``<...>`` of a References or In-Reply-To field.
_BRACKETED = re.compile(r"<([^<>]*)>")

#: A reply's prefix on a subject: ``Re:``, ``RE[5]:``, ``Re: Re[4]: Re:``, in any letter case.
_REPLY = re.compile(r"\s*re(?:\s*\[\d+\])?\s*:", re.IGNORECASE)

#: The thread of a vault row ``v``, with its folder ``vf``: that of a server row that is its copy,
#: by identity, else by provenance, as state matches them (docs/PLAN.md §5.4); NULL when the
#: header cache has none that is threaded, as for mail that left the server before this cache.db
#: was made. Every row of a message has the message's thread, so whichever is found agrees.
VAULT_THREAD = """coalesce(
    (SELECT o.thread FROM server_messages o
        WHERE v.identity IS NOT NULL AND o.account = v.account AND o.identity = v.identity
            AND o.thread IS NOT NULL LIMIT 1),
    (SELECT o.thread FROM folders g JOIN server_messages o
            ON o.folder_id = g.id AND o.uidvalidity = v.uidvalidity AND o.uid = v.uid
        WHERE g.account = vf.account AND g.name = vf.name AND o.thread IS NOT NULL LIMIT 1)
)"""


# --- Threading ----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Message:
    """One message to thread.

    Attributes:
        key: What the caller knows it by: unique among the messages threaded together.
        message_id: Its Message-ID, as :func:`~mail_archive.core.identity.normalize_message_id`
            gives it, or None.
        references: The Message-IDs of its ancestors, oldest first, normalized the same way:
            :func:`parent_ids` of its References and In-Reply-To.
        subject: Its subject, for the subject fallback, or None. Untrusted text (D20).
        date: When it arrived, in Unix seconds, or None: it orders siblings and roots, and the
            messages as they are threaded.
    """

    key: str
    message_id: str | None
    references: tuple[str, ...] = ()
    subject: str | None = None
    date: int | None = None


@dataclass(eq=False, slots=True)
class Node:
    """A place in a thread: a message, or, at the top, the message that two or more replies
    answer which never arrived.

    Attributes:
        message: The message, or None for such a stand-in.
        children: The replies to it, by date.
    """

    message: Message | None
    children: list[Node] = field(default_factory=list)

    def walk(self) -> Iterator[Node]:
        """Every node from this one down, depth first, each before its replies.

        Yields:
            The nodes.
        """
        stack = [self]
        while stack:
            node = stack.pop()
            yield node
            stack.extend(reversed(node.children))


@dataclass(frozen=True, eq=False, slots=True)
class Thread:
    """One conversation, as JWZ found it.

    Attributes:
        root: Its first message, or the stand-in that holds its first messages.
        ids: Every Message-ID its messages carry or refer to.
    """

    root: Node
    ids: frozenset[str]

    @property
    def messages(self) -> tuple[Message, ...]:
        """Its messages, each before its replies, replies by date."""
        return tuple(node.message for node in self.root.walk() if node.message is not None)

    @property
    def started(self) -> int | None:
        """The earliest date among its messages, or None when none has one."""
        dates = [message.date for message in self.messages if message.date is not None]
        return min(dates, default=None)


class _Container:
    """JWZ's container: a message, or a place for one, linked to its parent and children."""

    __slots__ = ("children", "message", "parent")

    def __init__(self, message: Message | None = None) -> None:
        self.message = message
        self.parent: _Container | None = None
        # A dict keeps the children in order, and lets one be unlinked at once.
        self.children: dict[_Container, None] = {}


def _link(parent: _Container, child: _Container) -> None:
    """Make a container that has no parent a child of another."""
    child.parent = parent
    parent.children[child] = None


def _unlink(child: _Container) -> None:
    """Take a container out of its parent's children."""
    if child.parent is not None:
        del child.parent.children[child]
        child.parent = None


def _within(node: _Container, ancestor: _Container) -> bool:
    """Say whether a container is another one, or below it: walking up the parents, which never
    loop, ends at a root."""
    current: _Container | None = node
    while current is not None:
        if current is ancestor:
            return True
        current = current.parent
    return False


def _order(message: Message) -> tuple[bool, int, str]:
    """The order messages are threaded and sorted in: oldest first, undated last."""
    return (message.date is None, message.date or 0, message.key)


def thread(messages: Iterable[Message], *, subjects: bool = False) -> list[Thread]:
    """Thread messages with the JWZ algorithm, as the module docstring says.

    Args:
        messages: The messages. Their keys must differ.
        subjects: Join roots whose subjects are the same once ``Re:`` is set aside (step 5),
            for mail without References. Off by default (#10).

    Returns:
        The threads, oldest first: every message in exactly one.
    """
    ordered = sorted(messages, key=_order)
    table: dict[str, _Container] = {}
    loose: list[_Container] = []  # Messages without a Message-ID, and duplicates.
    for message in ordered:
        own = message.message_id
        container = table.get(own) if own is not None else None
        if container is not None and container.message is None:
            container.message = message
        elif own is not None and container is None:
            container = table[own] = _Container(message)
        else:
            # No Message-ID, or one another message holds already: a container of its own,
            # which no reference can reach (RFC 5256).
            container = _Container(message)
            loose.append(container)
        parent: _Container | None = None
        for reference in message.references:
            if reference == own:
                continue  # A message that names itself would be its own ancestor.
            found = table.get(reference)
            if found is None:
                found = table[reference] = _Container()
            if (
                parent is not None
                and found.parent is None
                and found is not parent
                and not (found.children and _within(parent, found))
            ):
                _link(parent, found)
            parent = found
        # The message's own References place it: under the last one, whatever an earlier
        # message's References said, unless that would make a loop.
        _unlink(container)
        if (
            parent is not None
            and parent is not container
            and not (container.children and _within(parent, container))
        ):
            _link(parent, container)
    roots = [each for each in (*table.values(), *loose) if each.parent is None]
    roots = _prune(roots)
    if subjects:
        roots = _join_by_subject(roots)
    threads = [_finish(root) for root in roots]
    return sorted(threads, key=_thread_order)


def _prune(roots: Sequence[_Container]) -> list[_Container]:
    """Prune empty containers (step 4): one with no children goes, and one with children gives
    way to them, but for one at the top with two or more, which stays to hold them together.

    Each root's containers are visited children first, without recursion.

    Returns:
        The roots that are left.
    """
    kept: list[_Container] = []
    for root in roots:
        visited: list[_Container] = []
        stack = [root]
        while stack:
            node = stack.pop()
            visited.append(node)
            stack.extend(node.children)
        for node in reversed(visited):  # Every container's children come before it.
            if node is root or node.message is not None:
                continue
            parent = node.parent
            if parent is None:
                continue
            if node.children:
                children = parent.children
                parent.children = {}
                for child in children:
                    if child is node:
                        for grandchild in node.children:
                            grandchild.parent = parent
                            parent.children[grandchild] = None
                    else:
                        parent.children[child] = None
                node.children = {}
                node.parent = None
            else:
                _unlink(node)
        if root.message is None:
            if not root.children:
                continue
            if len(root.children) == 1:
                (only,) = root.children
                _unlink(only)
                kept.append(only)
                continue
        kept.append(root)
    return kept


def base_subject(subject: str | None) -> tuple[str, bool]:
    """A subject with its reply prefixes set aside, as the subject fallback compares them.

    Args:
        subject: The subject, or None.

    Returns:
        What is left, case-folded with its white space run together; and whether it had a
        reply prefix.
    """
    text = subject or ""
    replied = False
    while True:
        found = _REPLY.match(text)
        if found is None:
            break
        text = text[found.end() :]
        replied = True
    return " ".join(text.split()).casefold(), replied


def _subject_of(root: _Container) -> tuple[str, bool]:
    """A root's subject, for step 5: its message's, else its first child's."""
    message = root.message
    if message is None and root.children:
        message = next(iter(root.children)).message
    return base_subject(message.subject if message is not None else None)


def _join_by_subject(roots: list[_Container]) -> list[_Container]:
    """Join roots with the same subject (step 5), as the description says.

    Returns:
        The roots that are left, with the stand-ins made to hold two of them.
    """
    table: dict[str, _Container] = {}
    for root in roots:
        subject, replied = _subject_of(root)
        if not subject:
            continue
        held = table.get(subject)
        if (
            held is None
            or (root.message is None and held.message is not None)
            or (_subject_of(held)[1] and not replied)
        ):
            table[subject] = root
    made: list[_Container] = []
    for root in roots:
        if root.parent is not None:
            continue  # Joined to another already.
        subject, replied = _subject_of(root)
        held = table.get(subject) if subject else None
        if held is None or held is root:
            continue
        if held.message is None and root.message is None:
            for child in list(root.children):
                _unlink(child)
                _link(held, child)
        elif held.message is None:
            _link(held, root)
        elif root.message is None:
            _link(root, held)
            table[subject] = root
        elif not _subject_of(held)[1] and replied:
            _link(held, root)
        elif _subject_of(held)[1] and not replied:
            _link(root, held)
            table[subject] = root
        else:
            stand_in = _Container()
            _link(stand_in, held)
            _link(stand_in, root)
            table[subject] = stand_in
            made.append(stand_in)
    return [
        each for each in (*roots, *made) if each.parent is None and (each.message or each.children)
    ]


def _finish(root: _Container) -> Thread:
    """Turn a root's containers into a thread: nodes with their replies by date, and the IDs its
    messages carry or refer to."""
    nodes: dict[_Container, Node] = {}
    visited: list[_Container] = []
    stack = [root]
    while stack:
        container = stack.pop()
        visited.append(container)
        nodes[container] = Node(container.message)
        stack.extend(container.children)
    earliest: dict[Node, tuple[bool, int, str]] = {}
    for container in reversed(visited):  # Children before their parents.
        node = nodes[container]
        node.children = sorted((nodes[child] for child in container.children), key=earliest.get)
        orders = [earliest[child] for child in node.children]
        if node.message is not None:
            orders.append(_order(node.message))
        earliest[node] = min(orders, default=(True, 0, ""))
    top = nodes[root]
    ids: set[str] = set()
    for node in top.walk():
        if node.message is not None:
            if node.message.message_id is not None:
                ids.add(node.message.message_id)
            ids.update(node.message.references)
    return Thread(top, frozenset(ids))


def _thread_order(each: Thread) -> tuple[bool, int, str]:
    """The order threads are listed in: by their first message, as messages are threaded."""
    first = min(each.messages, key=_order)
    return _order(first)


def parent_ids(references: str | None, in_reply_to: str | None) -> tuple[str, ...]:
    """Read the Message-IDs of a message's ancestors, oldest first, as JWZ takes them.

    They are the IDs in its References, then the first ID in its In-Reply-To, unless that is the
    last of them already: some clients put the parent only there. Only ``<...>`` counts as an
    ID, since In-Reply-To may hold any text, such as a name and a date. Each is normalized as
    :func:`~mail_archive.core.identity.normalize_message_id` does, an empty one is left out, and
    so is the second of the same ID twice in a row. Past :data:`MAX_REFERENCES`, the first is
    kept with the nearest of the rest.

    Args:
        references: The References field as written, unfolded, or None.
        in_reply_to: The In-Reply-To field as written, or None.

    Returns:
        The IDs.
    """
    found: list[str] = []
    for match in _BRACKETED.finditer(references or ""):
        normalized = normalize_message_id(f"<{match.group(1)}>")
        if normalized is not None and (not found or found[-1] != normalized):
            found.append(normalized)
    for match in _BRACKETED.finditer(in_reply_to or ""):
        normalized = normalize_message_id(f"<{match.group(1)}>")
        if normalized is not None:
            if not found or found[-1] != normalized:
                found.append(normalized)
            break
    if len(found) > MAX_REFERENCES:
        found = [found[0], *found[-(MAX_REFERENCES - 1) :]]
    return tuple(found)


# --- Thread ids in the header cache --------------------------------------------------------------


@dataclass(frozen=True, slots=True, order=True)
class ThreadKey:
    """A conversation's thread id, qualified by its account.

    Attributes:
        account: The account id.
        thread: The id in ``cache.db``'s ``threads``.
    """

    account: str
    thread: int


class _Row(NamedTuple):
    """What threading reads of a header cache row."""

    id: int
    identity: str | None
    message_id: str | None
    gm_thrid: int | None
    in_reply_to: str | None
    refs: str | None
    subject: str | None
    internal_date: int | None
    date: int | None
    unreadable: bool
    thread: int | None


_COLUMNS = (
    "id, identity, message_id, gm_thrid, in_reply_to, refs, subject, internal_date, date, "
    "unreadable_headers, thread"
)


def _read_rows(cache: sqlite3.Connection, where: str, *params: object) -> list[_Row]:
    """Read the rows that meet a condition."""
    statement = f"SELECT {_COLUMNS} FROM server_messages WHERE {where} ORDER BY id"  # noqa: S608
    return [_Row(*row[:9], bool(row[9]), row[10]) for row in cache.execute(statement, params)]


def _json(values: Iterable[int] | Iterable[str]) -> str:
    """Write values as a JSON array, for ``json_each()``."""
    return json.dumps(sorted(set(values)))


def _key(row: _Row) -> str:
    """What JWZ knows a row's message by: its identity, which its copies share, else the row."""
    return row.identity if row.identity is not None else f"row:{row.id}"


def _date(rows: Iterable[_Row]) -> int | None:
    """The earliest INTERNALDATE of some rows of a message, else their earliest Date header."""
    group = list(rows)
    received = [row.internal_date for row in group if row.internal_date is not None]
    if received:
        return min(received)
    claimed = [row.date for row in group if row.date is not None]
    return min(claimed, default=None)


def _messages(rows: Iterable[_Row]) -> tuple[list[Message], dict[str, list[_Row]]]:
    """Make one message to thread of each identity among some rows, and one of each row that
    has none.

    Returns:
        The messages, and each one's rows by its key.
    """
    groups: dict[str, list[_Row]] = {}
    for row in rows:
        groups.setdefault(_key(row), []).append(row)
    messages = []
    for key, group in groups.items():
        # A header row says what a minimal row can't: its References and its subject.
        best = next((row for row in group if not row.unreadable), group[0])
        message = Message(
            key=key,
            message_id=best.message_id,
            references=parent_ids(best.refs, best.in_reply_to),
            subject=best.subject,
            date=_date(group),
        )
        messages.append(message)
    return messages, groups


@dataclass(frozen=True, slots=True)
class Threaded:
    """What :func:`update` or :func:`rethread` did.

    Attributes:
        rows: How many rows it gave a thread, or another one.
        threads: How many threads it worked out with JWZ, the ones it recomputed included.
    """

    rows: int = 0
    threads: int = 0


def update(cache: sqlite3.Connection, account: str) -> Threaded:
    """Thread the rows of an account that have no thread yet, recomputing only the threads they
    touch, in one transaction (the module docstring says how).

    Args:
        cache: The header cache, in autocommit mode with no transaction open.
        account: The account id.

    Returns:
        What it did.
    """
    with transaction(cache):
        done = _update(cache, account)
    if done.rows:
        logger.debug(
            "threaded %d rows of %s into conversations, %d of them worked out again",
            done.rows,
            account,
            done.threads,
        )
    return done


def _update(cache: sqlite3.Connection, account: str) -> Threaded:
    """Do what :func:`update` says, in its transaction."""
    unthreaded = _read_rows(cache, "account = ? AND thread IS NULL", account)
    if not unthreaded:
        return Threaded()
    changed = _by_gmail(cache, account, [row for row in unthreaded if row.gm_thrid is not None])
    rest = [row for row in unthreaded if row.gm_thrid is None]
    if not rest:
        return Threaded(changed)
    threads = _copies(cache, account, rest)
    moved = [row for row in rest if row.id in threads]
    changed += _write_rows(cache, [(threads[row.id], row.id) for row in moved])
    left = [row for row in rest if row.id not in threads]
    if not left:
        return Threaded(changed)
    # Every thread that names an ID the new rows name, and every thread that names an ID those
    # threads' messages name, until no other thread does: JWZ's result for them depends on
    # nothing else.
    seeds = _threads_of_identities(cache, account, left)
    messages, _ = _messages(left)
    involved = seeds | _naming(cache, account, _ids_of(messages))
    members: list[_Row] = []
    seen: set[int] = set()
    while fresh := involved - seen:
        seen |= fresh
        loaded = _read_rows(
            cache,
            "thread IN (SELECT value FROM json_each(?)) AND gm_thrid IS NULL",
            _json(fresh),
        )
        members += loaded
        involved |= _naming(cache, account, _ids_of(_messages(loaded)[0]))
    result = _rethread(cache, account, [*members, *left], seen)
    return Threaded(changed + result.rows, result.threads)


def rethread(cache: sqlite3.Connection, account: str) -> Threaded:
    """Thread every row of an account again, in one transaction, keeping thread ids where JWZ
    finds the same threads: what :func:`update` saves a sync from doing.

    Args:
        cache: The header cache, in autocommit mode with no transaction open.
        account: The account id.

    Returns:
        What it did.
    """
    with transaction(cache):
        rows = _read_rows(cache, "account = ?", account)
        changed = _by_gmail(cache, account, [row for row in rows if row.gm_thrid is not None])
        others = [row for row in rows if row.gm_thrid is None]
        known = {
            thread_id
            for (thread_id,) in cache.execute(
                "SELECT id FROM threads WHERE account = ? AND gm_thrid IS NULL", (account,)
            )
        }
        result = _rethread(cache, account, others, known)
        cache.execute(
            "DELETE FROM threads WHERE account = ? AND NOT EXISTS ("
            "SELECT 1 FROM server_messages WHERE thread = threads.id)",
            (account,),
        )
        return Threaded(changed + result.rows, result.threads)


def _ids_of(messages: Iterable[Message]) -> set[str]:
    """Every Message-ID some messages carry or refer to."""
    found: set[str] = set()
    for message in messages:
        if message.message_id is not None:
            found.add(message.message_id)
        found.update(message.references)
    return found


def _naming(cache: sqlite3.Connection, account: str, ids: Iterable[str]) -> set[int]:
    """The threads whose messages carry or refer to any of some Message-IDs."""
    listed = list(ids)
    if not listed:
        return set()
    return {
        thread_id
        for (thread_id,) in cache.execute(
            "SELECT DISTINCT thread FROM thread_mentions WHERE account = ? "
            "AND message_id IN (SELECT value FROM json_each(?))",
            (account, _json(listed)),
        )
    }


def _threads_of_identities(
    cache: sqlite3.Connection, account: str, rows: Sequence[_Row]
) -> set[int]:
    """The threads of the messages that some rows are copies of, by identity."""
    identities = [row.identity for row in rows if row.identity is not None]
    if not identities:
        return set()
    return {
        thread_id
        for (thread_id,) in cache.execute(
            "SELECT DISTINCT s.thread FROM server_messages s JOIN threads t ON t.id = s.thread "
            "WHERE s.account = ? AND s.identity IN (SELECT value FROM json_each(?)) "
            "AND t.gm_thrid IS NULL",
            (account, _json(identities)),
        )
    }


def _copies(cache: sqlite3.Connection, account: str, rows: Sequence[_Row]) -> dict[int, int]:
    """Find the rows that are copies of a message already threaded, with its thread.

    A copy takes its message's thread at once, as after a move, when that thread is Gmail's, or
    when the copy adds nothing to what threaded it: it is a minimal row, or a header row of the
    message is threaded already. Any other copy goes through JWZ with the message's thread.

    Returns:
        Each such row's thread, by its id.
    """
    identities = {row.identity for row in rows if row.identity is not None}
    if not identities:
        return {}
    known: dict[str, tuple[int, bool, bool]] = {}
    for identity, thread_id, gmail, header in cache.execute(
        """
        SELECT s.identity, s.thread, t.gm_thrid IS NOT NULL, max(s.unreadable_headers = 0)
        FROM server_messages s JOIN threads t ON t.id = s.thread
        WHERE s.account = ? AND s.identity IN (SELECT value FROM json_each(?))
        GROUP BY s.identity, s.thread
        ORDER BY s.identity, s.thread
        """,
        (account, _json(identities)),
    ):
        known.setdefault(identity, (thread_id, bool(gmail), bool(header)))
    found: dict[int, int] = {}
    for row in rows:
        if row.identity is None or row.identity not in known:
            continue
        thread_id, gmail, header = known[row.identity]
        if gmail or row.unreadable or header:
            found[row.id] = thread_id
    return found


def _by_gmail(cache: sqlite3.Connection, account: str, rows: Sequence[_Row]) -> int:
    """Thread Gmail rows by their X-GM-THRID, each conversation keeping its thread's id.

    Returns:
        How many rows changed thread.
    """
    if not rows:
        return 0
    by_thrid: dict[int, list[_Row]] = {}
    for row in rows:
        if row.gm_thrid is not None:
            by_thrid.setdefault(row.gm_thrid, []).append(row)
    assigned: list[tuple[int, int]] = []
    for thrid, group in by_thrid.items():
        started = _date(group)
        found = cache.execute(
            "SELECT id, started FROM threads WHERE account = ? AND gm_thrid = ?", (account, thrid)
        ).fetchone()
        if found is None:
            (thread_id,) = cache.execute(
                "INSERT INTO threads (account, gm_thrid, started) VALUES (?, ?, ?) RETURNING id",
                (account, thrid, started),
            ).fetchone()
        else:
            thread_id, before = found
            if started is not None and (before is None or started < before):
                cache.execute("UPDATE threads SET started = ? WHERE id = ?", (started, thread_id))
        assigned += [(thread_id, row.id) for row in group if row.thread != thread_id]
    return _write_rows(cache, assigned)


def _write_rows(cache: sqlite3.Connection, assigned: Sequence[tuple[int, int]]) -> int:
    """Give rows their threads: each ``(thread, row id)``.

    Returns:
        How many rows changed.
    """
    if assigned:
        cache.executemany("UPDATE server_messages SET thread = ? WHERE id = ?", assigned)
    return len(assigned)


def _rethread(
    cache: sqlite3.Connection, account: str, rows: Sequence[_Row], before: set[int]
) -> Threaded:
    """Thread rows with JWZ, and write what it finds, keeping ids where it can.

    The rows are every row of the threads in ``before``, and any rows without a thread. Each
    thread JWZ finds takes the id of the oldest of the threads its messages had, by their
    ``started``, that no older thread found took first; failing that, of the oldest that named
    one of its messages' own Message-IDs, as a message threaded again alone, after its headers
    were read again, takes its own thread back; or a new one. The ids it leaves are removed,
    and every thread's IDs are written again.

    Args:
        cache: The header cache, in a transaction.
        account: The account id.
        rows: The rows.
        before: The threads they had.

    Returns:
        What it did.
    """
    messages, groups = _messages(rows)
    threads = thread(messages)
    started: dict[int, int | None] = {}
    named: dict[str, set[int]] = {}
    if before:
        started = dict(
            cache.execute(
                "SELECT id, started FROM threads WHERE id IN (SELECT value FROM json_each(?))",
                (_json(before),),
            ).fetchall()
        )
        for message_id, thread_id in cache.execute(
            "SELECT message_id, thread FROM thread_mentions "
            "WHERE thread IN (SELECT value FROM json_each(?))",
            (_json(before),),
        ):
            named.setdefault(message_id, set()).add(thread_id)

    def oldest(candidates: set[int]) -> int:
        """The candidate whose root is oldest, by its ``started``, then its id."""
        return min(candidates, key=lambda each: (started[each] is None, started[each] or 0, each))

    # The threads whose messages had threads claim them first, oldest first, so that a message
    # with no thread of its own can't take one from them.
    chosen: dict[int, int] = {}
    claimed: set[int] = set()
    for number, found in enumerate(threads):
        had = {
            row.thread
            for message in found.messages
            for row in groups[message.key]
            if row.thread is not None and row.thread in started
        } - claimed
        if had:
            chosen[number] = oldest(had)
            claimed.add(chosen[number])
    for number, found in enumerate(threads):
        if number in chosen:
            continue
        had = {
            thread_id
            for message in found.messages
            if message.message_id is not None
            for thread_id in named.get(message.message_id, ())
            if thread_id in started
        } - claimed
        if had:
            chosen[number] = oldest(had)
            claimed.add(chosen[number])
    assigned: list[tuple[int, int]] = []
    mentions: list[tuple[str, str, int]] = []
    for number, found in enumerate(threads):
        if number in chosen:
            thread_id = chosen[number]
            cache.execute("UPDATE threads SET started = ? WHERE id = ?", (found.started, thread_id))
        else:
            (thread_id,) = cache.execute(
                "INSERT INTO threads (account, started) VALUES (?, ?) RETURNING id",
                (account, found.started),
            ).fetchone()
            claimed.add(thread_id)
        assigned += [
            (thread_id, row.id)
            for message in found.messages
            for row in groups[message.key]
            if row.thread != thread_id
        ]
        mentions += [(account, message_id, thread_id) for message_id in sorted(found.ids)]
    changed = _write_rows(cache, assigned)
    left = sorted(set(started) - claimed)
    if left:
        cache.execute(
            "DELETE FROM threads WHERE id IN (SELECT value FROM json_each(?))", (_json(left),)
        )
    if claimed:
        cache.execute(
            "DELETE FROM thread_mentions WHERE thread IN (SELECT value FROM json_each(?))",
            (_json(claimed),),
        )
    cache.executemany(
        "INSERT INTO thread_mentions (account, message_id, thread) VALUES (?, ?, ?)", mentions
    )
    return Threaded(changed, len(threads))


def thread_of(cache: sqlite3.Connection, row_id: int) -> ThreadKey | None:
    """Find a header cache row's conversation.

    Args:
        cache: The header cache.
        row_id: The row, in ``server_messages``.

    Returns:
        Its thread, or None when it has none yet or is gone.
    """
    found = cache.execute(
        "SELECT account, thread FROM server_messages WHERE id = ? AND thread IS NOT NULL",
        (row_id,),
    ).fetchone()
    return None if found is None else ThreadKey(*found)
