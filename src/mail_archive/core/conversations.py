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
by that alone, never by JWZ, and its thread keeps the X-GM-THRID beside its id
(:func:`_by_gmail`). A row whose headers sync couldn't read has it too, as the minimal fetch
reads it (#242), and so does a vault copy whose X-GM-THRID ``vault.db`` records (#157, below).
A row without one, as such a row whose X-GM-THRID couldn't be read, takes the thread of the
message's other rows, or goes through JWZ with the account's other such rows. A row that
leaves JWZ's threads for Gmail's, as a minimal row does once the minimal fetch reads its
X-GM-THRID, has the JWZ threads it was in worked out again without it.

**Minimal rows** (#136), whose header rows sync couldn't read, thread by what the minimal fetch
reads of the message: its header's In-Reply-To, References and Date, and on Gmail its
X-GM-THRID, kept beside the row (cache migrations 0010 and 0011). So a reply joins the
conversation it answers at once, rather than once the daily retry reads its header row, which
then takes over and gives it the same thread. One whose header names no ID that can be read
threads by its Message-ID alone, as every minimal row did before. A minimal row cached before
the minimal fetch read all of that gets it when the daily retry fetches it again (#242).

**Keeping threads.** :func:`update` threads the rows that have none yet, which sync calls after
each folder. It recomputes only the threads they touch: a row that is a copy of a message
already threaded, as after a move, takes its thread at once; the others are threaded with the
messages of every thread that names one of the IDs they carry or refer to, and of every thread
that names an ID those messages name, until no other thread does (``thread_mentions``, JWZ's
table of IDs, kept). JWZ takes no account of messages that share no ID, so that gives the same
threads as recomputing the account, which :func:`rethread` does. It threads :data:`THREAD_BATCH`
rows, and as many vault copies, a transaction (#241), each batch as if it were all that had
arrived, which gives the same threads again, so that a big folder's threading holds
``cache.db``'s write lock, which an opened message's indexing waits for, no longer at a time than
a sync's batch of new header rows does.

**Mail only in the vault** (#103). A vault copy whose message the header cache has no row for,
by identity or provenance, as one that left the server before this ``cache.db`` was made, is
threaded by the Message-ID, References and In-Reply-To of its own file, which its row of
``bodies`` keeps once indexing has read it (migration 0008), so ``cache.db`` stays disposable
(D8). That row is threaded with the account's other messages, and carries its thread: copies
with one Message-ID are one message, as are a copy and the header cache's rows whose message
has its Message-ID, so that JWZ never takes a copy for a duplicate of mail it is a copy of. The
first update once indexing has read it threads it, after a sync's folder or the TUI's indexing
(:func:`update_indexed`), but only once the account has had a complete sweep (``_SWEPT``):
until then the header cache can't tell it from a copy of mail in a folder not synced yet. A
copy's thread is its server copies', else its own row's (:data:`VAULT_THREAD`), which a
statement that reads it more than once works out once per row (:data:`VAULT_THREAD_TABLE`,
#160); :func:`own_copies` goes the other way, from a thread's rows of ``bodies`` to such
copies, for the list, a conversation's messages and ``is:needs-reply`` (#159). Once a sync
writes a row of its message, that row is threaded in the copy's place, and the thread it leaves
is worked out again without it, if JWZ made it.

**On Gmail** (#157), a conversation isn't JWZ's, and a file's headers don't carry its
X-GM-THRID; but ``vault.db`` records it for each copy archived since it kept it, and for an
older one once an archive has filled it in from a ``cache.db`` that saw the message, and
indexing keeps it in the copy's row of ``bodies`` (cache migration 0012). Such a copy is
threaded by it alone, as the header cache's Gmail rows are: into Gmail's conversation, with
the mail of it still on Gmail, and with the other copies of a conversation that has left
Gmail whole. A copy whose X-GM-THRID nothing recorded, as one whose message left Gmail before
any ``cache.db`` that saw it, threads by its own file's headers with the others like it, and
with the rows Gmail gives no X-GM-THRID. One that gets its X-GM-THRID later leaves the JWZ
thread it was in, which is worked out again without it. Like any copy, it is in the thread its
row of ``bodies`` has, so nothing that reads a copy's thread changes for it.

**A retired account** (D7, #116) waits for no sweep: nothing syncs it, so none will ever come,
and with a new ``cache.db``, which has no row of its mail at all, its copies would never thread.
:func:`update`, :func:`update_indexed` and :func:`rethread` (#224) take which ids are retired,
since this module never reads the config file, and thread such an account's copies by their own
files right away. An id the file lists again is threaded as any other account's, and once a sync
writes rows of its mail, those rows take the copies' place, as they do for any copy.

Nothing here imports Textual (D6). Subjects and headers are untrusted text (D20); nothing here
shows them.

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
from mail_archive.core.state import VAULT_SCHEMA

logger = logging.getLogger(__name__)

#: The most IDs a message's References give it: its first, its root, and the nearest of the
#: rest. RFC 5322 lets a client cut a long References the same way, and a crafted one can't
#: cost more than this.
MAX_REFERENCES = 100

#: The most rows of the header cache, and the most vault copies' rows of ``bodies``, that one of
#: :func:`update`'s transactions threads (#241): as many as a sync's batch of new header rows
#: (``sync.DEFAULT_BATCH_SIZE``). Threaded a folder at a time, the lock bench's sync of 50,000
#: messages held ``cache.db``'s write lock 1.4 to 1.7 s at the longest on CI's runners; a batch
#: at a time, 18 to 22 ms at the median and 96 ms at the longest. On a Mac a folder of 100,000
#: held it 16.9 s in one transaction, and 59 ms at the longest a batch at a time, 4.1 s of
#: threading in all.
THREAD_BATCH = 500

#: One ``<...>`` of a References or In-Reply-To field.
_BRACKETED = re.compile(r"<([^<>]*)>")

#: A reply's prefix on a subject: ``Re:``, ``RE[5]:``, ``Re: Re[4]: Re:``, in any letter case.
_REPLY = re.compile(r"\s*re(?:\s*\[\d+\])?\s*:", re.IGNORECASE)


def server_copies_thread(v: str = "v", vf: str = "vf") -> str:
    """Build the thread of a vault row by its server copies: that of a header cache row that is
    its copy, by identity, else by provenance, as state matches them (docs/PLAN.md §5.4). Every
    row of a message has the message's thread, so whichever is found agrees.

    Args:
        v: The vault row's alias.
        vf: Its folder's alias.

    Returns:
        An SQL expression over ``v`` and ``vf``: NULL when the header cache has no such row that
        is threaded, as for mail that left the server before this cache.db was made.
    """
    return f"""coalesce(
    (SELECT o.thread FROM server_messages o
        WHERE {v}.identity IS NOT NULL AND o.account = {v}.account AND o.identity = {v}.identity
            AND o.thread IS NOT NULL LIMIT 1),
    (SELECT o.thread FROM folders g JOIN server_messages o
            ON o.folder_id = g.id AND o.uidvalidity = {v}.uidvalidity AND o.uid = {v}.uid
        WHERE g.account = {vf}.account AND g.name = {vf}.name AND o.thread IS NOT NULL LIMIT 1)
)"""  # noqa: S608 - built from constants


def own_thread(v: str = "v", vf: str = "vf") -> str:
    """Build the thread of a vault row by its own file (#103): that of its row of ``bodies``,
    by its key (:class:`~mail_archive.core.search.BodyKey`), which one lookup of the key's own
    index finds.

    Args:
        v: The vault row's alias.
        vf: Its folder's alias.

    Returns:
        An SQL expression over ``v`` and ``vf``: NULL until its body is indexed and threaded,
        and for a copy whose message the header cache has rows for.
    """
    where = f"ob.account = {v}.account AND"
    return f"""CASE
    WHEN {v}.identity IS NOT NULL THEN (
        SELECT ob.thread FROM bodies ob WHERE {where} ob.identity = {v}.identity
    )
    WHEN {vf}.name IS NOT NULL AND {v}.uid IS NOT NULL THEN (
        SELECT ob.thread FROM bodies ob WHERE {where} ob.folder = {vf}.name
            AND ob.uidvalidity = {v}.uidvalidity AND ob.uid = {v}.uid
    )
    ELSE (SELECT ob.thread FROM bodies ob WHERE {where} ob.sha256 = {v}.sha256)
END"""  # noqa: S608 - built from constants


#: The thread of a vault row ``v``, with its folder ``vf``: its server copies'
#: (:func:`server_copies_thread`), else its own file's (:func:`own_thread`), as for mail that
#: left the server before this cache.db was made (#103); NULL while it has neither. On Gmail,
#: a copy threaded by its X-GM-THRID has that thread in its row of ``bodies`` too (#157), so
#: it needs no term of its own here.
VAULT_THREAD = f"coalesce({server_copies_thread()}, {own_thread()})"

#: :data:`VAULT_THREAD` as a table of one row, its ``value``, NULL too, for a statement that
#: reads a vault row's thread more than once, as the list's leader and key do (#160): joined
#: after ``v`` and ``vf``, or read from in a subquery of them. SQLite works a subquery out again
#: at each place a statement holds it, and has no LATERAL join, but it reads a table-valued
#: function's argument once for each row the function is joined to.
VAULT_THREAD_TABLE = f"json_each(json_array({VAULT_THREAD}))"


def own_copies(columns: str, where: str, *, b: str = "b", v: str = "v", vf: str = "vf") -> str:
    """Build a statement over the vault copies threaded by their own files (#103): from the
    rows of ``bodies`` that meet a condition to the copies whose key each is
    (:class:`~mail_archive.core.search.BodyKey`).

    It is a compound SELECT, one for each kind of key, each reading from the body to its copies
    (CROSS JOIN, which SQLite never reorders) through the key's own index: the copies of its
    identity; a copy without one, by the folder, UIDVALIDITY and UID it was archived from; else
    by its bytes' sha256. A copy with a threaded server copy is left out: its thread is that
    copy's (:data:`VAULT_THREAD`).

    Args:
        columns: What each SELECT gives.
        where: What a body and its copy meet besides.
        b: The body's alias.
        v: The copy's alias.
        vf: Its folder's alias.

    Returns:
        The statement.
    """
    own = f"{server_copies_thread(v, vf)} IS NULL"
    ways = (
        (
            f"""CROSS JOIN {VAULT_SCHEMA}.messages {v}
                ON {v}.account = {b}.account AND {v}.identity = {b}.identity
            CROSS JOIN {VAULT_SCHEMA}.folders {vf} ON {vf}.id = {v}.folder_id""",
            f"{b}.identity IS NOT NULL",
        ),
        (
            f"""CROSS JOIN {VAULT_SCHEMA}.folders {vf}
                ON {vf}.account = {b}.account AND {vf}.name = {b}.folder
            CROSS JOIN {VAULT_SCHEMA}.messages {v} ON {v}.folder_id = {vf}.id
                AND {v}.uidvalidity = {b}.uidvalidity AND {v}.uid = {b}.uid""",
            f"{b}.folder IS NOT NULL AND {v}.identity IS NULL",
        ),
        (
            f"""CROSS JOIN {VAULT_SCHEMA}.messages {v}
                ON {v}.account = {b}.account AND {v}.sha256 = {b}.sha256
            CROSS JOIN {VAULT_SCHEMA}.folders {vf} ON {vf}.id = {v}.folder_id""",
            f"{b}.sha256 IS NOT NULL AND {v}.identity IS NULL "
            f"AND ({vf}.name IS NULL OR {v}.uid IS NULL)",
        ),
    )
    return "\nUNION ALL\n".join(
        f"SELECT {columns} FROM bodies {b} {joins} WHERE {key} AND {where} AND {own}"  # noqa: S608
        for joins, key in ways
    )


#: That a row ``b`` of ``bodies`` is a copy of a message the header cache has rows for, threaded
#: or not: by identity, or by where it was fetched from, the ways :func:`server_copies_thread`
#: finds a vault copy's rows. Its vault copies are in those rows' thread, and it is never
#: threaded itself, so that JWZ never sees its message twice.
_COVERED = """(EXISTS (
    SELECT 1 FROM server_messages s
    WHERE b.identity IS NOT NULL AND s.account = b.account AND s.identity = b.identity
) OR EXISTS (
    SELECT 1 FROM folders g JOIN server_messages s
        ON s.folder_id = g.id AND s.uidvalidity = b.uidvalidity AND s.uid = b.uid
    WHERE b.folder IS NOT NULL AND g.account = b.account AND g.name = b.folder
))"""

#: That the account of a row ``b`` of ``bodies`` has had a complete sweep, in some sync: from
#: then on the header cache has a row of every message its server had, gone since or not, so a
#: vault copy it has none for is mail only in the vault. Before it, as with a new cache.db, a
#: copy whose message is in a folder not synced yet looks the same, so the copies wait for it,
#: rather than be threaded alone, then again once that folder is synced. Nothing clears it.
_SWEPT = """EXISTS (
    SELECT 1 FROM accounts a WHERE a.id = b.account AND a.last_complete_sweep IS NOT NULL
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
    """What threading reads of a header cache row, or of a vault copy's row of ``bodies``."""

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
    #: A row of ``bodies``: vault copies threaded by their own file's headers (#103), or on
    #: Gmail by the X-GM-THRID ``vault.db`` records for them, its ``gm_thrid`` (#157).
    body: bool = False


#: A header cache row's X-GM-THRID, Gmail's conversation: a header row's own, else what the
#: minimal fetch read of it for a minimal row (#242), which keeps it in a column of its own,
#: since 0002 keeps its gm_thrid NULL (cache migration 0011).
_GM_THRID = "coalesce(gm_thrid, minimal_gm_thrid)"

#: What threading reads of a header cache row. A minimal row's In-Reply-To, References and Date
#: are what its own header says (#136), and its X-GM-THRID what the minimal fetch read (#242),
#: kept in columns of their own, since a minimal row leaves a header row's NULL (cache
#: migrations 0002, 0010 and 0011); a header row leaves its own NULL.
_COLUMNS = (
    f"id, identity, message_id, {_GM_THRID}, coalesce(in_reply_to, minimal_in_reply_to), "
    "coalesce(refs, minimal_refs), subject, internal_date, coalesce(date, minimal_date), "
    "unreadable_headers, thread"
)


def _read_rows(
    cache: sqlite3.Connection, where: str, *params: object, limit: int | None = None
) -> list[_Row]:
    """Read the rows that meet a condition, by id: at most ``limit`` of them, if given."""
    statement = f"SELECT {_COLUMNS} FROM server_messages WHERE {where} ORDER BY id"  # noqa: S608
    if limit is not None:
        statement, params = f"{statement} LIMIT ?", (*params, limit)
    return [_Row(*row[:9], bool(row[9]), row[10]) for row in cache.execute(statement, params)]


def _read_bodies(
    cache: sqlite3.Connection, where: str, *params: object, limit: int | None = None
) -> list[tuple[_Row, bool]]:
    """Read the rows of ``bodies``, ``b``, that meet a condition, by id, as rows to thread: at
    most ``limit`` of them, if given.

    Returns:
        Each, with whether it is a copy of a message the header cache has rows for
        (:data:`_COVERED`), which isn't threaded on its own.
    """
    statement = f"""
        SELECT b.id, b.identity, b.message_id, b.gm_thrid, b.in_reply_to, b.refs, b.subject,
            b.date, b.thread, {_COVERED}
        FROM bodies b WHERE {where} ORDER BY b.id
        """  # noqa: S608 - built from constants
    if limit is not None:
        statement, params = f"{statement} LIMIT ?", (*params, limit)
    found = []
    for each in cache.execute(statement, params):
        *values, covered = each
        row_id, identity, message_id, gm_thrid, in_reply_to, refs, subject, date, thread = values
        row = _Row(
            id=row_id,
            identity=identity,
            message_id=message_id,
            gm_thrid=gm_thrid,  # What vault.db records for the copy, on Gmail (#157).
            in_reply_to=in_reply_to,
            refs=refs,
            subject=subject,
            internal_date=None,  # A body's date is its Date header's, the sender's claim (D18).
            date=date,
            unreadable=False,
            thread=thread,
            body=True,
        )
        found.append((row, bool(covered)))
    return found


def _json(values: Iterable[int] | Iterable[str]) -> str:
    """Write values as a JSON array, for ``json_each()``."""
    return json.dumps(sorted(set(values)))


def _key(row: _Row) -> str:
    """What JWZ knows a row's message by: its identity, which its copies share, else the row.

    Vault copies with one Message-ID are one message, whatever their identities, as a copy
    under a key that changed since its body was indexed, after ``rebuild-index``, is.
    """
    if row.body:
        if row.message_id is not None:
            return f"msgid:{row.message_id}"
        return row.identity if row.identity is not None else f"body:{row.id}"
    return row.identity if row.identity is not None else f"row:{row.id}"


def _best(group: Sequence[_Row]) -> _Row:
    """The row of a message whose headers thread it: a header row, which says what a minimal
    row can't, its subject, else the first row. A minimal row's own header says its References
    and In-Reply-To (#136), as every other row of the message would."""
    return next((row for row in group if not row.unreadable), group[0])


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

    Vault copies threaded by their own files (#103) are one message for each Message-ID, and
    are the message of the header cache's rows that hold it, when some rows do: JWZ would take
    them for a duplicate, which, dated by its Date header before the rows' INTERNALDATE, would
    take the message's replies from it. They join the message that JWZ takes first, the one it
    would give the ID to.

    Returns:
        The messages, and each one's rows by its key.
    """
    groups: dict[str, list[_Row]] = {}
    for row in rows:
        groups.setdefault(_key(row), []).append(row)
    holders: dict[str, tuple[tuple[bool, int, str], str]] = {}
    for key, group in groups.items():
        held = _best(group)
        if not held.body and held.message_id is not None:
            date = _date(group)
            order = (date is None, date or 0, key)
            first = holders.get(held.message_id)
            if first is None or order < first[0]:
                holders[held.message_id] = (order, key)
    for key in [key for key, group in groups.items() if group[0].body]:
        message_id = groups[key][0].message_id
        holder = holders.get(message_id) if message_id is not None else None
        if holder is not None:
            groups[holder[1]] += groups.pop(key)
    messages = []
    for key, group in groups.items():
        best = _best(group)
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
        threads: How many threads it worked out with JWZ, the ones it recomputed included: a
            thread that two of :func:`update`'s batches work out counts twice.
        copies: How many vault copies' rows of ``bodies`` it gave a thread, another one, or
            none, as their messages' rows came (#103).
    """

    rows: int = 0
    threads: int = 0
    copies: int = 0


def update(cache: sqlite3.Connection, account: str, *, retired: bool = False) -> Threaded:
    """Thread the rows of an account that have no thread yet, and the vault copies indexed
    since the last update once the account has had a complete sweep, recomputing only the
    threads they touch (the module docstring says how).

    They are threaded a batch at a time, oldest first: :data:`THREAD_BATCH` rows and as many
    copies a transaction, so that ``cache.db``'s write lock, which an opened message's indexing
    waits for, is held no longer at a time than a sync's batch of new header rows holds it
    (#241). Each batch is threaded as if it were all that had arrived since the last, which
    gives the threads one transaction would. A read between two of them finds the rows of the
    batches before in their threads, and the rest in none yet, each a conversation of its own,
    as between a sync's batch of header rows and its folder's update. A row or copy that
    another connection's write sets waiting after its batch has passed waits for the next
    update.

    Args:
        cache: The header cache, in autocommit mode with no transaction open.
        account: The account id.
        retired: The account is retired (D7): no sweep of it will ever come, and nothing will
            sync it, so its copies are threaded by their own files without waiting for one
            (``_SWEPT``). The caller, which knows what the config file lists, says so; an id
            the file lists again is threaded as any other account's.

    Returns:
        What it did.
    """
    swept = "1" if retired else _SWEPT  # A retired account's sweep never comes (D7).
    done = Threaded()
    row_after = copy_after = 0
    while True:
        with transaction(cache):
            unthreaded = _read_rows(
                cache,
                "account = ? AND thread IS NULL AND id > ?",
                account,
                row_after,
                limit=THREAD_BATCH,
            )
            indexed = _read_bodies(
                cache,
                f"b.account = ? AND b.to_thread = 1 AND {swept} AND b.id > ?",
                account,
                copy_after,
                limit=THREAD_BATCH,
            )
            batch = _update(cache, account, unthreaded, indexed, retired=retired)
        done = Threaded(
            done.rows + batch.rows, done.threads + batch.threads, done.copies + batch.copies
        )
        if len(unthreaded) < THREAD_BATCH and len(indexed) < THREAD_BATCH:
            break
        if unthreaded:
            row_after = unthreaded[-1].id
        if indexed:
            copy_after = indexed[-1][0].id
    if done.rows or done.copies:
        logger.debug(
            "threaded %d rows of %s, and %d of its archived messages, into conversations; "
            "%d worked out again",
            done.rows,
            account,
            done.copies,
            done.threads,
        )
    return done


def update_indexed(cache: sqlite3.Connection, *, retired: Iterable[str] = ()) -> Threaded:
    """Thread the vault copies indexed since the last update, for every account that has any,
    as :func:`update` does, an account a transaction: what the TUI does once it has indexed
    the vault, so that mail only in the vault joins its conversations without a sync (#103).

    An account that hasn't had a complete sweep yet, as with a new ``cache.db`` before its
    first sync ends, is left alone, at no cost: its copies wait for that sweep, whose update
    threads them as it threads its own rows (:data:`_SWEPT`). A retired account's sweep never
    comes, so its copies are threaded here and now (D7, #116).

    Args:
        cache: The header cache, in autocommit mode with no transaction open.
        retired: The retired accounts, as :func:`update` says.

    Returns:
        What it did, over every account.
    """
    listed = sorted(set(retired))
    accounts = [
        account
        for (account,) in cache.execute(
            "SELECT DISTINCT b.account FROM bodies b WHERE b.to_thread = 1 AND ("
            "b.account IN (SELECT value FROM json_each(?)) OR EXISTS ("
            "SELECT 1 FROM accounts a "
            "WHERE a.id = b.account AND a.last_complete_sweep IS NOT NULL)) "
            "ORDER BY b.account",
            (_json(listed),),
        )
    ]
    done = Threaded()
    for account in accounts:
        each = update(cache, account, retired=account in listed)
        done = Threaded(
            done.rows + each.rows, done.threads + each.threads, done.copies + each.copies
        )
    return done


def _update(
    cache: sqlite3.Connection,
    account: str,
    unthreaded: Sequence[_Row],
    indexed: Sequence[tuple[_Row, bool]],
    *,
    retired: bool,
) -> Threaded:
    """Thread a batch, as :func:`update` says, in one of its transactions.

    Args:
        cache: The header cache, in a transaction.
        account: The account id.
        unthreaded: The batch's rows that have no thread, read in the transaction.
        indexed: Its vault copies' rows of ``bodies`` that wait to be threaded, read in it,
            each with whether its message has rows in the header cache (:data:`_COVERED`).
        retired: The account is retired (D7).

    Returns:
        What it did.
    """
    if not unthreaded and not indexed:
        return Threaded()
    if retired:
        _retired_account_row(cache, account)
    # The copies indexed since: those whose messages the header cache has rows for are in the
    # rows' threads; on Gmail, those whose X-GM-THRID vault.db records are in Gmail's
    # conversation, as the rows are (#157); the rest are threaded with the new rows.
    copies = [row for row, covered in indexed if not covered]
    gmail = [row for row in (*unthreaded, *copies) if row.gm_thrid is not None]
    changed, gathered = _by_gmail(cache, account, gmail)
    # A row that joins a Gmail conversation may leave a JWZ thread, as a minimal row does once
    # the minimal fetch reads its X-GM-THRID (#242), or a copy once vault.db records its own
    # (#157), and may have held that thread's messages together, so the JWZ threads it was in
    # are worked out again without it.
    held = _naming(cache, account, _held_by(gmail))
    # The vault copies that the new rows are copies of are in the rows' threads now, so the
    # JWZ threads they leave are worked out again without them.
    leaving = _leave(cache, unthreaded)
    waited = [row.id for row, covered in indexed if covered]
    if waited:
        cache.execute(
            "UPDATE bodies SET to_thread = 0 WHERE id IN (SELECT value FROM json_each(?))",
            (_json(waited),),
        )
    rest = [row for row in unthreaded if row.gm_thrid is None]
    threads = _copies(cache, account, rest)
    moved = [row for row in rest if row.id in threads]
    changed += _write_rows(cache, [(threads[row.id], row) for row in moved])[0]
    left = [
        *(row for row in rest if row.id not in threads),
        *(row for row in copies if row.gm_thrid is None),
    ]
    # Gmail's conversation a copy leaves is no JWZ thread, and isn't worked out again.
    jwz_left = _jwz(cache, leaving.values())
    if not left and not jwz_left and not held:
        return Threaded(changed, copies=gathered + len(leaving))
    # Every thread that names an ID the new rows name, and every thread that names an ID those
    # threads' messages name, until no other thread does: JWZ's result for them depends on
    # nothing else.
    seeds = _threads_of_identities(cache, account, left) | jwz_left | held
    messages, _ = _messages(left)
    involved = seeds | _naming(cache, account, _ids_of(messages))
    members: list[_Row] = []
    seen: set[int] = set()
    while fresh := involved - seen:
        seen |= fresh
        loaded = _read_rows(
            cache,
            f"thread IN (SELECT value FROM json_each(?)) AND {_GM_THRID} IS NULL",  # noqa: S608
            _json(fresh),
        )
        loaded += _threaded_copies(cache, "b.thread IN (SELECT value FROM json_each(?))", fresh)
        members += loaded
        involved |= _naming(cache, account, _ids_of(_messages(loaded)[0]))
    result = _rethread(cache, account, [*members, *left], seen)
    copies_done = result.copies + gathered + len(leaving)
    return Threaded(changed + result.rows, result.threads, copies_done)


def rethread(cache: sqlite3.Connection, account: str, *, retired: bool = False) -> Threaded:
    """Thread every row of an account again, and every vault copy that its own file threads
    once the account has had a complete sweep, or at once for a retired account, in one
    transaction, keeping thread ids where JWZ finds the same threads: what :func:`update` saves
    a sync from doing.

    Args:
        cache: The header cache, in autocommit mode with no transaction open.
        account: The account id.
        retired: The account is retired (D7), as :func:`update` says: its copies are threaded
            by their own files without waiting for a sweep, which never comes, so they keep
            their conversations (#224). A listed account's wait for its first complete sweep.

    Returns:
        What it did.
    """
    with transaction(cache):
        rows = _read_rows(cache, "account = ?", account)
        # Before the account's first complete sweep, its copies wait, as they do for update(),
        # unless it is retired, when none will ever come.
        swept = "1" if retired else _SWEPT
        bodies = _read_bodies(cache, f"b.account = ? AND {swept}", account)
        # The copies whose messages the header cache has rows for are in the rows' threads.
        covered = [row for row, covered in bodies if covered]
        if covered:
            cache.execute(
                "UPDATE bodies SET thread = NULL, to_thread = 0 "
                "WHERE id IN (SELECT value FROM json_each(?)) "
                "AND (thread IS NOT NULL OR to_thread = 1)",
                (_json(row.id for row in covered),),
            )
        copies = [row for row, covered in bodies if not covered]
        if retired and copies:
            _retired_account_row(cache, account)
        # Gmail's conversations, the copies' whose X-GM-THRID vault.db records among them
        # (#157), then JWZ's, over every other row and copy.
        gmail = [row for row in (*rows, *copies) if row.gm_thrid is not None]
        changed, gathered = _by_gmail(cache, account, gmail)
        known = {
            thread_id
            for (thread_id,) in cache.execute(
                "SELECT id FROM threads WHERE account = ? AND gm_thrid IS NULL", (account,)
            )
        }
        others = [row for row in (*rows, *copies) if row.gm_thrid is None]
        result = _rethread(cache, account, others, known)
        cache.execute(
            "DELETE FROM threads WHERE account = ? "
            "AND NOT EXISTS (SELECT 1 FROM server_messages WHERE thread = threads.id) "
            "AND NOT EXISTS (SELECT 1 FROM bodies WHERE thread = threads.id)",
            (account,),
        )
        left = sum(row.thread is not None for row in covered)
        return Threaded(changed + result.rows, result.threads, result.copies + gathered + left)


def _retired_account_row(cache: sqlite3.Connection, account: str) -> None:
    """Give a retired account its row of ``accounts``, if it has none, before its copies'
    threads are written: a thread belongs to an account, and a retired one has no row while the
    cache has none of its mail either, as with a new cache.db, since nothing syncs it to write
    one, as sync does for every other account (D7). It records no sweep, so its copies read as
    they did (state.VAULT_SWEPT)."""
    cache.execute("INSERT INTO accounts (id) VALUES (?) ON CONFLICT DO NOTHING", (account,))


def _leave(cache: sqlite3.Connection, rows: Sequence[_Row]) -> dict[int, int]:
    """Take the vault copies that some new rows are copies of out of their threads, by
    identity or provenance: from now on they are in the rows' threads (:data:`VAULT_THREAD`),
    and JWZ must never see their message twice.

    Args:
        cache: The header cache, in a transaction.
        rows: The new rows.

    Returns:
        The thread each copy's row of ``bodies`` leaves, by its id.
    """
    if not rows:
        return {}
    found = dict(
        cache.execute(
            """
            SELECT b.id, b.thread FROM server_messages s
                JOIN bodies b ON b.account = s.account AND b.identity = s.identity
            WHERE s.id IN (SELECT value FROM json_each(:rows)) AND b.thread IS NOT NULL
            UNION
            SELECT b.id, b.thread FROM server_messages s JOIN folders g ON g.id = s.folder_id
                JOIN bodies b ON b.account = g.account AND b.folder = g.name
                    AND b.uidvalidity = s.uidvalidity AND b.uid = s.uid
            WHERE s.id IN (SELECT value FROM json_each(:rows)) AND b.thread IS NOT NULL
            """,
            {"rows": _json(row.id for row in rows)},
        ).fetchall()
    )
    if found:
        cache.execute(
            "UPDATE bodies SET thread = NULL WHERE id IN (SELECT value FROM json_each(?))",
            (_json(found),),
        )
    return found


def _threaded_copies(cache: sqlite3.Connection, where: str, threads: Iterable[int]) -> list[_Row]:
    """Read the vault copies' rows of ``bodies`` in some threads, to thread them again with JWZ.

    One whose message the header cache has rows for, which :func:`_leave` takes out of its
    thread as those rows are threaded, is taken out now, should one have stayed: JWZ must
    never see a message twice. One whose X-GM-THRID ``vault.db`` records is Gmail's, never
    JWZ's (#157), and isn't read, as a Gmail row of the header cache isn't.

    Args:
        cache: The header cache, in a transaction.
        where: The condition on ``b`` that picks them, with one parameter.
        threads: The threads, its parameter.

    Returns:
        The rows of the copies the header cache has no rows for.
    """
    found = _read_bodies(cache, f"({where}) AND b.gm_thrid IS NULL", _json(threads))
    stale = [row.id for row, covered in found if covered]
    if stale:
        cache.execute(
            "UPDATE bodies SET thread = NULL WHERE id IN (SELECT value FROM json_each(?))",
            (_json(stale),),
        )
    return [row for row, covered in found if not covered]


def _jwz(cache: sqlite3.Connection, threads: Iterable[int]) -> set[int]:
    """Those of some threads that JWZ made: a Gmail conversation, whose X-GM-THRID its thread
    keeps, is never worked out again by JWZ, even when a vault copy leaves it (#157)."""
    listed = list(threads)
    if not listed:
        return set()
    return {
        thread_id
        for (thread_id,) in cache.execute(
            "SELECT id FROM threads WHERE id IN (SELECT value FROM json_each(?)) "
            "AND gm_thrid IS NULL",
            (_json(listed),),
        )
    }


def _ids_of(messages: Iterable[Message]) -> set[str]:
    """Every Message-ID some messages carry or refer to."""
    found: set[str] = set()
    for message in messages:
        if message.message_id is not None:
            found.add(message.message_id)
        found.update(message.references)
    return found


def _held_by(rows: Iterable[_Row]) -> set[str]:
    """The Message-IDs by which ``thread_mentions`` names every JWZ thread that some rows were
    in: a row's own, which each thread it was in names; else, for a row without one, those it
    refers to, which such a thread names instead."""
    found: set[str] = set()
    for row in rows:
        if row.message_id is not None:
            found.add(row.message_id)
        else:
            found.update(parent_ids(row.refs, row.in_reply_to))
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
    """The threads of the messages that some rows are copies of, by identity: a vault copy's
    row of ``bodies`` has no other rows of its identity, or it wouldn't be threaded."""
    identities = [row.identity for row in rows if row.identity is not None and not row.body]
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
    when the copy adds nothing to what threaded it: it is a minimal row, whose header names what
    the message's other rows do (#136), or a header row of the message is threaded already. Any
    other copy goes through JWZ with the message's thread.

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


def _by_gmail(cache: sqlite3.Connection, account: str, rows: Sequence[_Row]) -> tuple[int, int]:
    """Thread Gmail rows by their X-GM-THRID, each conversation keeping its thread's id: any row
    that has one, a header row's or what the minimal fetch read for a minimal row (#242), and a
    vault copy's row of ``bodies`` whose X-GM-THRID ``vault.db`` records (#157), whose wait for
    the next update (``to_thread``) ends here, whether or not its thread changes.

    Returns:
        How many header cache rows changed thread, and how many vault copies' rows did.
    """
    if not rows:
        return 0, 0
    by_thrid: dict[int, list[_Row]] = {}
    for row in rows:
        if row.gm_thrid is not None:
            by_thrid.setdefault(row.gm_thrid, []).append(row)
    assigned: list[tuple[int, _Row]] = []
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
        assigned += [(thread_id, row) for row in group if row.thread != thread_id]
    done = _write_rows(cache, assigned)
    copies = [row.id for row in rows if row.body]
    if copies:
        cache.execute(
            "UPDATE bodies SET to_thread = 0 "
            "WHERE to_thread = 1 AND id IN (SELECT value FROM json_each(?))",
            (_json(copies),),
        )
    return done


def _write_rows(cache: sqlite3.Connection, assigned: Sequence[tuple[int, _Row]]) -> tuple[int, int]:
    """Give rows their threads, each ``(thread, row)``: header cache rows, and vault copies'
    rows of ``bodies``, which are then threaded (``to_thread``).

    Returns:
        How many header cache rows changed, and how many vault copies' rows did.
    """
    rows = [(thread_id, row.id) for thread_id, row in assigned if not row.body]
    copies = [(thread_id, row.id) for thread_id, row in assigned if row.body]
    if rows:
        cache.executemany("UPDATE server_messages SET thread = ? WHERE id = ?", rows)
    if copies:
        cache.executemany("UPDATE bodies SET thread = ?, to_thread = 0 WHERE id = ?", copies)
    return len(rows), len(copies)


def _rethread(
    cache: sqlite3.Connection, account: str, rows: Sequence[_Row], before: set[int]
) -> Threaded:
    """Thread rows with JWZ, and write what it finds, keeping ids where it can.

    The rows are every row of the threads in ``before``, the header cache's and vault copies'
    rows of ``bodies`` alike, and any rows without a thread. Each thread JWZ finds takes the
    id of the oldest of the threads its messages had, by their ``started``, that no older
    thread found took first; failing that, of the oldest that named one of its messages' own
    Message-IDs, as a message threaded again alone, after its headers were read again, takes
    its own thread back; or a new one. The ids it leaves are removed, and every thread's IDs
    are written again.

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
    assigned: list[tuple[int, _Row]] = []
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
            (thread_id, row)
            for message in found.messages
            for row in groups[message.key]
            if row.thread != thread_id
        ]
        mentions += [(account, message_id, thread_id) for message_id in sorted(found.ids)]
    changed, copies = _write_rows(cache, assigned)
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
    return Threaded(changed, len(threads), copies)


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
