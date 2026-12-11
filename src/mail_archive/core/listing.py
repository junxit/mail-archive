"""The message list: a folder's mail a page at a time, newest first, and the sidebar's folders.

The TUI's list is virtual (docs/PLAN.md §6.1): it never loads a whole folder. It asks for the
page it is about to show, and these functions read just that page from the header cache, with
``vault.db`` attached (:func:`~mail_archive.core.state.attach_vault`), so memory stays flat
however large the folder is. Nothing here imports Textual; the TUI calls it on a thread of its
own (D6).

**What a folder lists** (:class:`Source`). A folder's rows come from two sides:

- the server side: its present rows in the header cache, the mail the last sync found there;
- the vault side: the vault copies archived from it, by ``vault.db``'s folder rows.

On Gmail, INBOX, Sent, Drafts, Important, Starred and the user's labels are views of All Mail
(D2): their server side is All Mail's rows that carry the label (Starred: the ``\\Flagged``
flag), and their vault side the copies archived from All Mail with that label.

**The scope switch** (:class:`Scope`) picks which rows show:

- ``all``: every server row, and each vault copy the server has no present copy of, which is
  only copy (⊘) or, while the cache can't tell, in your vault with its server copy unknown;
- ``server``: the server rows, server only (☁) or in your vault (▣);
- ``vault``: the folder's vault copies, in your vault (▣) or only copy (⊘).

So ``all`` shows each message once, as ``state.search()`` does; ``vault`` shows the vault's own
rows for the folder, the files under its directory, which is how a message archived from this
folder and since moved on the server shows here and not in its new folder.

**Retired accounts** (D7), which the config file no longer lists, have no server to read:
:func:`retired_folders` lists the folders the vault holds their mail from, each a vault folder
alone (:attr:`Source.retired`), so that ``all`` lists every copy, as ``vault`` does, and
``server`` lists none. Their copies' states are worked out as any account's, from what the
header cache last saw of the server, which retiring an account leaves as it was: only copy
while its last complete sweep stands, else, where the cache can't tell, in your vault with the
server copy unknown. Their conversations are their vault copies alone (#116): a folder lists
each once, and the row's count, its messages and the thread view take only those copies, never
a server row.

**Order.** Newest first by INTERNALDATE (D18), then server rows before vault rows, then the
newest row first. Rows without an INTERNALDATE, such as a message whose headers sync couldn't
read, come after every dated row. :class:`Edge` is a row's place in that order.

**Pages.** :func:`page` reads the rows after an edge, the rows before one, or the rows at an
offset. The first two are keyset queries: each side walks an index by date from the edge and
stops once it has a page, so a page costs about the same anywhere in a folder of any size. The
vault side reads no row older than the server side's last, once that side has a page. An
offset is for a jump, as when the scroll bar is dragged: it reads every row before it, so the
list uses it only when no neighbouring page is at hand.

**States** come from :mod:`mail_archive.core.state`'s set-based queries, so the list and search
agree. **Text** in a row (senders, subjects, folder names) is untrusted (D20): the TUI renders it
through ``safe_line()``, as Rich ``Text``.

**Unified lists** (:class:`Unified`, #12) list folders of several accounts as one, such as
All Inboxes, each account's INBOX: a query across them, never a copy. Each folder's sides are
read as on their own, and merged in the list's order, so a page costs about what it does for
one folder of each, and each row keeps its own state and says its account
(:attr:`Row.account`).

**Search results** (:func:`found`) are a search's hits read as rows, which the TUI's list shows
in place of a folder's (#29); :func:`rows` reads any rows by their places. A saved view (#12)
is a search. :func:`gathered` gathers a search's hits into their conversations, as a folder's
rows are gathered, for ``mail-archive search`` (#158) and for the TUI's search, whose row of a
conversation stands for its hits alone (#289): its :attr:`Row.hits`, which ``x`` and ``e``
take, while its thread view shows the whole conversation, each message saying whether it is a
hit (:attr:`Row.matches`).

**A view's mail** (:class:`Matching`, #163) is what a saved view's search finds, listed as a
folder's rows are, a page at a time by keyset and in a scope, for Explorer to group: its sides
are the search's own conditions (:func:`~mail_archive.core.search.query_filter`) over every
account's rows, so that a folder's tree and a view's are read by the same statements.

**Some of a folder's rows** (:class:`Within`, #11). A folder's :attr:`Source.within` keeps its
sides to the rows that also meet it, such as an Explorer group's
(:mod:`mail_archive.core.explorer`), each listed on its own, since a conversation reaches past
them; :func:`kept_to` keeps each folder of a unified list, or a view's mail, to them too
(#163). :func:`restriction` gives a search the same rows, so ``/`` can search inside a group,
and :func:`server_ids` and :func:`server_rows` the server's, so ``e`` can archive it.

**Conversations (#10).** With ``conversations``, a folder lists each conversation once, at its
newest row there in the scope, which carries the conversation's messages
(:attr:`Row.members`) and who wrote them. A conversation is a thread of
:mod:`mail_archive.core.conversations`, across the account's folders, Sent included: its
messages are its present server rows, each message once, and its vault copies the server has no
present copy of, as the All scope counts them, whatever the scope. A message is there as the
folder's own copy of it where it has one: its row there, or of its vault copies, the one
archived from there (#224); else its first. In the All scope, a conversation with mail on the
server in the folder shows at its newest such row; one whose mail there is only in the vault, at
its newest vault copy. A row without a thread yet stands for a conversation of its own.
:func:`conversation_rows` reads a conversation's messages as rows, with the folder each is in,
for the thread view and the list's expanded conversation, so the count a row shows is the number
of messages they show. A retired account's conversation is its vault copies alone, every one of
them, since nothing reads its server (D7, #116).

Typical usage example:

    with attach_vault(cache, vault):
        folders = account_folders(cache, "work")
        inbox = next(folder.source for folder in folders if folder.name == "INBOX")
        rows = page(cache, inbox, Scope.ALL, limit=50)
        more = page(cache, inbox, Scope.ALL, after=rows[-1].edge, limit=50)
"""

import heapq
import json
import re
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, tzinfo
from enum import StrEnum
from typing import NamedTuple

from mail_archive.core.conversations import VAULT_THREAD_TABLE, own_copies
from mail_archive.core.db import read_transaction
from mail_archive.core.search import (
    Hit,
    Query,
    Restriction,
    hits_of,
    parse_query,
    query_filter,
    search,
)
from mail_archive.core.state import (
    SERVER_BACKED_UP,
    SERVER_IN_VAULT,
    VAULT_FOLDER_NAME,
    VAULT_ON_SERVER,
    VAULT_ONLY_COPY,
    VAULT_SCHEMA,
    FolderCounts,
    MessageState,
    Sweep,
    server_row_states,
    sweeps,
    vault_copy_on_server,
    vault_row_states,
)
from mail_archive.core.vault import RetiredAccount

#: The rows a page holds by default.
PAGE = 50

#: Each side of the list, in the order rows of the same date show: server rows first.
SERVER = 0
VAULT = 1

#: The flags, as the header cache's JSON lists spell them.
_SEEN = json.dumps("\\Seen")
_FLAGGED = json.dumps("\\Flagged")

#: The Maildir letter a vault file's name carries for each flag a view can filter on (D2).
_LETTERS = {"\\Flagged": "F", "\\Seen": "S"}

#: What a Gmail view of All Mail lists, by its folder's SPECIAL-USE attribute: the label its
#: mail carries, or for Starred the flag. INBOX is a view of the ``\\Inbox`` label, and any
#: other folder of the label of its name.
_GMAIL_VIEWS: dict[str, tuple[str | None, str | None]] = {
    "\\Sent": ("\\Sent", None),
    "\\Drafts": ("\\Draft", None),
    "\\Important": ("\\Important", None),
    "\\Flagged": (None, "\\Flagged"),
}


class Scope(StrEnum):
    """Which of a folder's rows the list shows: the sidebar's All / Server / Vault switch."""

    ALL = "all"
    SERVER = "server"
    VAULT = "vault"


@dataclass(frozen=True, slots=True)
class Within:
    """Only some of a folder's rows, such as an Explorer group's (#11): what each side's rows
    must meet besides the folder's own conditions.

    Attributes:
        server: The condition on a server row ``s``; ``0`` for none.
        vault: The condition on a vault row ``v``, in its folder ``vf``; ``0`` for none.
        params: Their named parameters, whose names begin ``within_``, which no other
            statement here uses.
    """

    server: str
    vault: str
    params: tuple[tuple[str, object], ...] = ()


@dataclass(frozen=True, slots=True)
class Source:
    """Where a folder's rows come from.

    Attributes:
        account: The account id.
        name: The folder's name, as the server lists it, or as the vault knows it for a folder
            the server no longer lists. Untrusted text (D20).
        server_folder: The header cache's folder whose present rows are the server side; None
            when the server lists no such folder.
        vault_folders: ``vault.db``'s folder rows whose copies are the vault side.
        label: On Gmail, only rows that carry this X-GM-LABELS label.
        flag: On Gmail's Starred, only rows with this flag.
        retired: The account is retired (D7): its server is never read, so it has no server
            side, and every copy lists in All, not only those the server has no copy of.
        within: Only these of its rows, such as an Explorer group's (#11), each listed on its
            own: a conversation reaches past them, so none is gathered; None for all of them.
    """

    account: str
    name: str
    server_folder: int | None
    vault_folders: tuple[int, ...] = ()
    label: str | None = None
    flag: str | None = None
    retired: bool = False
    within: Within | None = None


@dataclass(frozen=True, slots=True)
class Unified:
    """Folders listed as one, in the list's order across them: All Inboxes (#12), each
    account's INBOX.

    Each folder gives the rows it lists on its own, in the scope, its conversations once each;
    a retired account's are its vault copies alone (D7). An account's conversations stay in
    its account, so each account has one folder here at most.

    Attributes:
        sources: The folders, an account each.
    """

    sources: tuple[Source, ...]


@dataclass(frozen=True, slots=True)
class Matching:
    """The mail a saved view finds (#12), listed as a folder's is (#163): every account's,
    kept to what the view's query matches, as its search reads it.

    Its rows are a search's (:func:`~mail_archive.core.search.query_filter`): each present
    server row that matches, and in the All scope each matching vault copy the server has no
    present copy of, but every copy of a retired account's (D7). The Server scope keeps the
    server rows, and the Vault scope every matching vault copy, as a folder's Vault scope lists
    its copies whether or not the server has them too. Explorer groups them, and the list
    pages a group's, as it does a folder's; each row stands for one message, as a search's hits
    do, and says its account and folder.

    Attributes:
        query: The view's query.
        retired: The accounts the config file no longer lists (D7), as a search takes them.
        me: My addresses, for ``from:me``, ``to:me`` and ``is:needs-reply``.
        now: The time a time ago, such as ``after:30d``, counts back from; None for the time
            each read starts.
        tz: The time zone of ``before:`` and ``after:`` days; None for the local one.
        within: Only these of its rows, such as an Explorer group's; None for all of them.
        kept: Messages listed too, each as ``(kind, id)``, while their rows are there, though
            the query no longer matches them, as the list keeps the message the reader shows
            once its read mark has made it read (#404): each such row reads
            :attr:`Row.matches` False. Still kept to :attr:`within`.
    """

    query: Query
    retired: tuple[str, ...] = ()
    me: tuple[str, ...] = ()
    now: datetime | None = None
    tz: tzinfo | None = None
    within: Within | None = None
    kept: tuple[tuple[int, int], ...] = ()


#: What a list reads: a folder, folders listed as one, or a view's mail.
type Listed = Source | Unified | Matching


@dataclass(frozen=True, slots=True, order=True)
class Edge:
    """A row's place in the list's order.

    Attributes:
        date: Its INTERNALDATE, in Unix seconds, or None: undated rows come last.
        kind: :data:`SERVER` or :data:`VAULT`.
        id: Its row: in ``server_messages``, or in ``vault.db``'s ``messages``.
    """

    date: int | None
    kind: int
    id: int

    @property
    def key(self) -> tuple[bool, int, int, int]:
        """What the list sorts by, ascending: dated before undated, newest, server, newest row."""
        return (self.date is None, -(self.date or 0), self.kind, -self.id)


@dataclass(frozen=True, slots=True)
class Row:
    """One message in the list.

    Attributes:
        kind: :data:`SERVER` for a header cache row, :data:`VAULT` for a vault copy.
        id: Its row.
        internal_date: Its INTERNALDATE, which orders it, or None.
        date: What the list shows as its date: its INTERNALDATE; for a vault copy without one,
            its cache row's, else its Date header's. None when nothing says.
        from_name: Its sender's name, or None. Untrusted text (D20).
        from_address: Its sender's address, or None. Untrusted text.
        subject: Its subject, or None. Untrusted text.
        unread: Whether it lacks ``\\Seen``. A row whose flags aren't known reads as read.
        starred: Whether it has ``\\Flagged``.
        attachment: Whether it has an attachment, as far as what was read of it says.
        state: Where it lives.
        thread: Its conversation's thread id, in its account (#10), when the list shows
            conversations; None for a row with no thread yet, and for a list that doesn't.
        members: For a row that stands for its conversation, the conversation's messages,
            oldest first; empty for a row that stands for one message.
        senders: Who wrote them, each once, oldest first: a name (or None) and an address (or
            None). Untrusted text (D20).
        place: The folder a conversation's message is in, which may be another than the
            list's, as :func:`conversation_rows` reads it; or the folder a row of a view's mail
            is in (:class:`Matching`); else None. Untrusted text.
        account: Its account's id, which a unified list's rows each show (#12); None for a
            row made by hand.
        hits: For a search's row that gathers its conversation's hits (#289), those hits,
            newest first: the only messages it stands for, while :attr:`members` holds the
            whole conversation, for the thread view; empty for any other row.
        matches: For a message of a search's conversation, as :func:`conversation_rows` reads
            it with the search's hits (#289), whether it is one of them; None for any other
            row.
    """

    kind: int
    id: int
    internal_date: int | None
    date: int | None
    from_name: str | None
    from_address: str | None
    subject: str | None
    unread: bool
    starred: bool
    attachment: bool
    state: MessageState
    thread: int | None = None
    members: tuple[Edge, ...] = ()
    senders: tuple[tuple[str | None, str | None], ...] = ()
    place: str | None = None
    account: str | None = None
    hits: tuple[Edge, ...] = ()
    matches: bool | None = None

    @property
    def edge(self) -> Edge:
        """Its place in the list's order."""
        return Edge(self.internal_date, self.kind, self.id)

    @property
    def messages(self) -> int:
        """How many messages it holds: its conversation's, which the thread view shows, or 1.
        A search's row of a conversation stands for its hits alone (:attr:`keys`, #289)."""
        return len(self.members) or 1

    @property
    def keys(self) -> tuple[tuple[int, int], ...]:
        """Each message it stands for, as ``(kind, id)``: for a conversation's row, every
        message of the conversation, so that choosing it chooses all of them; but for a
        search's, its hits alone, and for a message of a search's conversation that doesn't
        match, none, so that ``x`` and ``e`` never take one (#289); else itself. Each message
        of a conversation is named once, as the conversation names it: a vault copy on the
        server, by its server row."""
        if self.hits:
            return tuple((edge.kind, edge.id) for edge in self.hits)
        if self.matches is False:
            return ()
        if self.messages > 1:
            return tuple((edge.kind, edge.id) for edge in self.members)
        return ((self.kind, self.id),)

    @property
    def matching(self) -> int:
        """For a search's row that gathers its conversation's hits (#289), how many of the
        conversation's messages match: those its hits are, each message once, as the thread
        view marks them; 0 for any other row."""
        if not self.hits:
            return 0
        found = {(edge.kind, edge.id) for edge in self.hits}
        return sum((edge.kind, edge.id) in found for edge in self.members)


@dataclass(frozen=True, slots=True)
class Size:
    """How many rows a folder lists in a scope.

    Attributes:
        rows: All of them.
        dated: Those with an INTERNALDATE, which come first.
    """

    rows: int = 0
    dated: int = 0


@dataclass(frozen=True, slots=True)
class Header:
    """What the list's header says about a folder.

    Attributes:
        counts: Where its mail lives, as :func:`~mail_archive.core.state.folder_counts` counts
            it. For a Gmail view, as of All Mail's last sync.
        sweep: Its account's last complete sweep, or None before the first.
    """

    counts: FolderCounts
    sweep: Sweep | None

    @property
    def stale(self) -> bool:
        """Whether its states may be out of date: its last sync failed, is still going or never
        finished, or its account doesn't read as completely swept, so "only copy" can't be
        told."""
        return self.counts.stale or self.sweep is None or not self.sweep.complete


@dataclass(frozen=True, slots=True)
class Folder:
    """One folder in the sidebar.

    Attributes:
        account: The account id.
        name: Its name, as the server lists it, or as the vault knows it. Untrusted text.
        path: The levels of its name, outermost first, which nest it in the sidebar's tree.
            Untrusted text.
        special_use: Its SPECIAL-USE attribute, such as ``\\Sent``, or None.
        source: Where its rows come from; None for a level that holds no mail of its own, such
            as Gmail's ``[Gmail]``.
        unread: How many of its messages on the server are unread.
    """

    account: str
    name: str
    path: tuple[str, ...]
    special_use: str | None
    source: Source | None
    unread: int = 0

    @property
    def is_inbox(self) -> bool:
        """Whether it is the account's INBOX, which IMAP names in any case."""
        return self.name.upper() == "INBOX"


@dataclass(frozen=True, slots=True)
class Details:
    """The headers the reader shows for a row (D18: the Date header, the sender's claim).

    Every text field is untrusted (D20).

    Attributes:
        from_name: The sender's name, or None.
        from_address: The sender's address, or None.
        to: The To recipients, each a name (or None) and an address (or None).
        cc: The Cc recipients, likewise.
        recipients: For a vault copy whose cache row is gone, every To and Cc name and address
            as one string, which is all its indexed body keeps; else None.
        date: The Date header, in Unix seconds, or None.
        subject: The subject, or None.
    """

    from_name: str | None = None
    from_address: str | None = None
    to: tuple[tuple[str | None, str | None], ...] = ()
    cc: tuple[tuple[str | None, str | None], ...] = ()
    recipients: str | None = None
    date: int | None = None
    subject: str | None = None


# --- What each side reads ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Side:
    """One side of a folder's rows, for a scope: what its statements read.

    Attributes:
        kind: :data:`SERVER` or :data:`VAULT`.
        rows: The FROM clause, which names the side's row ``s`` or ``v``.
        where: The condition every row meets.
        params: The condition's named parameters.
        leader: What a row the list shows meets besides: with conversations, that it is its
            conversation's newest on the side (#10); else always true.
        key: With conversations, its conversation's key, the same for every row of it on the
            side and another for each row without a thread; else None.
        shown: For a view's vault side, its rows' FROM clause with what they show joined
            (:data:`VAULT_SHOWN_JOINS`), as its own conditions need; None for a folder's, whose
            rows a reader joins it to when asked.
    """

    kind: int
    rows: str
    where: str
    params: dict[str, object]
    leader: str = "1"
    key: str | None = None
    shown: str | None = None

    @property
    def alias(self) -> str:
        """The side's row alias."""
        return "s" if self.kind == SERVER else "v"


def _labeled(column: str, *, first: bool = False) -> str:
    """Build the test that a JSON list of labels holds ``:label``, never failing on bad JSON.

    Args:
        column: The list.
        first: Test it with its row's own conditions, before anything joined after the row is
            worked out, such as a vault row's thread (#230): a scalar subquery, which SQLite
            works out at the row's level. Else an EXISTS, which SQLite makes a join of and may
            read after the row's other joins.

    Returns:
        A boolean SQL expression.
    """
    labels = (
        f"SELECT 1 FROM json_each(iif(json_valid({column}), {column}, '[]')) "  # noqa: S608
        "WHERE value = :label"
    )
    return f"({labels}) IS NOT NULL" if first else f"EXISTS ({labels})"


def _earlier(a: str, b: str) -> str:
    """Build the test that row ``a`` comes before row ``b`` of the same side in the list's
    order: newer, or as new and a later row; dated before undated.

    Returns:
        A boolean SQL expression.
    """
    return (
        f"({a}.internal_date > {b}.internal_date"
        f" OR ({a}.internal_date IS {b}.internal_date AND {a}.id > {b}.id)"
        f" OR ({b}.internal_date IS NULL AND {a}.internal_date IS NOT NULL))"
    )


def _server_view(source: Source, alias: str) -> list[str]:
    """The conditions a Gmail view's label or flag puts on a server row."""
    where = []
    if source.label is not None:
        where.append(_labeled(f"{alias}.labels"))
    if source.flag is not None:
        where.append(f"instr({alias}.flags, :flag) > 0")
    return where


def _server_side(source: Source, *, conversations: bool = False) -> _Side | None:
    """The server side of a folder: its present rows, with a view's label or flag.

    Args:
        source: The folder.
        conversations: Show each conversation once, at its newest row.

    Returns:
        The side, or None when the server lists no such folder, or the account is retired.
    """
    if source.server_folder is None or source.retired:
        return None
    where = ["s.folder_id = :server_folder", "s.present = 1", *_server_view(source, "s")]
    params: dict[str, object] = {"server_folder": source.server_folder}
    if source.label is not None:
        params["label"] = source.label
    if source.flag is not None:
        params["flag"] = json.dumps(source.flag)
    if source.within is not None:
        where.append(f"({source.within.server})")
        params.update(source.within.params)
    leader, key = "1", None
    if conversations:
        newer = " AND ".join(
            [
                "s2.folder_id = s.folder_id",
                "s2.thread = s.thread",
                "s2.present = 1",
                *_server_view(source, "s2"),
                _earlier("s2", "s"),
            ]
        )
        leader = (
            f"(s.thread IS NULL OR NOT EXISTS (SELECT 1 FROM server_messages s2 WHERE {newer}))"  # noqa: S608
        )
        key = "coalesce(s.thread, -s.id)"
    return _Side(
        SERVER,
        "server_messages s JOIN folders f ON f.id = s.folder_id",
        " AND ".join(where),
        params,
        leader,
        key,
    )


def _vault_view(source: Source, alias: str, *, indexed: bool = True) -> list[str] | None:
    """The conditions a folder puts on a vault row: archived from it, with its file there, and
    a view's label or flag.

    Args:
        source: The folder.
        alias: The vault row's alias.
        indexed: Let SQLite read the row through an index of its folder. Off, for a row found
            another way, such as by its identity, the folder is only checked (SQLite's unary
            ``+``), so that the folder's index isn't read in its place.

    Returns:
        The conditions; None when no vault file's name carries the view's flag.
    """
    folder = f"{alias}.folder_id" if indexed else f"+{alias}.folder_id"
    if len(source.vault_folders) == 1:
        where = [f"{folder} = :vault_folder"]
    else:  # Rare: a folder rebuild-index found again, beside the one archiving made.
        where = [f"{folder} IN (SELECT value FROM json_each(:vault_folders))"]  # noqa: S608
    where.append(f"{alias}.missing_since IS NULL")
    if source.label is not None:
        # With the row's own conditions, so that nothing joined after the row, its thread least
        # of all, is worked out for a copy without the label (#230).
        where.append(_labeled(f"{alias}.labels", first=True))
    if source.flag is not None:
        if _LETTERS.get(source.flag) is None:
            return None
        where.append(f"{alias}.file_name GLOB :glob")
    return where


def _vault_side(
    source: Source, *, only_off_server: bool, conversations: bool = False
) -> _Side | None:
    """The vault side of a folder: the copies archived from it whose files are there.

    With conversations, a copy shows only as its conversation's newest copy on the side, and,
    when only the copies off the server show, only while its conversation has no present row
    on the folder's server side, where the conversation shows instead.

    Args:
        source: The folder.
        only_off_server: Keep only the copies the server has no present copy of.
        conversations: Show each conversation once, at its newest row.

    Returns:
        The side, or None when the vault has no copies from the folder.
    """
    if not source.vault_folders:
        return None
    where = _vault_view(source, "v")
    if where is None:
        return None  # No vault file's name carries such a flag.
    params: dict[str, object] = {}
    if len(source.vault_folders) == 1:
        params["vault_folder"] = source.vault_folders[0]
    else:
        params["vault_folders"] = json.dumps(list(source.vault_folders))
    if source.label is not None:
        params["label"] = source.label
    if source.flag is not None:
        params["glob"] = f"*[:;]2,*{_LETTERS[source.flag]}*"
    if source.within is not None:
        where.append(f"({source.within.vault})")
        params.update(source.within.params)
    if only_off_server:
        where.append(f"NOT {VAULT_ON_SERVER}")
    rows = f"{VAULT_SCHEMA}.messages v JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id"
    leader, key = "1", None
    if conversations:
        # The row's thread, worked out once for every place below that reads it (#160), after
        # the row's own conditions, a Gmail view's label among them (#230).
        rows += f" CROSS JOIN {VAULT_THREAD_TABLE} vt"
        thread = "vt.value"
        if only_off_server and source.server_folder is not None:
            shown = " AND ".join(
                [
                    f"s2.thread = {thread}",
                    "s2.folder_id = :server_folder",
                    "s2.present = 1",
                    *_server_view(source, "s2"),
                ]
            )
            where.append(f"NOT EXISTS (SELECT 1 FROM server_messages s2 WHERE {shown})")  # noqa: S608
            params["server_folder"] = source.server_folder
            if source.flag is not None:
                params["flag"] = json.dumps(source.flag)
        others = [
            "v2.id <> v.id",
            *(_vault_view(source, "v2", indexed=False) or []),
            _earlier("v2", "v"),
        ]
        if only_off_server:
            others.append(f"NOT {vault_copy_on_server('v2', 'vf2')}")
        newer = " AND ".join(others)
        # From the thread's rows to their copies, in that order (CROSS JOIN, which SQLite never
        # reorders): reading the folder's copies first would read all of them for each row.
        by_identity = f"""NOT EXISTS (
            SELECT 1 FROM server_messages o2
                CROSS JOIN {VAULT_SCHEMA}.messages v2
                    ON v2.account = o2.account AND v2.identity = o2.identity
                CROSS JOIN {VAULT_SCHEMA}.folders vf2 ON vf2.id = v2.folder_id
            WHERE o2.thread = {thread} AND {newer}
        )"""  # noqa: S608 - built from constants
        by_provenance = f"""NOT EXISTS (
            SELECT 1 FROM server_messages o2 CROSS JOIN folders g2 ON g2.id = o2.folder_id
                CROSS JOIN {VAULT_SCHEMA}.folders vf2
                    ON vf2.account = g2.account AND vf2.name = g2.name
                CROSS JOIN {VAULT_SCHEMA}.messages v2 ON v2.folder_id = vf2.id
                    AND v2.uidvalidity = o2.uidvalidity AND v2.uid = o2.uid
            WHERE o2.thread = {thread} AND {newer}
        )"""  # noqa: S608 - built from constants
        # And from the thread's copies threaded by their own files (#103) to those copies.
        own = f"b2.thread = {thread} AND {newer}"
        by_own = f"NOT EXISTS ({own_copies('1', own, b='b2', v='v2', vf='vf2')})"
        leader = f"({thread} IS NULL OR ({by_identity} AND {by_provenance} AND {by_own}))"
        key = f"coalesce({thread}, -v.id)"
    return _Side(
        VAULT,
        rows,
        " AND ".join(where),
        params,
        leader,
        key,
    )


def _matching_sides(matching: Matching, scope: Scope) -> list[_Side]:
    """The sides a view's mail reads in a scope (#163): the rows its search would find, by the
    conditions search writes for them, and in the Vault scope every matching vault copy; with
    the rows it keeps (:attr:`Matching.kept`) while they are there, though the query no longer
    matches them (#404).

    Returns:
        The sides, server first; none that the query rules out whole, but for a row it keeps.
    """
    found = query_filter(
        matching.query, retired=matching.retired, tz=matching.tz, me=matching.me, now=matching.now
    )
    params = dict(found.params)
    within = matching.within
    if within is not None:
        params.update(within.params)
    server = _or_kept(found.server, matching, SERVER, params)
    vault = _or_kept(found.vault, matching, VAULT, params)
    sides = []
    if scope is not Scope.VAULT and server != "0":
        where = [server, *([f"({within.server})"] if within is not None else [])]
        rows = "server_messages s JOIN folders f ON f.id = s.folder_id"
        sides.append(_Side(SERVER, rows, " AND ".join(where), params))
    if scope is not Scope.SERVER and vault != "0":
        where = [vault]
        if scope is Scope.ALL:  # Each message once: the cheaper term first, as a search's.
            where = [found.off_server[0], vault, found.off_server[1]]
        if within is not None:
            where.append(f"({within.vault})")
        # A copy's body is joined only for a query that reads it: three probes a copy.
        joins = _VAULT_JOINS if found.bodies else f"{_VAULT_FOLDER_JOIN}\n{_VAULT_CACHE_JOINS}"
        rows = f"{VAULT_SCHEMA}.messages v {joins}"
        shown = f"{VAULT_SCHEMA}.messages v {VAULT_SHOWN_JOINS}"
        sides.append(_Side(VAULT, rows, " AND ".join(where), params, shown=shown))
    return sides


#: What a row a view's mail keeps (:attr:`Matching.kept`) must still meet, by its side: a server
#: row present, as it isn't after a move or a delete; a vault copy whose file is there (#404).
_KEPT = {
    SERVER: (
        "kept_server",
        "s.present = 1 AND s.id IN (SELECT value FROM json_each(:kept_server))",
    ),
    VAULT: (
        "kept_vault",
        "v.missing_since IS NULL AND v.id IN (SELECT value FROM json_each(:kept_vault))",
    ),
}


def _or_kept(condition: str, matching: Matching, kind: int, params: dict[str, object]) -> str:
    """A side's condition, or that the row is one a view's mail keeps, while it is there
    (#404).

    Args:
        condition: What the view's query lets through on the side; ``0`` for nothing.
        matching: The view's mail.
        kind: The side, :data:`SERVER` or :data:`VAULT`.
        params: The side's parameters, which the kept rows' ids are added to.

    Returns:
        The condition.
    """
    ids = [row_id for each, row_id in matching.kept if each == kind]
    if not ids:
        return condition
    name, kept = _KEPT[kind]
    params[name] = json.dumps(ids)
    return kept if condition == "0" else f"(({condition}) OR ({kept}))"


def _matched(
    cache: sqlite3.Connection, matching: Matching, scope: Scope, keys: Iterable[tuple[int, int]]
) -> set[tuple[int, int]]:
    """Which of some rows a view's query matches, in a scope, without the rows it keeps: those
    of its kept rows that still match, as after ``U`` marked one unread again (#404).

    Args:
        cache: The header cache, with ``vault.db`` attached.
        matching: The view's mail.
        scope: Which of its rows.
        keys: The rows, each as ``(kind, id)``.

    Returns:
        Those it matches.
    """
    wanted = list(keys)
    found: set[tuple[int, int]] = set()
    for side in _matching_sides(replace(matching, kept=()), scope):
        ids = [row_id for kind, row_id in wanted if kind == side.kind]
        if not ids:
            continue
        a = side.alias
        statement = (
            f"SELECT {a}.id FROM {side.rows} WHERE ({side.where}) "  # noqa: S608
            f"AND {a}.id IN (SELECT value FROM json_each(:matched_ids))"
        )
        params = {**side.params, "matched_ids": json.dumps(ids)}
        found.update((side.kind, row_id) for (row_id,) in cache.execute(statement, params))
    return found


def holds(cache: sqlite3.Connection, source: Listed, scope: Scope, key: tuple[int, int]) -> bool:
    """Whether a list still holds a message in a scope, as its row or as one of a conversation's
    a row of the list stands for: its row meets the list's conditions, whatever its
    conversation's newest row there is (#404). A message a re-read of the pages in view didn't
    find may then have moved, as when a new message took its conversation's row off them (#382),
    rather than left, as after a move or a delete.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        source: The folder, a unified list of folders, or a view's mail.
        scope: Which of its rows.
        key: The message's row, as ``(kind, id)``.

    Returns:
        True when it does.
    """
    kind, row_id = key
    for side in _listed_sides(source, scope, conversations=False):
        if side.kind != kind:
            continue
        statement = (
            f"SELECT 1 FROM {side.rows} WHERE ({side.where}) "  # noqa: S608
            f"AND {side.alias}.id = :held_id LIMIT 1"
        )
        if cache.execute(statement, {**side.params, "held_id": row_id}).fetchone() is not None:
            return True
    return False


def _sides(source: Source | Matching, scope: Scope, *, conversations: bool = False) -> list[_Side]:
    """The sides a scope reads: a folder's, or a view's mail's.

    Returns:
        The sides, server first.
    """
    if isinstance(source, Matching):
        return _matching_sides(source, scope)
    sides: list[_Side | None] = []
    if scope is not Scope.VAULT:
        sides.append(_server_side(source, conversations=conversations))
    if scope is not Scope.SERVER:
        # A retired account's server rows show nowhere, so All has every copy (D7).
        off_server = scope is Scope.ALL and not source.retired
        sides.append(_vault_side(source, only_off_server=off_server, conversations=conversations))
    return [side for side in sides if side is not None]


def _grouped(source: Source | Matching, conversations: bool) -> bool:
    """Whether to list a folder's conversations: never only some of a folder's rows
    (:attr:`Source.within`, #11), since a conversation reaches past them, nor a view's mail,
    whose rows stand for one message each, as a search's hits do (#163)."""
    return conversations and isinstance(source, Source) and source.within is None


def _sources(listed: Listed) -> tuple[Source | Matching, ...]:
    """What a list reads: a folder, each of a unified list's, or a view's mail."""
    return listed.sources if isinstance(listed, Unified) else (listed,)


def _listed_sides(listed: Listed, scope: Scope, conversations: bool) -> list[_Side]:
    """The sides a folder, a unified list or a view's mail reads in a scope: each folder's,
    server first, with its conversations once each. A retired account's conversations are its
    vault copies alone (D7), which its only side gives."""
    return [
        side
        for source in _sources(listed)
        for side in _sides(source, scope, conversations=_grouped(source, conversations))
    ]


# --- Keyset pages -------------------------------------------------------------------------------


def _tie(kind: int, edge_kind: int, alias: str, *, after: bool) -> str:
    """Build the test for a row of a side dated as the edge is: whether it comes after (or
    before) the edge in the list's order.

    Returns:
        A boolean SQL expression over the row and ``:edge_id``.
    """
    if kind != edge_kind:
        return "1" if (kind > edge_kind) == after else "0"
    return f"{alias}.id < :edge_id" if after else f"{alias}.id > :edge_id"


def _read(
    cache: sqlite3.Connection, side: _Side, condition: str, order: str, limit: int, **params: object
) -> list[Edge]:
    """Read some of a side's rows' places in the list.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        side: The side.
        condition: What the rows must meet besides the side's own condition.
        order: The ORDER BY clause, by the side's index.
        limit: The most rows.
        **params: The condition's parameters.

    Returns:
        The rows' places, in the order asked for.
    """
    a = side.alias
    statement = (
        f"SELECT {a}.internal_date, {a}.id FROM {side.rows} "  # noqa: S608 - built from constants
        f"WHERE {side.where} AND {condition} AND {side.leader} ORDER BY {order} LIMIT :limit"
    )
    rows = cache.execute(statement, {**side.params, **params, "limit": limit})
    return [Edge(date, side.kind, row_id) for date, row_id in rows]


def _after(
    cache: sqlite3.Connection,
    side: _Side,
    edge: Edge | None,
    limit: int,
    floor: int | None = None,
) -> list[Edge]:
    """Read a side's first rows after an edge, in the list's order.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        side: The side.
        edge: The edge, or None for the side's first rows.
        limit: The most rows.
        floor: Read no dated row older than this, as another side has a page by then.

    Returns:
        The rows' places, in order.
    """
    a = side.alias
    dated: list[Edge] = []
    if edge is None or edge.date is not None:
        conditions = [f"{a}.internal_date IS NOT NULL"]
        params: dict[str, object] = {}
        if edge is not None:
            tie = _tie(side.kind, edge.kind, a, after=True)
            conditions.append(
                f"{a}.internal_date <= :edge_date AND ({a}.internal_date < :edge_date OR {tie})"
            )
            params.update(edge_date=edge.date, edge_id=edge.id)
        if floor is not None:
            conditions.append(f"{a}.internal_date >= :floor")
            params["floor"] = floor
        order = f"{a}.internal_date DESC, {a}.id DESC"
        dated = _read(cache, side, " AND ".join(conditions), order, limit, **params)
        if len(dated) == limit or floor is not None:
            return dated
    if edge is None or edge.date is not None:
        condition, params = f"{a}.internal_date IS NULL", {}
    elif side.kind != edge.kind:
        if side.kind < edge.kind:
            return []  # This side's undated rows all come before the edge.
        condition, params = f"{a}.internal_date IS NULL", {}
    else:
        condition = f"{a}.internal_date IS NULL AND {a}.id < :edge_id"
        params = {"edge_id": edge.id}
    undated = _read(cache, side, condition, f"{a}.id DESC", limit - len(dated), **params)
    return dated + undated


def _before(
    cache: sqlite3.Connection,
    side: _Side,
    edge: Edge | None,
    limit: int,
    ceiling: int | None = None,
) -> list[Edge]:
    """Read a side's last rows before an edge, nearest first: the list's order, reversed.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        side: The side.
        edge: The edge, or None for the side's last rows.
        limit: The most rows.
        ceiling: Read no dated row newer than this, as another side has a page by then.

    Returns:
        The rows' places, nearest the edge first.
    """
    a = side.alias
    undated: list[Edge] = []
    if edge is None or edge.date is None:
        if edge is None or side.kind < edge.kind:
            condition, params = f"{a}.internal_date IS NULL", {}
        elif side.kind > edge.kind:
            condition, params = "0", {}
        else:
            condition = f"{a}.internal_date IS NULL AND {a}.id > :edge_id"
            params = {"edge_id": edge.id}
        if condition != "0":
            undated = _read(cache, side, condition, f"{a}.id ASC", limit, **params)
        if len(undated) == limit:
            return undated
    conditions = [f"{a}.internal_date IS NOT NULL"]
    params = {}
    if edge is not None and edge.date is not None:
        tie = _tie(side.kind, edge.kind, a, after=False)
        conditions.append(
            f"{a}.internal_date >= :edge_date AND ({a}.internal_date > :edge_date OR {tie})"
        )
        params.update(edge_date=edge.date, edge_id=edge.id)
    if ceiling is not None:
        conditions.append(f"{a}.internal_date <= :ceiling")
        params["ceiling"] = ceiling
    order = f"{a}.internal_date ASC, {a}.id ASC"
    dated = _read(cache, side, " AND ".join(conditions), order, limit - len(undated), **params)
    return undated + dated


def _merge_after(
    cache: sqlite3.Connection, sides: Sequence[_Side], edge: Edge | None, limit: int
) -> list[Edge]:
    """Read the first rows after an edge, across the sides, in the list's order.

    The first side reads its page first; a later side then reads no dated row older than the
    first side's last, when the first side filled its page, since none could be on this page.
    """
    found: list[Edge] = []
    floor: int | None = None
    for number, side in enumerate(sides):
        edges = _after(cache, side, edge, limit, floor if number else None)
        found.extend(edges)
        if number == 0 and len(edges) == limit and edges[-1].date is not None:
            floor = edges[-1].date
    return heapq.nsmallest(limit, found, key=lambda each: each.key)


def _merge_before(
    cache: sqlite3.Connection, sides: Sequence[_Side], edge: Edge | None, limit: int
) -> list[Edge]:
    """Read the last rows before an edge, across the sides, in the list's order."""
    found: list[Edge] = []
    ceiling: int | None = None
    for number, side in enumerate(sides):
        edges = _before(cache, side, edge, limit, ceiling if number else None)
        found.extend(edges)
        if number == 0 and len(edges) == limit and edges[-1].date is not None:
            ceiling = edges[-1].date
    nearest = heapq.nlargest(limit, found, key=lambda each: each.key)
    return nearest[::-1]


#: A named parameter in a side's SQL, such as ``:server_folder``.
_PARAMETER = re.compile(r":([A-Za-z_][A-Za-z0-9_]*)")


def _numbered(side: _Side, number: int) -> _Side:
    """Give a side's parameters names of its own, ending in its number, so that the sides of a
    unified list, whose folders' parameters share names, can be read in one statement."""

    def rename(sql: str) -> str:
        return _PARAMETER.sub(
            lambda found: f":{found[1]}_{number}" if found[1] in side.params else found[0], sql
        )

    return _Side(
        side.kind,
        rename(side.rows),
        rename(side.where),
        {f"{name}_{number}": value for name, value in side.params.items()},
        rename(side.leader),
        None if side.key is None else rename(side.key),
        None if side.shown is None else rename(side.shown),
    )


def _at(
    cache: sqlite3.Connection, sides: Sequence[_Side], size: Size, offset: int, limit: int
) -> list[Edge]:
    """Read the rows at an offset, in the list's order, by reading past every row before it.

    Returns:
        The rows' places, in order.
    """
    if not sides:
        return []
    merged = [_numbered(side, number) for number, side in enumerate(sides)]
    if offset < size.dated:
        parts = [
            f"SELECT {side.kind} AS kind, {side.alias}.id AS id, "  # noqa: S608 - constants
            f"{side.alias}.internal_date AS date FROM {side.rows} "
            f"WHERE {side.where} AND {side.alias}.internal_date IS NOT NULL AND {side.leader}"
            for side in merged
        ]
        order = "date DESC, kind ASC, id DESC"
        skip = offset
    else:
        parts = [
            f"SELECT {side.kind} AS kind, {side.alias}.id AS id, NULL AS date "  # noqa: S608
            f"FROM {side.rows} WHERE {side.where} AND {side.alias}.internal_date IS NULL "
            f"AND {side.leader}"
            for side in merged
        ]
        order = "kind ASC, id DESC"
        skip = offset - size.dated
    params: dict[str, object] = {}
    for side in merged:
        params.update(side.params)
    statement = (
        " UNION ALL ".join(parts) + f" ORDER BY {order} LIMIT :limit OFFSET :offset"  # noqa: S608
    )
    rows = cache.execute(statement, {**params, "limit": limit, "offset": skip}).fetchall()
    found = [Edge(date, kind, row_id) for kind, row_id, date in rows]
    if found and len(found) < limit and offset < size.dated:
        found += _merge_after(cache, sides, found[-1], limit - len(found))  # The undated rows.
    return found


def page(
    cache: sqlite3.Connection,
    source: Listed,
    scope: Scope,
    *,
    after: Edge | None = None,
    before: Edge | None = None,
    offset: int | None = None,
    size: Size | None = None,
    limit: int = PAGE,
    conversations: bool = False,
) -> list[Row]:
    """Read a page of a folder's rows, in the list's order, with their states.

    Give at most one of ``after``, ``before`` and ``offset``; with none, the first page. Every
    statement reads one snapshot of both databases.

    Args:
        cache: The header cache, with ``vault.db`` attached
            (:func:`~mail_archive.core.state.attach_vault`).
        source: The folder, a unified list of folders (#12), or a view's mail (#163), whose
            rows each say the folder they are in (:attr:`Row.place`).
        scope: Which of its rows.
        after: Read the rows after this edge.
        before: Read the rows before this edge: the page that ends just before it.
        offset: Read the rows from this offset, counting from 0, by reading past those before.
        size: The folder's size in the scope, from :func:`size`, which an offset needs; read
            again when not given.
        limit: The most rows.
        conversations: List each conversation once, at its newest row, with its messages
            (#10), but in a retired account's folder (D7). ``size`` must then be counted the
            same way.

    Returns:
        The rows, in order: fewer than ``limit`` at an end of the folder.

    Raises:
        ValueError: If more than one of ``after``, ``before`` and ``offset`` is given, or
            ``limit`` is below 1 or ``offset`` below 0.
    """
    if sum(option is not None for option in (after, before, offset)) > 1:
        raise ValueError("a page starts after an edge, ends before one, or is at an offset")
    if limit < 1 or (offset is not None and offset < 0):
        raise ValueError(f"no page with limit {limit} and offset {offset}")
    sides = _listed_sides(source, scope, conversations)
    with read_transaction(cache):
        if before is not None:
            edges = _merge_before(cache, sides, before, limit)
        elif offset is not None:
            known = size if size is not None else _size(cache, sides)
            edges = _at(cache, sides, known, offset, limit)
        else:
            edges = _merge_after(cache, sides, after, limit)
        return _shown(cache, _rows(cache, edges), source, scope, conversations)


def last_page(
    cache: sqlite3.Connection,
    source: Listed,
    scope: Scope,
    *,
    limit: int = PAGE,
    conversations: bool = False,
) -> list[Row]:
    """Read the last rows of a folder, in the list's order: the oldest, then the undated.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        source: The folder, a unified list of folders, or a view's mail.
        scope: Which of its rows.
        limit: The most rows.
        conversations: List each conversation once, as :func:`page` does.

    Returns:
        The rows, in order.
    """
    sides = _listed_sides(source, scope, conversations)
    with read_transaction(cache):
        found = _rows(cache, _merge_before(cache, sides, None, limit))
        return _shown(cache, found, source, scope, conversations)


def _shown(
    cache: sqlite3.Connection, found: list[Row], source: Listed, scope: Scope, conversations: bool
) -> list[Row]:
    """Give a page's rows what the list shows of them besides: a folder's, their
    conversations; a view's mail's, the folder each is in, as a search's hits say theirs, and of
    each row it keeps that its query no longer matches, that it doesn't match (#404)."""
    if isinstance(source, Matching):
        placed = _placed(cache, found)
        kept = {(row.kind, row.id) for row in placed} & set(source.kept)
        if not kept:
            return placed
        matched = _matched(cache, source, scope, kept)
        return [
            replace(row, matches=False) if (row.kind, row.id) in kept - matched else row
            for row in placed
        ]
    return _with_conversations(cache, found, source) if conversations else found


def size(
    cache: sqlite3.Connection,
    source: Listed,
    scope: Scope,
    *,
    conversations: bool = False,
) -> Size:
    """Count a folder's rows in a scope, the list's length.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        source: The folder, a unified list of folders, or a view's mail.
        scope: Which of its rows.
        conversations: Count each conversation once, as :func:`page` lists them.

    Returns:
        How many rows it lists, and how many of them are dated.
    """
    with read_transaction(cache):
        return _size(cache, _listed_sides(source, scope, conversations))


def _size(cache: sqlite3.Connection, sides: Sequence[_Side]) -> Size:
    """Count the rows of some sides: with conversations, their conversations, each of which
    shows once, dated when any of its rows is, since a dated row comes before an undated one."""
    rows = dated = 0
    for side in sides:
        a = side.alias
        if side.key is None:
            counted = f"count(*), count({a}.internal_date)"
        else:
            counted = (
                f"count(DISTINCT {side.key}), "
                f"count(DISTINCT CASE WHEN {a}.internal_date IS NOT NULL THEN {side.key} END)"
            )
        statement = f"SELECT {counted} FROM {side.rows} WHERE {side.where}"  # noqa: S608
        each, each_dated = cache.execute(statement, side.params).fetchone()
        rows += each
        dated += each_dated
    return Size(rows, dated)


# --- The rows themselves ------------------------------------------------------------------------

#: A server row's indexed body "b", for a row whose headers sync couldn't read, which is all its
#: headers can come from.
_SERVER_BODY = """b.account = s.account AND (
    (s.identity IS NOT NULL AND b.identity = s.identity)
    OR (s.identity IS NULL AND b.uidvalidity = s.uidvalidity AND b.uid = s.uid
        AND b.folder = (SELECT name FROM folders WHERE id = s.folder_id))
)"""

#: That a body "b" is a vault row "v"'s, in its folder "vf", by the row's key. A body has one key
#: of one kind, unique in its account (cache migration 0004), so at most one is.
_VAULT_BODY_KEY = """b.account = v.account AND (
    (v.identity IS NOT NULL AND b.identity = v.identity)
    OR (v.identity IS NULL AND vf.name IS NOT NULL AND v.uid IS NOT NULL
        AND b.folder = vf.name AND b.uidvalidity = v.uidvalidity AND b.uid = v.uid)
    OR (v.identity IS NULL AND (vf.name IS NULL OR v.uid IS NULL) AND b.sha256 = v.sha256)
)"""

#: A vault row's folder "vf".
_VAULT_FOLDER_JOIN = f"JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id"

#: A vault row's indexed body "b", if any, by its key.
_VAULT_BODY_JOIN = f"LEFT JOIN bodies b ON {_VAULT_BODY_KEY}"

#: A vault row's cache row "o" where it was archived from, if the cache still has one, in that
#: row's folder "g".
_VAULT_CACHE_JOINS = """LEFT JOIN folders g ON g.account = vf.account AND g.name = vf.name
LEFT JOIN server_messages o
    ON o.folder_id = g.id AND o.uidvalidity = v.uidvalidity AND o.uid = v.uid"""

#: A vault row's folder "vf", its indexed body "b", if any, by its key; and its cache row "o"
#: where it was archived from, if the cache still has one, in that row's folder "g".
_VAULT_JOINS = f"{_VAULT_FOLDER_JOIN}\n{_VAULT_BODY_JOIN}\n{_VAULT_CACHE_JOINS}"

#: What a server row "s" joins for what it shows: its indexed body "b" when sync couldn't read
#: its headers, which is all they can come from then.
SERVER_SHOWN_JOINS = f"LEFT JOIN bodies b ON s.unreadable_headers = 1 AND {_SERVER_BODY}"

#: What a vault row "v" joins for what it shows: its folder "vf", its body "b" and its cache row
#: "o".
VAULT_SHOWN_JOINS = _VAULT_JOINS

#: What a row shows, with those joins: a server row's sender's name and address, and subject;
#: then a vault row's, from its own bytes' headers, else its cache row's. Untrusted text (D20).
SERVER_FROM_NAME = "coalesce(s.from_name, b.from_name)"
SERVER_FROM_ADDRESS = "coalesce(s.from_address, b.from_address)"
SERVER_SUBJECT = "coalesce(s.subject, b.subject)"
VAULT_FROM_NAME = "coalesce(b.from_name, o.from_name)"
VAULT_FROM_ADDRESS = "coalesce(b.from_address, o.from_address)"
VAULT_SUBJECT = "coalesce(b.subject, o.subject)"

#: The sender's address a server row "s" shows, as SERVER_FROM_ADDRESS, without its joins: for a
#: condition on a side's rows (:class:`Within`). A row has one body at most.
SERVER_ADDRESS_ALONE = (
    "coalesce(s.from_address, (SELECT b.from_address FROM bodies b "  # noqa: S608 - constants
    f"WHERE s.unreadable_headers = 1 AND {_SERVER_BODY}))"
)

#: The sender's name and the subject a server row "s" shows, as SERVER_FROM_NAME and
#: SERVER_SUBJECT, without their joins: for a statement over many rows, of which only those whose
#: headers sync couldn't read have a body.
SERVER_NAME_ALONE = (
    "coalesce(s.from_name, (SELECT b.from_name FROM bodies b "  # noqa: S608 - constants
    f"WHERE s.unreadable_headers = 1 AND {_SERVER_BODY}))"
)
SERVER_SUBJECT_ALONE = (
    "coalesce(s.subject, (SELECT b.subject FROM bodies b "  # noqa: S608 - constants
    f"WHERE s.unreadable_headers = 1 AND {_SERVER_BODY}))"
)

#: The sender's address a vault row "v", in its folder "vf", shows, as VAULT_FROM_ADDRESS,
#: without its joins. A row has one body and one cache row at most.
VAULT_ADDRESS_ALONE = (
    f"coalesce((SELECT b.from_address FROM bodies b WHERE {_VAULT_BODY_KEY}), "  # noqa: S608
    "(SELECT o.from_address FROM folders g JOIN server_messages o "
    "ON o.folder_id = g.id AND o.uidvalidity = v.uidvalidity AND o.uid = v.uid "
    "WHERE g.account = vf.account AND g.name = vf.name))"
)


class _Fields(NamedTuple):
    """What a row shows, besides its state: :class:`Row`'s fields of the same names."""

    date: int | None
    from_name: str | None
    from_address: str | None
    subject: str | None
    unread: bool
    starred: bool
    attachment: bool
    account: str


def _flags(flags: str | None) -> tuple[bool, bool]:
    """Read a header cache row's flags.

    Returns:
        Whether it is unread, and whether it is starred. Unknown flags read as neither.
    """
    if flags is None:
        return False, False
    try:
        listed = json.loads(flags)
    except ValueError:
        return False, False
    if not isinstance(listed, list):
        return False, False
    return "\\Seen" not in listed, "\\Flagged" in listed


#: A vault file name's Maildir letters, after ``:2,`` or ``;2,`` (D2).
_FILE_LETTERS = re.compile(r"[:;]2,([A-Za-z]*)\.eml\Z")


def _file_flags(file_name: str) -> tuple[bool, bool]:
    """Read a vault file's flags from its name's Maildir letters (D2).

    Returns:
        Whether it is unread, and whether it is starred.
    """
    found = _FILE_LETTERS.search(file_name)
    if found is None:
        return False, False
    letters = found.group(1)
    return "S" not in letters, "F" in letters


def _rows(cache: sqlite3.Connection, edges: Sequence[Edge]) -> list[Row]:
    """Read the rows at some places, in that order, with their states.

    Returns:
        The rows. One that went between the statements is left out; within one snapshot, none.
    """
    server_ids = [edge.id for edge in edges if edge.kind == SERVER]
    vault_ids = [edge.id for edge in edges if edge.kind == VAULT]
    found: dict[tuple[int, int], _Fields] = {}
    if server_ids:
        statement = f"""
            SELECT s.id, s.internal_date, {SERVER_FROM_NAME}, {SERVER_FROM_ADDRESS},
                {SERVER_SUBJECT}, s.flags, coalesce(s.has_attachment, b.has_attachment, 0),
                s.account
            FROM server_messages s {SERVER_SHOWN_JOINS}
            WHERE s.id IN (SELECT value FROM json_each(?))
            """  # noqa: S608 - built from constants
        for row_id, date, name, address, subject, flags, attachment, account in cache.execute(
            statement, (json.dumps(server_ids),)
        ):
            unread, starred = _flags(flags)
            fields = _Fields(
                date, name, address, subject, unread, starred, bool(attachment), account
            )
            found[SERVER, row_id] = fields
    if vault_ids:
        statement = f"""
            SELECT v.id, coalesce(v.internal_date, o.internal_date, b.date),
                {VAULT_FROM_NAME}, {VAULT_FROM_ADDRESS}, {VAULT_SUBJECT}, v.file_name,
                coalesce(b.has_attachment, o.has_attachment, 0), v.account
            FROM {VAULT_SCHEMA}.messages v {VAULT_SHOWN_JOINS}
            WHERE v.id IN (SELECT value FROM json_each(?))
            """  # noqa: S608 - built from constants
        for row_id, date, name, address, subject, file_name, attachment, account in cache.execute(
            statement, (json.dumps(vault_ids),)
        ):
            unread, starred = _file_flags(file_name)
            fields = _Fields(
                date, name, address, subject, unread, starred, bool(attachment), account
            )
            found[VAULT, row_id] = fields
    states = {(SERVER, key): state for key, state in server_row_states(cache, server_ids).items()}
    states |= {(VAULT, key): state for key, state in vault_row_states(cache, vault_ids).items()}
    rows = []
    for edge in edges:
        key = (edge.kind, edge.id)
        fields = found.get(key)
        state = states.get(key)
        if fields is None or state is None:
            continue
        *shown, account = fields
        rows.append(Row(edge.kind, edge.id, edge.date, *shown, state=state, account=account))
    return rows


def rows(cache: sqlite3.Connection, edges: Sequence[Edge]) -> list[Row]:
    """Read the rows at some places, in that order, with their states, on one snapshot.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        edges: The places, such as a search's hits'.

    Returns:
        The rows; one that is gone is left out.
    """
    with read_transaction(cache):
        return _rows(cache, edges)


# --- Conversations (#10) ------------------------------------------------------------------------

#: The present server rows of some threads (``:threads``, a JSON list), with each one's key: its
#: identity, which every copy of its message shares, else its own; and whether it is in the
#: folder ``:prefer``, whose copy of a message stands for it.
_SERVER_MEMBERS = """
SELECT s.thread, s.id, s.internal_date, coalesce(s.internal_date, s.date),
    coalesce(s.identity, 's' || s.id), s.folder_id IS :prefer, s.from_name, s.from_address
FROM server_messages s
WHERE s.thread IN (SELECT value FROM json_each(:threads)) AND s.present = 1
"""


def _vault_members(*, retired: bool) -> str:
    """Build the statement that reads some threads' vault copies, with each one's key, as
    :data:`_SERVER_MEMBERS` gives a server row's, and its folder, so that a list's own copy of a
    message can stand for it there (#224).

    The copies are found as their threads are
    (:data:`~mail_archive.core.conversations.VAULT_THREAD`): through their rows of the header
    cache, by identity or provenance; else through their own rows of ``bodies``, as for mail
    that left the server before this cache.db was made (#103), whose senders come from there.

    Args:
        retired: The account is retired (D7): nothing reads its server, so its rows show
            nowhere and every copy of a conversation is one of its messages. Else only the
            copies the server has no present copy of are, the rest showing as their server
            rows.

    Returns:
        The statement.
    """
    gone = "" if retired else "o.present = 0 AND "
    kept = "" if retired else f"AND NOT {VAULT_ON_SERVER} "
    return f"""
SELECT o.thread, v.id, v.internal_date, coalesce(v.internal_date, o.internal_date, o.date),
    coalesce(v.identity, 'v' || v.id), v.folder_id, o.from_name, o.from_address
FROM server_messages o
    JOIN {VAULT_SCHEMA}.messages v ON v.account = o.account AND v.identity = o.identity
    JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id
WHERE o.thread IN (SELECT value FROM json_each(:threads)) AND {gone}
    o.identity IS NOT NULL AND v.missing_since IS NULL {kept}
UNION
SELECT o.thread, v.id, v.internal_date, coalesce(v.internal_date, o.internal_date, o.date),
    coalesce(v.identity, 'v' || v.id), v.folder_id, o.from_name, o.from_address
FROM server_messages o JOIN folders g ON g.id = o.folder_id
    JOIN {VAULT_SCHEMA}.folders vf ON vf.account = g.account AND vf.name = g.name
    JOIN {VAULT_SCHEMA}.messages v
        ON v.folder_id = vf.id AND v.uidvalidity = o.uidvalidity AND v.uid = o.uid
WHERE o.thread IN (SELECT value FROM json_each(:threads)) AND {gone}
    v.missing_since IS NULL {kept}
UNION
{
        own_copies(
            "b.thread, v.id, v.internal_date, coalesce(v.internal_date, b.date), "
            "coalesce(v.identity, 'v' || v.id), v.folder_id, b.from_name, b.from_address",
            "b.thread IN (SELECT value FROM json_each(:threads)) AND v.missing_since IS NULL "
            + ("" if retired else f"AND NOT {VAULT_ON_SERVER}"),
        )
    }
"""  # noqa: S608 - built from constants


#: The vault copies of some threads' messages that the server has no present copy of.
_VAULT_MEMBERS = _vault_members(retired=False)

#: Every vault copy of some threads' messages, for a retired account (D7).
_RETIRED_MEMBERS = _vault_members(retired=True)


@dataclass(frozen=True, slots=True)
class _Members:
    """A conversation's messages, oldest first, and who wrote them, each once."""

    edges: tuple[Edge, ...]
    senders: tuple[tuple[str | None, str | None], ...]


def _conversations(
    cache: sqlite3.Connection,
    threads: Iterable[int],
    prefer: int | None,
    *,
    vault_folders: Iterable[int] = (),
    retired: bool = False,
    hits: Sequence[tuple[int, int]] = (),
) -> dict[int, _Members]:
    """Read some conversations' messages: each thread's present server rows, a message once,
    and its vault copies the server has no present copy of, as the All scope counts them.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        threads: The threads.
        prefer: The folder whose copy of a message stands for it, as the list's own; None for
            the first copy.
        vault_folders: The vault folders whose copy of a message stands for it before its other
            vault copies, as the list's own (:attr:`Source.vault_folders`, #224), as ``prefer``
            does among its server rows; none for the first copy, by row id.
        retired: The threads' account is retired (D7): a conversation's messages are its vault
            copies alone, every one of them, since nothing reads its server, so none of its
            server rows is read here.
        hits: A search's hits, newest first, each as ``(kind, id)``: a hit stands for its
            message before any other copy, the first of them before the rest, so that the
            thread view's messages are the copies the search found (#289); none by default.

    Returns:
        Each thread's messages, by its id; none for a thread with none.
    """
    listed = sorted(set(threads))
    if not listed:
        return {}
    params = {"threads": json.dumps(listed), "prefer": prefer}
    first = {key: index for index, key in enumerate(hits)}
    # Each thread's messages by key: how its copy was chosen, its order, its place and sender.
    found: dict[
        int, dict[str, tuple[tuple[int, bool, int], tuple[bool, int, int, int], Edge, tuple]]
    ]
    found = {}
    if not retired:
        for thread, row_id, internal, shown, key, preferred, name, address in cache.execute(
            _SERVER_MEMBERS, params
        ):
            chosen = found.setdefault(thread, {})
            rank = (first.get((SERVER, row_id), len(first)), not preferred, row_id)
            held = chosen.get(key)
            if held is None or rank < held[0]:
                order = (shown is None, shown or 0, SERVER, row_id)
                chosen[key] = (rank, order, Edge(internal, SERVER, row_id), (name, address))
    own = frozenset(vault_folders)
    statement = _RETIRED_MEMBERS if retired else _VAULT_MEMBERS
    # A message's server row, read above, stands for it before any copy; of its copies, a
    # search's hit, then one in the list's own folder, else the first by row id.
    copies = sorted(
        cache.execute(statement, params),
        key=lambda each: (first.get((VAULT, each[1]), len(first)), each[5] not in own, each[1]),
    )
    for thread, row_id, internal, shown, key, folder, name, address in copies:
        chosen = found.setdefault(thread, {})
        if key not in chosen:
            rank = (first.get((VAULT, row_id), len(first)), folder not in own, row_id)
            order = (shown is None, shown or 0, VAULT, row_id)
            chosen[key] = (rank, order, Edge(internal, VAULT, row_id), (name, address))
    result: dict[int, _Members] = {}
    for thread, chosen in found.items():
        ordered = sorted(chosen.values(), key=lambda each: each[1])
        senders: list[tuple[str | None, str | None]] = []
        seen: set[str] = set()
        for *_, (name, address) in ordered:
            mark = address or (" ".join(name.split()).casefold() if name else None)
            if mark and mark not in seen:
                seen.add(mark)
                senders.append((name, address))
        result[thread] = _Members(tuple(each[2] for each in ordered), tuple(senders))
    return result


def _threads(
    cache: sqlite3.Connection, keys: Sequence[tuple[int, int]]
) -> dict[tuple[int, int], int]:
    """Read the threads of some rows: a server row's own, and a vault copy's
    :data:`~mail_archive.core.conversations.VAULT_THREAD`, worked out once for each row
    (:data:`~mail_archive.core.conversations.VAULT_THREAD_TABLE`, #160). A folder's rows and a
    search's hits are gathered through it alike (#158), so another way of threading a copy
    changes both.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        keys: The rows, each as ``(kind, id)``.

    Returns:
        Each row's thread, by its key; none for a row without one yet.
    """
    threads: dict[tuple[int, int], int] = {}
    server_ids = [row_id for kind, row_id in keys if kind == SERVER]
    vault_ids = [row_id for kind, row_id in keys if kind == VAULT]
    if server_ids:
        for row_id, thread in cache.execute(
            "SELECT id, thread FROM server_messages "
            "WHERE id IN (SELECT value FROM json_each(?)) AND thread IS NOT NULL",
            (json.dumps(server_ids),),
        ):
            threads[SERVER, row_id] = thread
    if vault_ids:
        statement = f"""
            SELECT v.id, vt.value
            FROM {VAULT_SCHEMA}.messages v JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id
                CROSS JOIN {VAULT_THREAD_TABLE} vt
            WHERE v.id IN (SELECT value FROM json_each(?))
            """  # noqa: S608 - built from constants
        for row_id, thread in cache.execute(statement, (json.dumps(vault_ids),)):
            if thread is not None:
                threads[VAULT, row_id] = thread
    return threads


def _with_conversations(
    cache: sqlite3.Connection, found: list[Row], listed: Source | Unified
) -> list[Row]:
    """Give each row its conversation: its thread, the thread's messages and their senders; but
    the rows of only some of a folder's (#11), which stand for one message each. Each folder's
    own copy of a message stands for it: its server row there, or of its vault copies, the one
    archived from there (#224); a retired account's conversations are its vault copies alone
    (D7)."""
    folders = {
        source.account: source
        for source in _sources(listed)
        if _grouped(source, conversations=True)
    }
    grouped = [row for row in found if row.account in folders]
    threads = _threads(cache, [(row.kind, row.id) for row in grouped])
    by_account: dict[str, list[int]] = {}
    for row in grouped:
        thread = threads.get((row.kind, row.id))
        if thread is not None and row.account is not None:
            by_account.setdefault(row.account, []).append(thread)
    members: dict[int, _Members] = {}
    for account, ids in by_account.items():
        source = folders[account]
        members |= _conversations(
            cache,
            ids,
            source.server_folder,
            vault_folders=source.vault_folders,
            retired=source.retired,
        )
    shown = []
    for row in found:
        thread = threads.get((row.kind, row.id))
        held = members.get(thread) if thread is not None else None
        if held is None:
            shown.append(row)
        else:
            shown.append(replace(row, thread=thread, members=held.edges, senders=held.senders))
    return shown


def conversation_rows(
    cache: sqlite3.Connection, members: Sequence[Edge], hits: Sequence[Edge] = ()
) -> list[Row]:
    """Read a conversation's messages as rows, in that order, each with the folder it is in, on
    one snapshot: what the thread view and the list's expanded conversation show.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        members: The messages, such as a row's :attr:`Row.members`.
        hits: For a search's conversation, its hits (:attr:`Row.hits`, #289): each message then
            says whether it is one of them (:attr:`Row.matches`), so that the matches are told
            apart, and ``x`` and ``e`` take only them. None by default.

    Returns:
        The rows; one that is gone is left out.
    """
    with read_transaction(cache):
        found = _placed(cache, _rows(cache, members))
    if not hits:
        return found
    matched = {(edge.kind, edge.id) for edge in hits}
    return [replace(row, matches=(row.kind, row.id) in matched) for row in found]


def _placed(cache: sqlite3.Connection, found: list[Row]) -> list[Row]:
    """Give some rows the folder each is in (:attr:`Row.place`): a server row's, and the one a
    vault copy was archived from, as a search's hit names it."""
    server_ids = [row.id for row in found if row.kind == SERVER]
    vault_ids = [row.id for row in found if row.kind == VAULT]
    places: dict[tuple[int, int], str] = {}
    if server_ids:
        for row_id, name in cache.execute(
            "SELECT s.id, f.name FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE s.id IN (SELECT value FROM json_each(?))",
            (json.dumps(server_ids),),
        ):
            places[SERVER, row_id] = name
    if vault_ids:
        statement = f"""
            SELECT v.id, {VAULT_FOLDER_NAME} FROM {VAULT_SCHEMA}.messages v
                JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id
            WHERE v.id IN (SELECT value FROM json_each(?))
            """  # noqa: S608 - built from constants
        for row_id, name in cache.execute(statement, (json.dumps(vault_ids),)):
            places[VAULT, row_id] = name
    return [replace(row, place=places.get((row.kind, row.id))) for row in found]


def conversation(
    cache: sqlite3.Connection,
    thread: int,
    *,
    folder: int | None = None,
    vault_folders: Iterable[int] = (),
    retired: bool = False,
) -> list[Row]:
    """Read a conversation's messages as rows, oldest first, as a row of it would list them.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        thread: Its thread id.
        folder: The folder whose copy of a message stands for it; None for the first copy.
        vault_folders: The vault folders whose copy of a message stands for it before its other
            vault copies, as a folder's own (:attr:`Source.vault_folders`, #224); none for the
            first copy.
        retired: Its account is retired (D7): its messages are its vault copies alone, as a
            retired folder's rows carry them (:func:`page`).

    Returns:
        The rows, each with the folder it is in; none for a thread with no messages.
    """
    with read_transaction(cache):
        found = _conversations(
            cache, (thread,), folder, vault_folders=vault_folders, retired=retired
        )
        members = found.get(thread)
        return conversation_rows(cache, members.edges) if members is not None else []


def server_ids(cache: sqlite3.Connection, source: Source) -> list[int]:
    """Read the ids of a folder's server rows, as its list shows them: on a Gmail view, All
    Mail's rows with its label or flag. An archive of a Gmail view selects them by id, since
    Gmail's mail is archived from All Mail (D2).

    Args:
        cache: The header cache.
        source: The folder.

    Returns:
        The ``server_messages`` ids, oldest row first; none when the server lists no such folder.
    """
    side = _server_side(source)
    if side is None:
        return []
    statement = f"SELECT s.id FROM {side.rows} WHERE {side.where} ORDER BY s.id"  # noqa: S608
    with read_transaction(cache):
        return [row_id for (row_id,) in cache.execute(statement, side.params)]


def server_rows(cache: sqlite3.Connection, source: Listed, scope: Scope) -> dict[str, list[int]]:
    """Read the server rows a list lists in a scope, by account: a folder's, those of each
    folder of a unified list, or a view's (#163), for archiving them. The Vault scope lists
    none.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        source: The folder, the unified list or the view's mail, such as kept to an Explorer
            group's rows (:func:`kept_to`).
        scope: Which of its rows.

    Returns:
        The ``server_messages`` ids of each account, oldest row first.
    """
    found: dict[str, list[int]] = {}
    with read_transaction(cache):
        for side in _listed_sides(source, scope, conversations=False):
            if side.kind != SERVER:
                continue
            statement = f"SELECT s.account, s.id FROM {side.rows} WHERE {side.where}"  # noqa: S608
            for account, row_id in cache.execute(statement, side.params):
                found.setdefault(account, []).append(row_id)
    return {account: sorted(ids) for account, ids in found.items()}


def _both(first: Within | None, second: Within | None) -> Within | None:
    """Rows that meet both of two conditions; either, when the other is None."""
    if first is None or second is None:
        return first or second
    return Within(
        f"({first.server}) AND ({second.server})",
        f"({first.vault}) AND ({second.vault})",
        first.params + second.params,
    )


def kept_to(source: Listed, within: Within | None) -> Listed:
    """Keep what a list reads to the rows that also meet a condition, such as an Explorer
    group's (#11): a folder's rows, each folder's of a unified list, or a view's mail (#163).

    Args:
        source: The folder, the unified list or the view's mail.
        within: The condition; None for all of its rows.

    Returns:
        The same, kept to those rows, each listed on its own.
    """
    if within is None:
        return source
    if isinstance(source, Unified):
        return Unified(tuple(replace(s, within=_both(s.within, within)) for s in source.sources))
    return replace(source, within=_both(source.within, within))


def restriction(source: Source | Unified) -> Restriction:
    """Say what a search must also meet to find only a folder's mail, or only the rows of it
    that its :attr:`Source.within` gives, such as an Explorer group's (#11); or those of any
    folder of a unified list, such as All Inboxes (#163).

    A search finds each message once, as the All scope lists it: the server's rows, and the
    vault copies the server has no present copy of. So this keeps its server side to the
    folder's present rows, a Gmail view's label or flag included, and its vault side to the
    copies archived from the folder; the search leaves out those the server has.

    Args:
        source: The folder, or the unified list.

    Returns:
        The conditions, with parameters of their own names.
    """
    sources = source.sources if isinstance(source, Unified) else (source,)
    servers: list[str] = []
    vaults: list[str] = []
    params: dict[str, object] = {}
    for index, each in enumerate(sources):
        sides = (_server_side(each), _vault_side(each, only_off_server=False))
        for number, side in enumerate(sides, 1):
            if side is None:
                continue
            renamed = _numbered(side, 2 * index + number)  # A folder's alone: 1, then 2.
            (servers if number == 1 else vaults).append(renamed.where)
            params.update(renamed.params)
    return Restriction(_any(servers), _any(vaults), params)


def _any(conditions: Sequence[str]) -> str:
    """Rows that meet any of some conditions: ``0`` for none."""
    if len(conditions) < 2:
        return conditions[0] if conditions else "0"
    return " OR ".join(f"({condition})" for condition in conditions)


def _also(first: Query, then: Query | str) -> Query:
    """A query whose terms are both queries', all of which must match."""
    second = parse_query(then) if isinstance(then, str) else then
    return Query((*first.terms, *second.terms))


@dataclass(frozen=True, slots=True)
class Found:
    """What a search found, as the list shows it.

    Attributes:
        rows: The messages, newest first: a row each, or, gathered (#289), a row for each
            conversation, at its newest hit, that stands for its hits alone (:attr:`Row.hits`).
        places: Each hit's account and folder, by its kind and id: where a search's hit is,
            which a folder's rows don't need. Folder names are untrusted text (D20).
        more: Whether more messages match than these.
        conversations: How many conversations hold the hits, once gathered (#289), as
            ``mail-archive search`` prints them; 0 when they weren't.
        kept_places: Each kept message's account and folder, by its kind and id (#404), as
            :attr:`places` gives a hit's, so that what acts on a message finds where it is: a
            kept message is no hit. Folder names are untrusted text (D20).
    """

    rows: list[Row]
    places: dict[tuple[int, int], tuple[str, str]]
    more: bool
    conversations: int = 0
    kept_places: dict[tuple[int, int], tuple[str, str]] = field(default_factory=dict)

    def place_of(self, key: tuple[int, int]) -> tuple[str, str] | None:
        """Where a message the rows hold is: a hit's place, else a kept message's (#404).

        Args:
            key: The message, as ``(kind, id)``.

        Returns:
            Its account and folder; None for a message of a conversation that the search
            neither finds nor keeps, which its own row says.
        """
        return self.places.get(key) or self.kept_places.get(key)

    @property
    def matches(self) -> int:
        """How many messages it found: its hits, each with its place, however its rows gather
        them."""
        return len(self.places)


def found(
    cache: sqlite3.Connection,
    query: Query | str,
    *,
    account: str | None = None,
    retired: Iterable[str] = (),
    limit: int = PAGE,
    tz: tzinfo | None = None,
    me: Iterable[str] = (),
    now: datetime | None = None,
    source: Listed | None = None,
    conversations: bool = False,
    kept: Sequence[tuple[int, int]] = (),
    alone: tuple[int, int] | None = None,
) -> Found:
    """Run a search (:func:`~mail_archive.core.search.search`), and read its hits as the list's
    rows, on one snapshot. A saved view (#12) runs this way too.

    With ``conversations``, as the TUI's search and its views read them (#289), the hits are
    gathered into their conversations (:func:`gathered`), as ``mail-archive search`` prints
    them: a conversation of more than one message with more than one hit shows once, at its
    newest hit, and stands for its hits alone (:attr:`Row.hits`), its thread view showing the
    whole conversation (:attr:`Row.members`); any other hit is its own row, as without.

    ``kept`` are messages the list shows under its cursor, which a search run again keeps
    listed as they were, though it no longer finds them, as once the read mark has made the
    message the reader shows read (#404): each still there is read as a hit would be, in its
    place in the search's order, and gathered with its conversation's hits, so that a
    conversation's row stands for the same hits as before. None of them counts: they are no
    hit's :attr:`Found.places`, but in :attr:`Found.kept_places`, nor of
    :attr:`Found.conversations` but where a hit is too. One on a row of its own says
    :attr:`Row.matches` False, so that ``x`` and ``e`` never take it, and its folder
    (:attr:`Row.place`), as a hit's place says one's. One gone, as after a move or a delete,
    isn't kept.

    ``alone`` is the message on the cursor's row when that row is one message alone: it stays a
    row of its own, though new hits of its conversation, as a reply that has just come in, would
    gather it into a conversation's row, so that the reader keeps the message it shows rather
    than a conversation's newest hit, which it would come to and mark read (#404). Those hits
    gather on a row without it; :attr:`Found.conversations` counts the conversation once.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        query: The query, parsed or as typed.
        account: Only this account's mail; None for every account's.
        retired: The accounts the config file no longer lists (D7), whose hits are their vault
            copies alone; the caller says which ids these are, as :func:`search` explains.
        limit: The most hits.
        tz: The time zone of ``before:`` and ``after:`` days; None for the local one.
        me: My addresses, for ``from:me``, ``to:me`` and ``is:needs-reply``.
        now: The time a time ago, such as ``after:30d``, counts back from; None for now.
        source: Only this folder's mail, or the rows of it its ``within`` gives, as an
            Explorer group's (#11), by :func:`restriction`; or a unified list's folders'; or
            what a view finds (#163), whose query's terms must match too, kept to its
            ``within``. None for every folder's.
        conversations: Gather the hits into their conversations; else a row for each.
        kept: Messages to keep listed though the search no longer finds them, each as
            ``(kind, id)``, as the list keeps the one under its cursor (#404); none by default.
        alone: A message to keep on a row of its own, as ``(kind, id)``, as the list keeps the
            one alone under its cursor (#404); None for none.

    Returns:
        The rows, newest first, with where each hit is.

    Raises:
        QueryError: If the query can't be read.
    """
    within = None
    if isinstance(source, Matching):
        query = _also(source.query, query)
        if source.within is not None:
            restricted = source.within
            within = Restriction(restricted.server, restricted.vault, dict(restricted.params))
    elif source is not None:
        within = restriction(source)
    gone = frozenset(retired)  # Read twice: by the search, and by its gathering.
    with read_transaction(cache):
        results = search(
            cache,
            query,
            account=account,
            retired=gone,
            limit=limit,
            tz=tz,
            me=me,
            now=now,
            within=within,
        )
        places = {_hit_key(hit): (hit.account, hit.folder) for hit in results.hits}
        missing = [key for key in dict.fromkeys(kept) if key not in places]
        held = {_hit_key(hit): hit for hit in hits_of(cache, missing)} if missing else {}
        hits = sorted([*results.hits, *held.values()], key=_search_order) if held else results.hits
        rows = _rows(cache, [_edge(hit) for hit in hits])
        kept_places = {key: (hit.account, hit.folder) for key, hit in held.items()}
        if not conversations:
            return Found(_kept_alone(rows, held), places, results.more, 0, kept_places)
        together = gathered(cache, hits, retired=gone)  # On the search's snapshot.
        counted = sum(any(_hit_key(hit) in places for hit in each.hits) for each in together)
        if alone is not None:
            together = _apart(together, alone, hits)
        shown = _kept_alone(_gathered_rows(rows, together), held)
        return Found(shown, places, results.more, counted, kept_places)


def _apart(together: list[Gathered], alone: tuple[int, int], hits: Sequence[Hit]) -> list[Gathered]:
    """Take one message out of the conversation the search gathers it into, onto a row of its
    own, and leave that conversation's other hits gathered without it, each row where its newest
    hit is in the search's order (#404).

    Args:
        together: The hits, gathered (:func:`gathered`).
        alone: The message, as ``(kind, id)``.
        hits: The hits, in the search's order.

    Returns:
        The hits, gathered so.
    """
    split: list[Gathered] = []
    for each in together:
        mine = tuple(hit for hit in each.hits if _hit_key(hit) == alone)
        if not mine or len(mine) == len(each.hits):
            split.append(each)
            continue
        split.append(Gathered(mine))  # As a hit of no conversation: a row of its own.
        split.append(replace(each, hits=tuple(hit for hit in each.hits if hit not in mine)))
    order = {_hit_key(hit): number for number, hit in enumerate(hits)}
    return sorted(split, key=lambda each: order[_hit_key(each.hits[0])])


def _hit_key(hit: Hit) -> tuple[int, int]:
    """A search's hit, as the list names its row: ``(kind, id)``."""
    return (SERVER if hit.kind == "server" else VAULT, hit.id)


def _search_order(hit: Hit) -> tuple[bool, int, int, int]:
    """Where a hit comes in a search's order (:func:`~mail_archive.core.search.search`): newest
    first, undated last, a server row before a vault copy as new, then by row."""
    kind, row_id = _hit_key(hit)
    return (hit.internal_date is None, -(hit.internal_date or 0), kind, row_id)


def _kept_alone(rows: list[Row], held: dict[tuple[int, int], Hit]) -> list[Row]:
    """Tell each kept message on a row of its own from a hit (#404): it doesn't match, so that
    ``x`` and ``e`` never take it (:attr:`Row.keys`), and it says its folder, as no hit's place
    does.

    Args:
        rows: The rows, as a search's are shown.
        held: The kept messages the search no longer finds, by ``(kind, id)``.

    Returns:
        The rows.
    """
    if not held:
        return rows
    return [
        replace(row, matches=False, place=held[row.kind, row.id].folder)
        if not row.hits and (row.kind, row.id) in held
        else row
        for row in rows
    ]


def _gathered_rows(rows: list[Row], together: Sequence[Gathered]) -> list[Row]:
    """Show a search's hits as their conversations (#289): a conversation of more than one
    message with more than one hit on the page as one row, at its newest hit, which stands for
    its hits alone and holds the conversation's messages for the thread view; any other hit as
    its own row, as ``mail-archive search`` prints them alone or below a line for their
    conversation.

    Args:
        rows: Each hit's row, as the search read them, newest first.
        together: The hits gathered into their conversations (:func:`gathered`).

    Returns:
        The rows, in the order of each conversation's newest hit.
    """
    by_key = {(row.kind, row.id): row for row in rows}
    shown: list[Row] = []
    for conversation in together:
        edges = tuple(_edge(hit) for hit in conversation.hits)
        held = [row for edge in edges if (row := by_key.get((edge.kind, edge.id))) is not None]
        if len(edges) < 2 or conversation.messages < 2 or len(held) < len(edges):
            shown.extend(held)  # One hit, or one message: as a row of one hit is (#289).
            continue
        shown.append(
            replace(
                held[0],
                thread=conversation.thread,
                members=conversation.members,
                senders=conversation.senders,
                hits=edges,
            )
        )
    return shown


def _edge(hit: Hit) -> Edge:
    """A search's hit's place in the list's order."""
    return Edge(hit.internal_date, SERVER if hit.kind == "server" else VAULT, hit.id)


@dataclass(frozen=True, slots=True)
class Gathered:
    """A search's hits of one conversation, gathered as the list gathers a folder's rows (#158).

    Attributes:
        hits: Its hits on the search's page, newest first, in the search's order.
        thread: Its thread id, in its account (#10); None for a hit with no thread yet, which
            stands for a conversation of its own, as in the list.
        messages: How many messages the conversation holds, as its row in the list counts them
            (:attr:`Row.messages`): its present server rows, a message once, and its vault
            copies the server has none of, from every folder; a retired account's, its vault
            copies alone (D7). 1 for a hit with no thread.
        senders: Who wrote them, each once, oldest first, as the list's row names them; empty
            for a hit with no thread. Untrusted text (D20).
        members: Its messages, oldest first, as the list's row holds them (:attr:`Row.members`),
            each hit standing for its message, the newest hit before another copy of the same
            message, so that the thread view shows the copies the search found (#289); empty
            for a hit with no thread.
    """

    hits: tuple[Hit, ...]
    thread: int | None = None
    messages: int = 1
    senders: tuple[tuple[str | None, str | None], ...] = ()
    members: tuple[Edge, ...] = ()


def gathered(
    cache: sqlite3.Connection, hits: Sequence[Hit], *, retired: Iterable[str] = ()
) -> list[Gathered]:
    """Gather a search's hits into their conversations, as the list gathers a folder's rows, on
    one snapshot: each conversation once, where its newest hit is, with every hit of it on the
    page, in the search's order. A hit's conversation is its row's thread, read as the list
    reads a row's (:func:`_threads`), so the two agree; a hit without one yet stands alone, as
    a row does in the list. No hit is added or left out, so a conversation holds only its hits
    on the page, and says how many messages it has in all. Its messages are the copies the
    search found where it found one, else as the list's own would be (#289).

    Args:
        cache: The header cache, with ``vault.db`` attached.
        hits: A search's hits, newest first
            (:attr:`~mail_archive.core.search.SearchResults.hits`).
        retired: The accounts the config file no longer lists (D7), as the search was given
            them: their conversations are their vault copies alone.

    Returns:
        The conversations, in the order of their newest hits.
    """
    keys = [(SERVER if hit.kind == "server" else VAULT, hit.id) for hit in hits]
    gone = frozenset(retired)
    with read_transaction(cache):
        threads = _threads(cache, keys)
        by_account: dict[str, set[int]] = {}
        for hit, key in zip(hits, keys, strict=True):
            if (thread := threads.get(key)) is not None:
                by_account.setdefault(hit.account, set()).add(thread)
        members: dict[int, _Members] = {}
        for account, ids in by_account.items():  # Thread ids are unique across accounts.
            members |= _conversations(cache, ids, None, retired=account in gone, hits=keys)
    # Each conversation's hits, by its thread; a hit without one, or whose thread has no
    # messages, by its own key, alone. In the order of their first hits, their newest.
    together: dict[int | tuple[int, int], list[Hit]] = {}
    for hit, key in zip(hits, keys, strict=True):
        thread = threads.get(key)
        group = thread if thread is not None and thread in members else key
        together.setdefault(group, []).append(hit)
    return [
        Gathered(
            tuple(each),
            group,
            len(members[group].edges),
            members[group].senders,
            members[group].edges,
        )
        if isinstance(group, int)
        else Gathered(tuple(each))
        for group, each in together.items()
    ]


def details(cache: sqlite3.Connection, kind: int, row_id: int) -> Details | None:
    """Read the headers the reader shows for a row.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        kind: :data:`SERVER` or :data:`VAULT`.
        row_id: The row.

    Returns:
        Its headers, or None when the row is gone.
    """
    if kind == SERVER:
        statement = f"""
            SELECT coalesce(s.from_name, b.from_name), coalesce(s.from_address, b.from_address),
                s.to_names, s.to_addresses, s.cc_names, s.cc_addresses,
                CASE WHEN s.unreadable_headers = 1 THEN b.recipients END,
                coalesce(s.date, b.date), coalesce(s.subject, b.subject)
            FROM server_messages s LEFT JOIN bodies b ON s.unreadable_headers = 1 AND {_SERVER_BODY}
            WHERE s.id = ?
            """  # noqa: S608 - built from constants
    else:
        statement = f"""
            SELECT coalesce(b.from_name, o.from_name), coalesce(b.from_address, o.from_address),
                o.to_names, o.to_addresses, o.cc_names, o.cc_addresses,
                CASE WHEN o.id IS NULL OR o.unreadable_headers = 1 THEN b.recipients END,
                coalesce(b.date, o.date), coalesce(b.subject, o.subject)
            FROM {VAULT_SCHEMA}.messages v {_VAULT_JOINS}
            WHERE v.id = ?
            """  # noqa: S608 - built from constants
    row = cache.execute(statement, (row_id,)).fetchone()
    if row is None:
        return None
    name, address, to_names, to_addresses, cc_names, cc_addresses, recipients, date, subject = row
    return Details(
        from_name=name,
        from_address=address,
        to=_people(to_names, to_addresses),
        cc=_people(cc_names, cc_addresses),
        recipients=recipients,
        date=date,
        subject=subject,
    )


def _people(names: str | None, addresses: str | None) -> tuple[tuple[str | None, str | None], ...]:
    """Pair a header cache row's JSON lists of names and addresses, which are kept in step."""
    try:
        named = json.loads(names) if names else []
        addressed = json.loads(addresses) if addresses else []
    except ValueError:
        return ()
    if not isinstance(named, list) or not isinstance(addressed, list):
        return ()
    width = max(len(named), len(addressed))
    named += [None] * (width - len(named))
    addressed += [None] * (width - len(addressed))
    return tuple(
        (name if isinstance(name, str) else None, address if isinstance(address, str) else None)
        for name, address in zip(named, addressed, strict=True)
    )


# --- The header's counts ------------------------------------------------------------------------


def header(cache: sqlite3.Connection, source: Source | Unified) -> Header:
    """Count where a folder's mail lives, for the list's header: "in your vault 790/812"; or a
    unified list's (#12), its folders' counts added up, on one snapshot.

    A unified list's counts are as stale as its stalest folder's: they say "as of" the oldest
    sync of them, and are stale when any folder's are, or any account's sweep doesn't stand.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        source: The folder, or the unified list.

    Returns:
        The counts, and the account's last sweep; a unified list's sweep is the first of its
        accounts' that doesn't stand, else the oldest.
    """
    if not isinstance(source, Unified):
        return _header(cache, source)
    with read_transaction(cache):
        headers = [_header(cache, each) for each in source.sources]
    if not headers:
        return Header(FolderCounts("", ""), None)
    dates = [each.counts.as_of for each in headers if each.counts.as_of is not None]
    counts = FolderCounts(
        "",
        "",
        sum(each.counts.messages for each in headers),
        sum(each.counts.in_vault for each in headers),
        sum(each.counts.backed_up for each in headers),
        sum(each.counts.only_copy for each in headers),
        sum(each.counts.unconfirmed for each in headers),
        min(dates) if dates else None,
        any(each.stale for each in headers),
    )
    swept = [each.sweep for each in headers]
    standing = [sweep for sweep in swept if sweep is not None and sweep.complete]
    sweep = next(
        (sweep for sweep in swept if sweep is None or not sweep.complete),
        min(standing, key=lambda each: each.completed_at or 0) if standing else None,
    )
    return Header(counts, sweep)


def _header(cache: sqlite3.Connection, source: Source) -> Header:
    """Count where a folder's mail lives, for the list's header: "in your vault 790/812".

    The counts are :func:`~mail_archive.core.state.folder_counts`'s, for one folder or Gmail
    view, read in one snapshot: its messages on the server, how many have a vault copy and how
    many a copy on the backup drive, and its vault copies the server has none of, only copy or
    unknown.

    A retired account's folder (D7) lists no server rows, so its messages are its vault copies,
    every one in the vault; and its states are as of the account's last complete sweep, which
    nothing brings up to date, so they read as stale.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        source: The folder.

    Returns:
        The counts, and the account's last sweep.
    """
    messages = in_vault = backed_up = only_copy = unconfirmed = 0
    as_of: int | None = None
    stale = False
    with read_transaction(cache):
        server = _server_side(source)
        if server is not None:
            statement = f"""
                SELECT count(*), coalesce(sum({SERVER_IN_VAULT}), 0),
                    coalesce(sum({SERVER_BACKED_UP}), 0)
                FROM {server.rows} WHERE {server.where}
                """  # noqa: S608 - built from constants
            messages, in_vault, backed_up = cache.execute(statement, server.params).fetchone()
            folder = cache.execute(
                "SELECT last_complete_sweep, stale FROM folders WHERE id = ?",
                (source.server_folder,),
            ).fetchone()
            if folder is not None:  # A folder that never synced without an error is stale too.
                as_of, stale = folder[0], bool(folder[1]) or folder[0] is None
        vault = _vault_side(source, only_off_server=True)
        if vault is not None:
            statement = f"""
                SELECT coalesce(sum({VAULT_ONLY_COPY}), 0), count(*)
                FROM {vault.rows} WHERE {vault.where}
                """  # noqa: S608 - built from constants
            only_copy, off_server = cache.execute(statement, vault.params).fetchone()
            unconfirmed = off_server - only_copy
        sweep = sweeps(cache).get(source.account)
        every = _vault_side(source, only_off_server=False) if source.retired else None
        if every is not None:
            statement = f"""
                SELECT count(*), coalesce(sum(v.backed_up_at IS NOT NULL), 0)
                FROM {every.rows} WHERE {every.where}
                """  # noqa: S608 - built from constants
            messages, backed_up = cache.execute(statement, every.params).fetchone()
            in_vault = messages
            as_of, stale = (sweep.completed_at if sweep is not None else None), True
    counts = FolderCounts(
        source.account,
        source.name,
        messages,
        in_vault,
        backed_up,
        only_copy,
        unconfirmed,
        as_of,
        stale,
    )
    return Header(counts, sweep)


# --- The sidebar --------------------------------------------------------------------------------


def account_folders(cache: sqlite3.Connection, account: str) -> list[Folder]:
    """List an account's folders for the sidebar, with their unread counts.

    They are the folders the last sync listed, and the folders the vault has copies from that
    the server no longer lists. On Gmail, the folders that sync doesn't sweep are views of All
    Mail (D2): INBOX of the ``\\Inbox`` label, Sent, Drafts and Important of theirs, Starred of
    the ``\\Flagged`` flag, and each other folder of the label of its name.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        account: The account id.

    Returns:
        The folders, INBOX first, then by name.
    """
    with read_transaction(cache):
        listed = cache.execute(
            "SELECT id, name, delimiter, special_use, selectable, swept FROM folders "
            "WHERE account = ? AND listed = 1",
            (account,),
        ).fetchall()
        copies = _vault_folders(cache, account)
        all_mail = next(
            (row for row in listed if row[3] == "\\All" and row[5]),
            None,
        )
        gmail = all_mail is not None and any(row[4] and not row[5] for row in listed)
        folders: list[Folder] = []
        named: set[str] = set()
        for folder_id, name, delimiter, special_use, selectable, swept in listed:
            named.add(name)
            path = tuple(name.split(delimiter)) if delimiter else (name,)
            if not selectable:
                source = None
            elif gmail and not swept and all_mail is not None:
                label, flag = _view(name, special_use)
                source = Source(
                    account,
                    name,
                    all_mail[0],
                    copies.get(all_mail[1], ((), ()))[0],
                    label,
                    flag,
                )
            else:
                source = Source(account, name, folder_id, copies.get(name, ((), ()))[0])
            folders.append(Folder(account, name, path, special_use, source))
        for name, (ids, segments) in copies.items():
            if name not in named:  # Gone from the server, or never listed: the vault's alone.
                folders.append(
                    Folder(account, name, segments, None, Source(account, name, None, ids))
                )
        unread = _unread(cache, account, folders)
    folders = [
        Folder(f.account, f.name, f.path, f.special_use, f.source, unread.get(f.source, 0))
        for f in folders
    ]
    return sorted(folders, key=_folder_order)


def retired_folders(cache: sqlite3.Connection) -> list[tuple[RetiredAccount, list[Folder]]]:
    """List the retired accounts whose mail the vault holds, with their folders (D7).

    A retired account's server is never read, so its folders are the vault's: those it holds
    copies from whose files are there, each a vault folder alone (:attr:`Source.retired`),
    with no unread count, since that counts the server's mail.

    Args:
        cache: The header cache, with ``vault.db`` attached.

    Returns:
        Each retired account with mail in the vault, by id, with the address ``vault.db``
        recorded for it (#223), and its folders, INBOX first, then by name. An id the config
        file lists again is here too, if its resume didn't finish.
    """
    statement = f"""
        SELECT account, host, username, retired_at, email FROM {VAULT_SCHEMA}.retired_accounts
        ORDER BY account
        """  # noqa: S608 - built from constants
    found = []
    with read_transaction(cache):
        retired = [RetiredAccount(*row) for row in cache.execute(statement)]
        for account in retired:
            folders = [
                Folder(
                    account.account,
                    name,
                    segments,
                    None,
                    Source(account.account, name, None, ids, retired=True),
                )
                for name, (ids, segments) in _vault_folders(cache, account.account).items()
            ]
            if folders:
                found.append((account, sorted(folders, key=_folder_order)))
    return found


def _view(name: str, special_use: str | None) -> tuple[str | None, str | None]:
    """Say what a Gmail folder that sync doesn't sweep is a view of.

    Returns:
        The label its mail carries, or for Starred the flag.
    """
    if name.upper() == "INBOX":
        return "\\Inbox", None
    if special_use in _GMAIL_VIEWS:
        return _GMAIL_VIEWS[special_use]
    return name, None


def _vault_folders(
    cache: sqlite3.Connection, account: str
) -> dict[str, tuple[tuple[int, ...], tuple[str, ...]]]:
    """Find the vault's folders of an account that hold copies whose files are there.

    Returns:
        Each folder's ``vault.db`` rows and levels, by its name: as the server lists it, or for
        a folder rebuild-index recorded that no server folder has confirmed, its levels joined
        with "/".
    """
    found: dict[str, tuple[tuple[int, ...], tuple[str, ...]]] = {}
    for folder_id, name, segments in cache.execute(
        f"""
        SELECT vf.id, vf.name, vf.segments FROM {VAULT_SCHEMA}.folders vf
        WHERE vf.account = ? AND EXISTS (
            SELECT 1 FROM {VAULT_SCHEMA}.messages v
            WHERE v.folder_id = vf.id AND v.missing_since IS NULL
        )
        ORDER BY vf.id
        """,  # noqa: S608 - built from constants
        (account,),
    ):
        try:
            levels = tuple(str(level) for level in json.loads(segments))
        except ValueError, TypeError:
            levels = ()
        key = name if name is not None else "/".join(levels)
        ids, _ = found.get(key, ((), levels))
        found[key] = ((*ids, folder_id), levels or (key,))
    return found


def _unread(
    cache: sqlite3.Connection, account: str, folders: Iterable[Folder]
) -> dict[Source, int]:
    """Count each folder's unread messages on the server, in a few set-based queries.

    Returns:
        Each folder's count, by its source; none for a folder with none.
    """
    by_folder = dict(
        cache.execute(
            "SELECT folder_id, count(*) FROM server_messages "
            "WHERE account = ? AND present = 1 AND instr(flags, ?) = 0 GROUP BY folder_id",
            (account, _SEEN),
        ).fetchall()
    )
    sources = [f.source for f in folders if f.source is not None]
    views = {s.server_folder for s in sources if s.label is not None or s.flag is not None}
    by_label: dict[tuple[int, str], int] = {}
    starred: dict[int, int] = {}
    for folder_id in views:
        for label, count in cache.execute(
            "SELECT j.value, count(*) FROM server_messages s, "
            "json_each(iif(json_valid(s.labels), s.labels, '[]')) j "
            "WHERE s.folder_id = ? AND s.present = 1 AND instr(s.flags, ?) = 0 GROUP BY j.value",
            (folder_id, _SEEN),
        ):
            by_label[folder_id, label] = count
        (starred[folder_id],) = cache.execute(
            "SELECT count(*) FROM server_messages WHERE folder_id = ? AND present = 1 "
            "AND instr(flags, ?) = 0 AND instr(flags, ?) > 0",
            (folder_id, _SEEN, _FLAGGED),
        ).fetchone()
    counts: dict[Source, int] = {}
    for source in sources:
        if source.server_folder is None:
            continue
        if source.label is not None:
            count = by_label.get((source.server_folder, source.label), 0)
        elif source.flag is not None:
            count = starred.get(source.server_folder, 0)
        else:
            count = by_folder.get(source.server_folder, 0)
        if count:
            counts[source] = count
    return counts


def _folder_order(folder: Folder) -> list[tuple[bool, bool, str, str]]:
    """Sort level by level: INBOX first, then by name in any case, bracketed names last."""
    return [
        (
            not (depth == 0 and level.upper() == "INBOX"),
            level.startswith("["),
            level.casefold(),
            level,
        )
        for depth, level in enumerate(folder.path)
    ]
