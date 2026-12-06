"""Explorer (#11): a folder's mail as a tree of groups, by date, by sender or by conversation.

Explorer (docs/PLAN.md §6.3) browses one folder in a scope as the List lists it, each message on
its own (:func:`mail_archive.core.listing.page`): the server's rows the scope shows, and in All
the vault copies the server has no present copy of. It groups them and changes nothing: a group
is a view over ``cache.db`` and ``vault.db``, which makes no mailbox and moves no file.

**All Inboxes and a view (#163).** What it browses is what the List reads
(:data:`~mail_archive.core.listing.Listed`): a folder; folders listed as one, as All Inboxes,
whose sides are each folder's; or a view's mail (:class:`~mail_archive.core.listing.Matching`),
whose sides are its search's own conditions. A level reads them through the same statements,
side by side, and adds each group's counts up across them, so no reader is a view's alone. A
date or a sender is one group across the accounts; a conversation is its account's (#10), so in
either of the two each says its account (:attr:`Group.account`), which is all that can tell two
of the same subject apart.

**Modes** (:class:`Mode`):

- **Date**: years, then months, then, with ``days``, days, by INTERNALDATE in the local time zone
  (D18), as the List sorts. Mail without one is in a group of its own, *(no date)*, last. Mail
  at a moment the zone's calendar can't hold, before 0001-01-01 or past 9999-12-31 there, is in
  the first day's groups or the last's, which reach the earliest and latest moments (#282).
- **Sender**: domains, then addresses, by the sender's address as the List shows it, which sync
  and the search index write with :func:`~mail_archive.core.identity.normalize_address` (#3). A
  domain is what follows an address's last ``@``; an address without one is under *(no
  domain)*, and mail without an address under *(no address)* there.
- **Conversation**: the folder's conversations (#10), newest first, each with its messages in the
  folder in the scope. A message without a thread yet is a conversation of its own, as the List
  shows it. So is each of a retired account's (D7), by a choice kept on 2026-11-27, though the
  List gathers them into their conversations (#116).

**Paths** name a group: its key at each level from the top, as text, so that they keep in
``cache.db``'s ``ui_state`` (D19, :class:`Position`): a year ``2026``, a month ``2026-10``, a day
``2026-10-18``, or :data:`UNDATED`; a domain, then an address; a conversation ``t<thread>``, or
``s<row>`` and ``v<row>`` for a server row or a vault copy on its own.

**Counts** come from set-based SQL, never from loading a level's rows, and the read that finds a
group counts all of it (#161): its emails, how many are unread, and how many are in the vault,
which tests each server row as the List's states do
(:data:`~mail_archive.core.state.SERVER_IN_VAULT`); a level of dates or senders, by the same
test's ways in the order that costs its rows the fewest lookups, provenance or identity first
by which finds more of a sample of them (:func:`_level_in_vault`, #227). A vault copy is in
the vault. A level of dates reads each group by its own range of each side's index by date;
below the top, its parent's range is only checked (#347).

**Pages** (#161): a level is read a page at a time, by keyset, after the last group of the page
before (:func:`page`); :func:`groups` reads it whole. A level of conversations, which can hold
tens of thousands, is walked as the List walks a folder's conversations: down each side's index
by date, a conversation at its newest row, which no row of it on either side comes before, until
a page is full; then that page's conversations are counted, from their threads. A level of dates,
which the calendar bounds, and one of senders, whose order is by their counts, are counted whole
and then kept to the page.

**A group's rows** are the List's rows that fall in it: :func:`within` gives them as a
:class:`~mail_archive.core.listing.Within` of the folder's source, built from the same rules as
the counts, which the TUI's list reads for a group's messages, a search inside the group runs
within (``/``), and :func:`server_ids` takes the server rows of, for archiving the group (``e``).

Nothing here imports Textual; the TUI calls it on its data thread (D6). Sender names, addresses
and subjects are untrusted text (D20), which the TUI draws through ``safe_line()``.

Typical usage example:

    with attach_vault(cache, vault):
        years = groups(cache, inbox, Scope.ALL, Mode.DATE)
        months = groups(cache, inbox, Scope.ALL, Mode.DATE, years[0].path)
        first = page(cache, inbox, Scope.ALL, Mode.CONVERSATION)
        second = page(cache, inbox, Scope.ALL, Mode.CONVERSATION, after=first.groups[-1])
"""

import calendar
import json
import re
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, tzinfo
from enum import StrEnum

from mail_archive.core.conversations import VAULT_THREAD, VAULT_THREAD_TABLE, own_copies
from mail_archive.core.db import read_transaction
from mail_archive.core.listing import (
    SERVER,
    SERVER_ADDRESS_ALONE,
    SERVER_NAME_ALONE,
    SERVER_SUBJECT_ALONE,
    VAULT,
    VAULT_ADDRESS_ALONE,
    VAULT_FROM_ADDRESS,
    VAULT_FROM_NAME,
    VAULT_SHOWN_JOINS,
    VAULT_SUBJECT,
    Listed,
    Matching,
    Scope,
    Source,
    Unified,
    Within,
    _listed_sides,
    _server_side,
    _server_view,
    _Side,
    _sides,
    _vault_side,
    _vault_view,
    kept_to,
)
from mail_archive.core.listing import server_rows as _listed_server_rows
from mail_archive.core.search import _day_start
from mail_archive.core.state import (
    SERVER_IN_VAULT,
    SERVER_IN_VAULT_BY_IDENTITY,
    SERVER_IN_VAULT_BY_PROVENANCE,
    SERVER_IN_VAULT_IDENTITY_FIRST,
    SERVER_IN_VAULT_PROVENANCE_FIRST,
    VAULT_ON_SERVER,
    VAULT_SCHEMA,
    vault_copy_on_server,
)


class Mode(StrEnum):
    """How Explorer groups a folder's mail; the values are what ``ui_state`` keeps."""

    DATE = "date"
    SENDER = "sender"
    CONVERSATION = "conversation"


#: The key of the date group of mail without an INTERNALDATE.
UNDATED = "undated"

#: The flag a server row lacks while unread, as the header cache's JSON lists spell it.
_SEEN = json.dumps("\\Seen")

#: Whether a server row "s" is unread, as the List reads it from its flags: a row whose flags
#: sync couldn't read is read; and a vault copy "v", from its file name's Maildir letters (D2).
_SERVER_UNREAD = "instr(s.flags, :explorer_seen) = 0"
_VAULT_UNREAD = "(v.file_name GLOB '*[:;]2,*.eml' AND v.file_name NOT GLOB '*[:;]2,*S*.eml')"

#: A year, a month and a day as paths name them.
_YEAR = re.compile(r"[0-9]{1,4}\Z")
_MONTH = re.compile(r"([0-9]{1,4})-([0-9]{2})\Z")
_DAY = re.compile(r"([0-9]{1,4})-([0-9]{2})-([0-9]{2})\Z")

#: Where the date groups at the calendar's edges reach (#282): the first moment of year 1's,
#: January 0001's and 0001-01-01's, and the first after year 9999's, December 9999's and
#: 9999-12-31's, the least and greatest integers SQLite holds. A moment the zone's calendar
#: can't hold, before 0001-01-01 or past 9999-12-31 there, reads as that day (:func:`_local`),
#: so those groups hold it. No INTERNALDATE, whose year has four digits, comes near either.
_EARLIEST = -(2**63)
_LATEST = 2**63 - 1

#: A conversation's key: its thread, or a server row or vault copy on its own.
_CONVERSATION = re.compile(r"([tsv])([0-9]{1,18})\Z")

#: The characters GLOB reads as a pattern's, which a domain is matched with literally.
_GLOB_SPECIAL = re.compile(r"[*?\[]")


@dataclass(frozen=True, slots=True)
class Counts:
    """How many messages a group holds, as the List lists them in the scope, each on its own.

    Attributes:
        server: Its server rows.
        vault: Its vault copies: in All, those the server has no present copy of.
        unread: How many of them are unread.
        server_in_vault: How many of its server rows have a vault copy.
    """

    server: int = 0
    vault: int = 0
    unread: int = 0
    server_in_vault: int = 0

    @property
    def emails(self) -> int:
        """How many messages it holds."""
        return self.server + self.vault

    @property
    def in_vault(self) -> int:
        """How many of them are in the vault. A vault copy is in the vault."""
        return self.server_in_vault + self.vault


@dataclass(frozen=True, slots=True)
class Group:
    """One group of a level.

    Attributes:
        path: Its key at each level from the top.
        label: What it is called: a year, a month or a day; a domain or an address; a
            conversation's subject, from its newest message. Untrusted text for the last two
            (D20).
        counts: How many messages it holds.
        leaf: Whether it holds messages rather than groups.
        name: For an address, the sender's name its newest message gives, or None. Untrusted.
        newest: Its newest message's INTERNALDATE, in Unix seconds, or None.
        account: In what spans accounts, as All Inboxes and a view's mail do (#163), the
            account of a conversation, whose messages are all its, since a thread is its
            account's: two conversations with the same subject can differ by it alone. None
            for a group of a folder's, and for one of dates or senders, which counts every
            account's mail.
    """

    path: tuple[str, ...]
    label: str
    counts: Counts
    leaf: bool
    name: str | None = None
    newest: int | None = None
    account: str | None = None

    @property
    def key(self) -> str:
        """Its key at its own level."""
        return self.path[-1]


# --- Levels and paths -------------------------------------------------------------------------


def depth(mode: Mode, *, days: bool = False) -> int:
    """Say how many levels a mode has: the last holds messages.

    Args:
        mode: The mode.
        days: Whether date groups go down to days.

    Returns:
        The number of levels.
    """
    if mode is Mode.DATE:
        return 3 if days else 2
    return 2 if mode is Mode.SENDER else 1


def is_leaf(mode: Mode, path: Sequence[str], *, days: bool = False) -> bool:
    """Say whether a group holds messages rather than groups: at its mode's last level, or the
    date group of mail without a date.

    Args:
        mode: The mode.
        path: The group's path.
        days: Whether date groups go down to days.

    Returns:
        Whether it is a leaf.
    """
    if mode is Mode.DATE and tuple(path[:1]) == (UNDATED,):
        return True
    return len(path) >= depth(mode, days=days)


def valid(mode: Mode, path: Sequence[str], *, days: bool = False) -> bool:
    """Say whether a path can name a group of a mode, as one read back from ``ui_state`` must
    before it is used: each level's key written as that level writes it.

    Args:
        mode: The mode.
        path: The path.
        days: Whether date groups go down to days.

    Returns:
        Whether it can.
    """
    if not path:
        return True
    if not all(isinstance(key, str) for key in path):
        return False
    if len(path) > depth(mode, days=days):
        return False
    match mode:
        case Mode.DATE:
            return _date_range(path, None) is not None
        case Mode.SENDER:
            domain = path[0]
            if "@" in domain:
                return False
            return len(path) == 1 or _domain(path[1]) == domain
        case _:
            return _CONVERSATION.match(path[0]) is not None


def _date_range(path: Sequence[str], tz: tzinfo | None) -> tuple[int, int] | None:
    """Find the INTERNALDATEs a date group holds, by its path.

    Returns:
        The first moment it holds and the first after it, in Unix seconds, for a year, a month
        or a day: from its first day's start to the start of the day after its last, and at the
        calendar's edges from the earliest moment or to the latest (#282); ``(0, 0)`` for the
        group of mail without a date; None for a path no date group has.
    """
    if tuple(path) == (UNDATED,):
        return 0, 0
    parts = [_YEAR.match(path[0])] if path else []
    if len(path) >= 2:
        parts.append(_MONTH.match(path[1]))
    if len(path) >= 3:
        parts.append(_DAY.match(path[2]))
    if not parts or any(part is None for part in parts) or len(path) > 3:
        return None
    year = int(path[0])
    try:
        if len(path) == 1:
            return _start(date(year, 1, 1), tz), _end(date(year, 12, 31), tz)
        month = parts[1]
        if month is None or int(month[1]) != year:
            return None
        first = date(year, int(month[2]), 1)
        if len(path) == 2:
            last = first.replace(day=calendar.monthrange(year, first.month)[1])
            return _start(first, tz), _end(last, tz)
        day = parts[2]
        if day is None or (int(day[1]), int(day[2])) != (year, first.month):
            return None
        when = date(year, first.month, int(day[3]))
    except ValueError:  # No such year, month or day.
        return None
    return _start(when, tz), _end(when, tz)


def _start(day: date, tz: tzinfo | None) -> int:
    """When a date group whose first day is ``day`` starts: when the day starts in a time zone,
    as search's ``after:`` takes a day (D18), so that a date group holds what ``after:`` its
    first day and ``before:`` the day after its last finds; for the calendar's first day, the
    earliest moment (:data:`_EARLIEST`)."""
    return _EARLIEST if day == date.min else _day_start(day, tz)


def _end(day: date, tz: tzinfo | None) -> int:
    """The first moment after a date group whose last day is ``day``: when the next day starts,
    as search's ``before:`` takes it; after the calendar's last day, which has no next, the
    latest moment (:data:`_LATEST`)."""
    return _LATEST if day == date.max else _day_start(day + timedelta(days=1), tz)


def _local(moment: int, tz: tzinfo | None) -> datetime:
    """A moment in a time zone; None for the local one. One a date can't hold there reads as
    the first or last moment one can, which the date groups at the calendar's edges reach."""
    try:
        return (
            datetime.fromtimestamp(moment, tz) if tz is not None else datetime.fromtimestamp(moment)
        )
    except OverflowError, OSError, ValueError:
        return datetime.min if moment < 0 else datetime.max


def _domain(address: str) -> str:
    """The domain an address is grouped under: what follows its last ``@``, or empty."""
    return address.rpartition("@")[2] if "@" in address else ""


def _domain_sql(address: str) -> str:
    """Build the SQL of :func:`_domain`, of an address expression, NULL as empty. ``rtrim()``
    strips what follows the last ``@``; ``replace()`` then strips the rest, which occurs once."""
    a = f"coalesce({address}, '')"
    return (
        f"(CASE WHEN instr({a}, '@') > 0 "
        f"THEN replace({a}, rtrim({a}, replace({a}, '@', '')), '') ELSE '' END)"
    )


def within(
    mode: Mode, path: Sequence[str], *, tz: tzinfo | None = None, indexed: bool = True
) -> Within | None:
    """Give a group's rows: what the List's rows in it meet, by the rules its counts use.

    Args:
        mode: The mode.
        path: The group's path; empty for the whole folder.
        tz: The time zone of date groups; None for the local one.
        indexed: Let SQLite seek a date group's rows by its range of dates, through each side's
            index by date, as the List reads them. Off, the range is only checked (SQLite's
            unary ``+``), as the level of its groups reads it: SQLite seeks by one range, and
            given this one too would read all of the group's rows for each of its groups,
            rather than each one's own (#347).

    Returns:
        The rows' conditions; None for a path no group can have, or the whole folder.
    """
    if not path or not valid(mode, path, days=True):
        return None
    match mode:
        case Mode.DATE:
            span = _date_range(path, tz)
            if span is None:
                return None
            if tuple(path) == (UNDATED,):
                return Within("s.internal_date IS NULL", "v.internal_date IS NULL")
            after, before = span
            params = (("within_after", after), ("within_before", before))
            check = "" if indexed else "+"  # SQLite's unary +: the column is checked, not sought.
            server, vault = f"{check}s.internal_date", f"{check}v.internal_date"
            return Within(
                f"{server} >= :within_after AND {server} < :within_before",
                f"{vault} >= :within_after AND {vault} < :within_before",
                params,
            )
        case Mode.SENDER:
            if len(path) == 2:
                test = "coalesce({}, '') = :within_address"
                params: tuple[tuple[str, object], ...] = (("within_address", path[1]),)
            elif path[0]:
                test = "coalesce({}, '') GLOB :within_pattern"
                pattern = "*@" + _GLOB_SPECIAL.sub(lambda found: f"[{found[0]}]", path[0])
                params = (("within_pattern", pattern),)
            else:
                test = "(instr(coalesce({0}, ''), '@') = 0 OR coalesce({0}, '') GLOB '*@')"
                params = ()
            return Within(
                test.format(SERVER_ADDRESS_ALONE), test.format(VAULT_ADDRESS_ALONE), params
            )
        case _:
            found = _CONVERSATION.match(path[0])
            if found is None:
                return None
            kind, number = found[1], int(found[2])
            if kind == "t":
                thread = (("within_thread", number),)
                return Within(
                    "s.thread = :within_thread", f"{VAULT_THREAD} = :within_thread", thread
                )
            row = (("within_row", number),)
            if kind == "s":
                return Within("s.id = :within_row", "0", row)
            return Within("0", "v.id = :within_row", row)


def _within_source(source: Listed, mode: Mode, path: Sequence[str], tz: tzinfo | None) -> Listed:
    """What a level reads kept to a group's rows; all of it for the top. A date group's range is
    only checked, so that each group of the level is sought by its own range alone (#347)."""
    return kept_to(source, within(mode, path, tz=tz, indexed=False))


# --- Counting ---------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Bucket:
    """One date group of a level: its key, and the INTERNALDATEs it holds, or None for mail
    without one."""

    key: str
    span: tuple[int, int] | None


def _buckets(
    spans: Iterable[tuple[int, int] | None], parent: Sequence[str], days: bool, tz: tzinfo | None
) -> list[_Bucket]:
    """List the date groups a level can have, newest first: the years from the first to the
    last INTERNALDATE of its sides' spans (:func:`_span`), with the group of mail without a
    date; a year's months; a month's days."""
    if not parent:
        dates = [moment for span in spans if span is not None for moment in span]
        if not dates:
            years: list[int] = []
        else:
            first, last = (_local(moment, tz).year for moment in (min(dates), max(dates)))
            years = list(range(last, first - 1, -1))
        found = [_Bucket(str(year), _date_range((str(year),), tz)) for year in years]
        return [*found, _Bucket(UNDATED, None)]
    if len(parent) == 1 and parent[0] != UNDATED:
        year = parent[0]
        months = [(*parent, f"{year}-{month:02d}") for month in range(12, 0, -1)]
        return [_Bucket(path[-1], _date_range(path, tz)) for path in months]
    if len(parent) == 2 and days:
        found_month = _MONTH.match(parent[1])
        if found_month is None:
            return []
        year, month = int(found_month[1]), int(found_month[2])
        try:
            last_day = calendar.monthrange(year, month)[1]
        except ValueError:
            return []
        paths = [(*parent, f"{parent[1]}-{day:02d}") for day in range(last_day, 0, -1)]
        return [_Bucket(path[-1], _date_range(path, tz)) for path in paths]
    return []


def _span(cache: sqlite3.Connection, side: _Side) -> tuple[int, int] | None:
    """Find the first and last INTERNALDATEs of the rows a side lists, each from an end of its
    index by date (#162): of the rows the level covers, as the List lists them in the scope, so
    that a date on a row it doesn't list, such as one the server no longer has, doesn't widen
    the level.

    Returns:
        The two, or None when the side lists no row with a date.
    """
    found = []
    column = _date_column(side)
    for which in ("min", "max"):
        # IS NOT NULL changes nothing in what min() and max() give, and lets a view's side read
        # its end of the vault's index by date, which holds dated copies alone (#163).
        (moment,) = cache.execute(
            f"SELECT {which}({column}) FROM {side.rows} "  # noqa: S608 - constants
            f"WHERE {side.where} AND {column} IS NOT NULL",
            side.params,
        ).fetchone()
        if moment is None:  # None from one end, so none from the other: it isn't read.
            return None
        found.append(moment)
    return found[0], found[1]


def _reaches(span: tuple[int, int] | None, bucket: _Bucket) -> bool:
    """Say whether a side's rows, dated within its span, can be in a date group: in the group
    of mail without a date always, since a span leaves those out."""
    if bucket.span is None:
        return True
    return span is not None and bucket.span[0] <= span[1] and span[0] < bucket.span[1]


def _date_column(side: _Side) -> str:
    """A side's INTERNALDATE column."""
    return "s.internal_date" if side.kind == SERVER else "v.internal_date"


#: How many groups a page of a level holds, unless the caller asks for another number: a few
#: screens of the tree.
PAGE = 100


@dataclass(frozen=True, slots=True)
class Page:
    """Some of a level's groups, in its order (:func:`page`).

    Attributes:
        groups: The groups, every count of each known.
        more: Whether the level has groups after them.
    """

    groups: tuple[Group, ...]
    more: bool


#: How many of a folder's present rows :func:`_level_in_vault` tests each way, to choose the
#: order a level of it tests its rows in.
_SAMPLE = 128

#: Of a folder's first present rows, how many provenance finds a copy of, and how many identity
#: alone does.
_SAMPLED = f"""
    SELECT coalesce(sum(by_place), 0), coalesce(sum(by_identity), 0) FROM (
        SELECT {SERVER_IN_VAULT_BY_PROVENANCE} AS by_place,
            ({SERVER_IN_VAULT_BY_IDENTITY} AND NOT {SERVER_IN_VAULT_BY_PROVENANCE}) AS by_identity
        FROM server_messages s JOIN folders f ON f.id = s.folder_id
        WHERE s.folder_id = :explorer_folder AND s.present = 1 LIMIT :explorer_sample
    )
    """  # noqa: S608 - built from constants


def _level_in_vault(cache: sqlite3.Connection, side: _Side) -> str:
    """Choose how a level of dates or senders tests each of its server rows for a vault copy
    (#227): by the List's own test, :data:`~mail_archive.core.state.SERVER_IN_VAULT`, exactly,
    in the order that costs the level the fewest lookups.

    A folder's first present rows, :data:`_SAMPLE` of them at most, read through its index
    whatever the level keeps, are tested by provenance and by identity. Provenance comes first
    while it finds at least as many of them as identity finds alone: their copies were archived
    from the folder, and a lookup by provenance costs well under one by identity. Otherwise, as
    in a folder of mail moved there after it was archived, identity comes first, as the List has
    it; and so it does for a view's mail, which spans folders (#163). A level of conversations,
    which counts a page's, keeps the List's test.

    Returns:
        The test, over a server row ``s`` and its folder ``f``.
    """
    if side.kind != SERVER:
        return SERVER_IN_VAULT  # Unused: a vault side counts no server row.
    folder = side.params.get("server_folder")  # A folder's server side reads only that one.
    if folder is None:
        return SERVER_IN_VAULT_IDENTITY_FIRST
    params = {"explorer_folder": folder, "explorer_sample": _SAMPLE}
    by_place, by_identity = cache.execute(_SAMPLED, params).fetchone()
    if by_place >= by_identity:
        return SERVER_IN_VAULT_PROVENANCE_FIRST
    return SERVER_IN_VAULT_IDENTITY_FIRST


def _sums(side: _Side, in_vault: str = SERVER_IN_VAULT) -> str:
    """What a side's rows add up to besides how many they are: how many are unread, then how
    many are server rows with a vault copy, by the List's own test, in the order given. A vault
    copy is in the vault, and :attr:`Counts.in_vault` counts it so, so the vault side adds none
    here."""
    if side.kind == SERVER:
        return f"coalesce(sum({_SERVER_UNREAD}), 0), coalesce(sum({in_vault}), 0)"
    return f"coalesce(sum({_VAULT_UNREAD}), 0), 0"


def _by_date(
    cache: sqlite3.Connection, side: _Side, buckets: Sequence[_Bucket]
) -> dict[str, tuple[int, int, int]]:
    """Count a side's rows in each date group, one range of its index by date each, in one
    statement however many groups there are (#162).

    The groups are a JSON list, which the statement reads a group at a time: SQLite takes at
    most 500 terms in a compound SELECT, fewer than the years a wild date can span. Each group
    is counted by a subquery of its range alone, which gives its counts as one JSON array:
    three subqueries would read the range three times, and a GROUP BY over the groups would
    sort every row it counts. A month's or a day's subquery seeks its own range, as the side
    only checks its parent's (:func:`_within_source`, #347).

    Args:
        cache: The header cache, with ``vault.db`` attached.
        side: The side.
        buckets: The groups.

    Returns:
        Each group's rows, those unread and those in the vault, by its key; none for a group
        without rows.
    """
    column = _date_column(side)
    sums = _sums(side, _level_in_vault(cache, side))
    counted = f"SELECT json_array(count(*), {sums}) FROM {side.rows} WHERE {side.where}"  # noqa: S608
    statement = f"""
        SELECT bucket.value ->> 'key', CASE WHEN bucket.value ->> 'after' IS NULL
            THEN ({counted} AND {column} IS NULL)
            ELSE ({counted} AND {column} >= bucket.value ->> 'after'
                AND {column} < bucket.value ->> 'before')
        END
        FROM json_each(:explorer_buckets) bucket
        """  # noqa: S608 - built from constants
    listed = [
        {"key": bucket.key}
        if bucket.span is None
        else {"key": bucket.key, "after": bucket.span[0], "before": bucket.span[1]}
        for bucket in buckets
    ]
    params = {**side.params, "explorer_seen": _SEEN, "explorer_buckets": json.dumps(listed)}
    found = {}
    for key, counts in cache.execute(statement, params):
        rows, unread, copies = json.loads(counts)
        if rows:
            found[key] = (rows, unread, copies)
    return found


#: A vault side's rows, with what they show joined: their senders and subjects, as the List's.
#: A copy's come from its own body, else from its row of the header cache, so each is joined.
_VAULT_SHOWN_ROWS = f"{VAULT_SCHEMA}.messages v {VAULT_SHOWN_JOINS}"

#: Those rows with each one's thread as ``vt.value``, worked out once for each row (#160), for a
#: statement that reads it in several places, as the List's leader of a conversation does. It is
#: joined last, as the joins above bring the folder ``vf`` that it reads with the rest.
_VAULT_THREADED_ROWS = f"{_VAULT_SHOWN_ROWS} CROSS JOIN {VAULT_THREAD_TABLE} vt"


def _by_address(
    cache: sqlite3.Connection, side: _Side
) -> list[tuple[str, int, int, int, int | None, str | None]]:
    """Count a side's rows by the sender's address as the List shows it.

    A server row's address and name are read without its body joined
    (:data:`~mail_archive.core.listing.SERVER_ADDRESS_ALONE`): only a row whose headers sync
    couldn't read has one, and joining it would cost every row a lookup.

    Returns:
        Each address's rows, those unread and those in the vault, its newest INTERNALDATE, and
        the sender's name from that newest row: SQLite takes a bare column from the row that
        ``max()`` picks.
    """
    if side.kind == SERVER:
        address, name, rows = SERVER_ADDRESS_ALONE, SERVER_NAME_ALONE, side.rows
    else:
        address, name = VAULT_FROM_ADDRESS, VAULT_FROM_NAME
        rows = _VAULT_SHOWN_ROWS if side.shown is None else side.shown
    sums = _sums(side, _level_in_vault(cache, side))
    statement = f"""
        SELECT coalesce({address}, '') AS explorer_key, count(*), {sums},
            max({_date_column(side)}), {name}
        FROM {rows} WHERE {side.where}
        GROUP BY explorer_key
        """  # noqa: S608 - built from constants
    params = {**side.params, "explorer_seen": _SEEN}
    return cache.execute(statement, params).fetchall()


def _level_sides(
    source: Listed, scope: Scope, mode: Mode, parent: Sequence[str], tz: tzinfo | None
) -> list[_Side]:
    """The sides a level reads: the folder's in the scope, each folder's of a unified list, or
    a view's mail's, kept to the parent group's rows."""
    return _listed_sides(_within_source(source, mode, parent, tz), scope, conversations=False)


def _whole(
    cache: sqlite3.Connection,
    source: Listed,
    scope: Scope,
    mode: Mode,
    parent: tuple[str, ...],
    days: bool,
    tz: tzinfo | None,
) -> tuple[list[Group], dict[str, int]]:
    """Count every group of a level of dates or senders, each with all its counts: of a
    folder, of folders listed as one, whose sides add up, or of a view's mail (#163).

    A sender's domain is counted from the addresses under it, which a statement per side counts
    once each: what follows an address's last ``@`` costs less worked out once per address than
    once per row.

    Returns:
        The groups that hold mail, in their order; and for dates, each group's place among the
        level's date groups, by its key, which :func:`_order` reads.
    """
    level = len(parent)
    server: dict[str, tuple[int, int, int]] = {}
    vault: dict[str, tuple[int, int, int]] = {}
    labels: dict[str, tuple[int | None, str | None]] = {}
    order: dict[str, int] = {}
    with read_transaction(cache):
        sides = _level_sides(source, scope, mode, parent, tz)
        if mode is Mode.DATE:
            # The years run between the first and last dates of the rows the sides list, and
            # each side counts only those its own rows' dates reach (#162).
            spans = [_span(cache, side) for side in sides] if not parent else []
            buckets = _buckets(spans, parent, days, tz)
            for number, side in enumerate(sides):
                own = buckets if parent else [b for b in buckets if _reaches(spans[number], b)]
                counted = server if side.kind == SERVER else vault
                for key, (rows, unread, copies) in _by_date(cache, side, own).items():
                    held = counted.get(key, (0, 0, 0))
                    counted[key] = (held[0] + rows, held[1] + unread, held[2] + copies)
            order = {bucket.key: number for number, bucket in enumerate(buckets)}
        else:
            for side in sides:
                counted = server if side.kind == SERVER else vault
                for address, rows, unread, copies, newest, name in _by_address(cache, side):
                    key = _domain(address) if level == 0 else address
                    held = counted.get(key, (0, 0, 0))
                    counted[key] = (held[0] + rows, held[1] + unread, held[2] + copies)
                    kept = labels.get(key)
                    if kept is None or (newest is not None and (kept[0] or 0) < newest):
                        labels[key] = (newest, name if level else None)
    found = []
    for key in {*server, *vault}:
        on_server, unread_server, copies = server.get(key, (0, 0, 0))
        in_vault_side, unread_vault, _ = vault.get(key, (0, 0, 0))
        newest, label = labels.get(key, (None, None))
        path = (*parent, key)
        found.append(
            Group(
                path,
                _label(mode, path, label),
                Counts(on_server, in_vault_side, unread_server + unread_vault, copies),
                is_leaf(mode, path, days=days),
                name=label if mode is Mode.SENDER and level == 1 else None,
                newest=newest,
            )
        )
    return sorted(found, key=lambda group: _order(mode, group, order)), order


# --- A level of conversations, by keyset (#161) ------------------------------------------------

#: A conversation's place in its level, as :func:`_order` sorts it: its newest INTERNALDATE,
#: None for none, and its key.
type _Edge = tuple[int | None, str]

#: A conversation found at its newest row: that row's INTERNALDATE, the conversation's key, the
#: row's id on its side, and the subject that labels the conversation.
type _Leader = tuple[int | None, str, int, str | None]


@dataclass(frozen=True, slots=True)
class _Walk:
    """What reads one side's conversations at their newest rows.

    Attributes:
        statement: The statement, up to the keyset's condition, ORDER BY and LIMIT: it gives
            each conversation's newest row's INTERNALDATE, the conversation's key, that row's
            id and its subject.
        alias: The side's row alias.
        key: The conversation key's SQL.
        params: The statement's named parameters.
    """

    statement: str
    alias: str
    key: str
    params: dict[str, object]


def _copy_of_thread(source: Source, thread: str, condition: str) -> str:
    """Build the test that a thread has a copy ``v2`` on the folder's vault side in the All
    scope, archived from it with its file there and no present copy on the server, that meets
    a condition.

    The copy is found from the thread, as :data:`~mail_archive.core.conversations.VAULT_THREAD`
    finds a copy's thread the other way: through the thread's rows of the header cache ``o2``,
    by identity or provenance, then through its own rows of ``bodies`` (#103). Its folder and
    INTERNALDATE are only checked (SQLite's unary ``+``), so that SQLite reads the copy by
    those keys rather than walking the folder's copies by date for each row.

    Args:
        source: The folder.
        thread: The thread's SQL.
        condition: What the copy ``v2``, in its folder ``vf2``, must meet besides.

    Returns:
        A boolean SQL expression.
    """
    view = _vault_view(source, "v2", indexed=False) or ["0"]
    where = " AND ".join([*view, condition, f"NOT {vault_copy_on_server('v2', 'vf2')}"])
    by_identity = f"""EXISTS (
        SELECT 1 FROM server_messages o2
            CROSS JOIN {VAULT_SCHEMA}.messages v2
                ON v2.account = o2.account AND v2.identity = o2.identity
            CROSS JOIN {VAULT_SCHEMA}.folders vf2 ON vf2.id = v2.folder_id
        WHERE o2.thread = {thread} AND {where}
    )"""  # noqa: S608 - built from constants
    by_provenance = f"""EXISTS (
        SELECT 1 FROM server_messages o2 CROSS JOIN folders g2 ON g2.id = o2.folder_id
            CROSS JOIN {VAULT_SCHEMA}.folders vf2
                ON vf2.account = g2.account AND vf2.name = g2.name
            CROSS JOIN {VAULT_SCHEMA}.messages v2 ON v2.folder_id = vf2.id
                AND v2.uidvalidity = o2.uidvalidity AND v2.uid = o2.uid
        WHERE o2.thread = {thread} AND {where}
    )"""  # noqa: S608 - built from constants
    own = own_copies("1", f"b2.thread = {thread} AND {where}", b="b2", v="v2", vf="vf2")
    return f"({by_identity} OR {by_provenance} OR EXISTS ({own}))"


def _server_walk(source: Source, server: _Side, vault: _Side | None, *, local: bool) -> _Walk:
    """Build the walk of the server side's conversations: a row of a thread leads its
    conversation unless a row of the thread comes before it, a newer one in the folder, as the
    List finds a conversation's newest row, or in the All scope a newer vault copy that the
    folder lists. A row without a thread is a conversation of its own.

    Args:
        source: The folder.
        server: Its server side.
        vault: Its vault side in the scope, or None.
        local: Leave the vault side's copies to the caller: each conversation's newest row on
            this side, whether or not a copy is newer.

    Returns:
        The walk.
    """
    led = _server_side(source, conversations=True)
    tests = [led.leader if led is not None else "1"]
    params = dict(server.params)
    if vault is not None and not local:
        before = (
            "(+v2.internal_date > s.internal_date"
            " OR (s.internal_date IS NULL AND v2.internal_date IS NOT NULL))"
        )
        tests.append(f"(s.thread IS NULL OR NOT {_copy_of_thread(source, 's.thread', before)})")
        params.update(vault.params)
    key = "coalesce('t' || s.thread, 's' || s.id)"
    statement = (
        f"SELECT s.internal_date, {key}, s.id, {SERVER_SUBJECT_ALONE} "  # noqa: S608
        f"FROM {server.rows} WHERE {server.where} AND {' AND '.join(tests)}"
    )
    return _Walk(statement, "s", key, params)


def _vault_walk(
    source: Source, scope: Scope, server: _Side | None, vault: _Side, *, local: bool
) -> _Walk:
    """Build the walk of the vault side's conversations: a copy of a thread leads its
    conversation unless a copy of the thread on the side comes before it, as the List finds a
    conversation's newest copy, or in the All scope a server row of the thread in the folder as
    new or newer, since a server row comes first among rows of a date. A copy without a thread
    is a conversation of its own, and so is each of a retired account's (D7).

    Args:
        source: The folder.
        scope: Which of its rows.
        server: Its server side in the scope, or None.
        vault: Its vault side.
        local: Leave which copy leads each conversation to the caller: every copy, each with
            its conversation's key, which a whole level's copies cost less to read so than to
            test one by one for a newer copy of their thread.

    Returns:
        The walk.
    """
    params = dict(vault.params)
    rows, thread = _VAULT_SHOWN_ROWS, VAULT_THREAD
    tests = ["1"]
    if not source.retired and not local:
        # The List's leader reads the copy's thread as vt.value, worked out once for each row
        # (#160); so do the key and the test of the folder's server rows here.
        rows, thread = _VAULT_THREADED_ROWS, "vt.value"
        led = _vault_side(source, only_off_server=scope is Scope.ALL, conversations=True)
        tests = [led.leader if led is not None else "1"]
        if server is not None:
            shown = " AND ".join(
                [
                    "s2.folder_id = :server_folder",
                    f"s2.thread = {thread}",
                    "s2.present = 1",
                    *_server_view(source, "s2"),
                    "(v.internal_date IS NULL OR s2.internal_date >= v.internal_date)",
                ]
            )
            tests.append(
                f"({thread} IS NULL OR NOT EXISTS "  # noqa: S608 - built from constants
                f"(SELECT 1 FROM server_messages s2 WHERE {shown}))"
            )
            params.update(server.params)
    key = "'v' || v.id" if source.retired else f"coalesce('t' || {thread}, 'v' || v.id)"
    statement = (
        f"SELECT v.internal_date, {key}, v.id, {VAULT_SUBJECT} "  # noqa: S608 - constants
        f"FROM {rows} WHERE {vault.where} AND {' AND '.join(tests)}"
    )
    return _Walk(statement, "v", key, params)


def _leaders(
    cache: sqlite3.Connection, walk: _Walk, edge: _Edge | None, limit: int | None
) -> list[_Leader]:
    """Read a side's conversations after an edge: at least the first ``limit`` in the level's
    order, or all of them for None.

    The side's index by date gives its rows newest first, and the newer row first among rows
    of a date, so a page is read in that order and stops; then the rest of the last date it
    reached, whose conversations the level orders by their keys.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        walk: The side's walk.
        edge: The last conversation of the page before; None for the first page.
        limit: How many to read at least; None for all.

    Returns:
        The conversations, in no order.
    """
    a, key = walk.alias, walk.key
    date, newest = f"{a}.internal_date", f"{a}.internal_date DESC, {a}.id DESC"

    def read(condition: str, order: str, most: int | None, **params: object) -> list[_Leader]:
        statement = f"{walk.statement} AND {condition} ORDER BY {order}"
        if most is not None:
            statement += " LIMIT :explorer_limit"
            params["explorer_limit"] = most
        return cache.execute(statement, {**walk.params, **params}).fetchall()

    found: list[_Leader] = []
    if edge is None or edge[0] is not None:
        older, params = f"{date} IS NOT NULL", {}
        if edge is not None:  # The edge's date's conversations after it.
            tie = f"{date} = :explorer_date AND {key} > :explorer_key"
            found += read(tie, newest, None, explorer_date=edge[0], explorer_key=edge[1])
            older, params = f"{date} < :explorer_date", {"explorer_date": edge[0]}
        dated = read(older, newest, limit, **params)
        found += dated
        if limit is not None and len(dated) == limit:  # And the rest of its last date's.
            last, row_id = dated[-1][0], dated[-1][2]
            rest = f"{date} = :explorer_last AND {a}.id < :explorer_row"
            return found + read(rest, newest, None, explorer_last=last, explorer_row=row_id)
    undated, params = f"{date} IS NULL", {}
    if edge is not None and edge[0] is None:
        undated, params = f"{undated} AND {key} > :explorer_key", {"explorer_key": edge[1]}
    return found + read(undated, key, limit, **params)


def _place(found: _Leader | _Edge) -> tuple[bool, int, str]:
    """Where a conversation comes in its level, by its newest INTERNALDATE and its key, as
    :func:`_order` sorts its group."""
    date, key = found[0], found[1]
    return (date is None, -(date or 0), key)


def _first_of_each(sides: Sequence[list[_Leader]]) -> list[_Leader]:
    """Keep each conversation's first row of the sides', server side first, as a page's walk
    finds it: the newest; of two as new, the earlier side's, as a server row comes first among
    rows of a date, then the newer row."""
    first: dict[str, tuple[tuple[bool, int, int, int], _Leader]] = {}
    for kind, leaders in enumerate(sides):
        for leader in leaders:
            date, key, row_id = leader[0], leader[1], leader[2]
            rank = (date is None, -(date or 0), kind, -row_id)
            held = first.get(key)
            if held is None or rank < held[0]:
                first[key] = (rank, leader)
    return [leader for _, leader in first.values()]


#: The ids of some conversations of one kind, from a JSON list.
_IDS = "(SELECT value FROM json_each(:explorer_ids))"


def _keyed(side: _Side, kind: str, column: str) -> str:
    """Build the statement that counts a side's rows of some conversations of one kind, by a
    column: a thread's rows by their thread, a row on its own by its id.

    Returns:
        A statement that gives each conversation's key, its rows, those unread and those in the
        vault.
    """
    return (
        f"SELECT '{kind}' || {column}, count(*), {_sums(side)} "  # noqa: S608 - constants
        f"FROM {side.rows} WHERE {side.where} AND {column} IN {_IDS} GROUP BY {column}"
    )


def _copies_where(source: Source, scope: Scope) -> str | None:
    """The conditions a copy ``v``, in its folder ``vf``, meets on the folder's vault side in
    a scope, for a copy found from its thread: its folder only checked, as in
    :func:`_copy_of_thread`. None when no vault file's name carries the view's flag."""
    where = _vault_view(source, "v", indexed=False)
    if where is None:
        return None
    if scope is Scope.ALL and not source.retired:
        where.append(f"NOT {VAULT_ON_SERVER}")
    return " AND ".join(where)


def _thread_copies(where: str) -> str:
    """Build the statement that counts some threads' copies ``v`` that meet a condition, each
    once: found from each thread of ``:explorer_ids``, as :func:`_copy_of_thread` finds one.

    Returns:
        A statement that gives each thread's key, its copies, how many are unread, and none in
        the vault, as :func:`_keyed` counts a side's.
    """
    columns = f"{{thread}} AS thread, v.id AS id, {_VAULT_UNREAD} AS unread"
    by_identity = f"""SELECT {columns.format(thread="o.thread")} FROM server_messages o
        CROSS JOIN {VAULT_SCHEMA}.messages v ON v.account = o.account AND v.identity = o.identity
        CROSS JOIN {VAULT_SCHEMA}.folders vf ON vf.id = v.folder_id
        WHERE o.thread IN {_IDS} AND {where}"""  # noqa: S608 - built from constants
    by_provenance = f"""SELECT {columns.format(thread="o.thread")} FROM server_messages o
        CROSS JOIN folders g ON g.id = o.folder_id
        CROSS JOIN {VAULT_SCHEMA}.folders vf ON vf.account = g.account AND vf.name = g.name
        CROSS JOIN {VAULT_SCHEMA}.messages v ON v.folder_id = vf.id
            AND v.uidvalidity = o.uidvalidity AND v.uid = o.uid
        WHERE o.thread IN {_IDS} AND {where}"""  # noqa: S608 - built from constants
    own = own_copies(columns.format(thread="b.thread"), f"b.thread IN {_IDS} AND {where}")
    return (
        "SELECT 't' || thread, count(*), coalesce(sum(unread), 0), 0 FROM ("  # noqa: S608
        f"{by_identity} UNION {by_provenance} UNION {own}) GROUP BY thread"
    )


def _every_conversation(side: _Side, retired: bool) -> list[str]:
    """Build the statements that count every conversation of a side, once each, as main's
    unpaged level did: a thread's rows by their thread, which the server side's index of a
    folder's rows by thread gives in order, and each row without one on its own.

    Returns:
        Statements that give each conversation's key, its rows, those unread and those in the
        vault.
    """
    rows = f"FROM {side.rows} WHERE {side.where}"
    if side.kind == SERVER:
        return [
            f"SELECT 't' || s.thread, count(*), {_sums(side)} {rows} "  # noqa: S608
            "AND s.thread IS NOT NULL GROUP BY s.thread",
            f"SELECT 's' || s.id, count(*), {_sums(side)} {rows} "  # noqa: S608
            "AND s.thread IS NULL GROUP BY s.id",
        ]
    key = "'v' || v.id" if retired else f"coalesce('t' || {VAULT_THREAD}, 'v' || v.id)"
    return [
        f"SELECT {key} AS explorer_key, count(*), {_sums(side)} {rows} "  # noqa: S608
        "GROUP BY explorer_key"
    ]


def _conversation_counts(
    cache: sqlite3.Connection,
    source: Source,
    scope: Scope,
    sides: Sequence[_Side],
    keys: Sequence[str],
    *,
    whole: bool,
) -> dict[str, Counts]:
    """Count some conversations of a level: each thread's rows in the folder in the scope, and
    each row without one on its own.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        source: The folder.
        scope: Which of its rows.
        sides: The sides the scope reads.
        keys: The conversations' keys.
        whole: Count every conversation of each side in one statement, rather than each of
            these from its thread: for a level read to its end, which can hold tens of
            thousands.

    Returns:
        Each one's counts, by its key.
    """
    wanted: dict[str, list[int]] = {"t": [], "s": [], "v": []}
    for key in keys:
        wanted[key[0]].append(int(key[1:]))
    statements: list[tuple[_Side, str | None, str]] = []
    for side in sides:
        if whole:
            statements += [(side, None, each) for each in _every_conversation(side, source.retired)]
        elif side.kind == SERVER:
            statements.append((side, "t", _keyed(side, "t", "s.thread")))
            statements.append((side, "s", _keyed(side, "s", "s.id")))
        else:
            statements.append((side, "v", _keyed(side, "v", "v.id")))
            where = _copies_where(source, scope)
            if where is not None:
                statements.append((side, "t", _thread_copies(where)))
    found = {key: [0, 0, 0, 0] for key in keys}
    for side, kind, statement in statements:
        params: dict[str, object] = {**side.params, "explorer_seen": _SEEN}
        if kind is not None:
            if not wanted[kind]:
                continue
            params["explorer_ids"] = json.dumps(wanted[kind])
        for key, rows, unread, copies in cache.execute(statement, params):
            counts = found.get(key)
            if counts is not None:
                counts[0 if side.kind == SERVER else 1] += rows
                counts[2] += unread
                counts[3] += copies
    return {key: Counts(*counts) for key, counts in found.items()}


def _conversations(
    cache: sqlite3.Connection, source: Listed, scope: Scope, after: Group | None, limit: int | None
) -> Page:
    """Read a page of conversations, after a group: a folder's, those of folders listed as
    one, or those in a view's mail (#163)."""
    if isinstance(source, Unified):
        return _unified_conversations(cache, source, scope, after, limit)
    if isinstance(source, Matching):
        return _matching_conversations(cache, source, scope, after, limit)
    return _folder_conversations(cache, source, scope, after, limit)


def _unified_conversations(
    cache: sqlite3.Connection,
    unified: Unified,
    scope: Scope,
    after: Group | None,
    limit: int | None,
) -> Page:
    """Read a page of the conversations of folders listed as one, such as All Inboxes (#163):
    each folder's after the group, as on its own, merged in the level's order. A conversation
    stays in its account (#10), and each account has one folder here at most, so no two
    folders share one, and each says its account."""
    found: list[Group] = []
    more = False
    with read_transaction(cache):
        for source in unified.sources:
            page = _folder_conversations(cache, source, scope, after, limit)
            found += [replace(group, account=source.account) for group in page.groups]
            more = more or page.more
    found.sort(key=lambda group: _order(Mode.CONVERSATION, group, {}))
    if limit is None or len(found) <= limit:
        return Page(tuple(found), more)
    return Page(tuple(found[:limit]), True)


def _matching_conversations(
    cache: sqlite3.Connection,
    matching: Matching,
    scope: Scope,
    after: Group | None,
    limit: int | None,
) -> Page:
    """Read a page of the conversations in a view's mail (#163), after a group: each at its
    newest row there, on either side, as a folder's is (:func:`_first_of_each`), its key and
    order a folder's, labeled by that row's subject, and with the account its thread is in.

    A view's mail spans every folder, which no index by thread covers, so each read finds every
    row's conversation, which costs about as much as a row each, then counts and labels only
    the page's, from their rows alone. A retired account's copies are each a conversation of
    their own, as in its folders (D7).
    """
    edge = None if after is None else (after.newest, after.key)
    retired = json.dumps(list(matching.retired))
    first: dict[str, tuple[tuple[bool, int, int, int], int, int | None, int, str]] = {}
    members: dict[str, list[tuple[int, int]]] = {}
    with read_transaction(cache):
        sides = _sides(matching, scope)
        for side in sides:
            statement, params = _every_row(side), {**side.params, "explorer_retired": retired}
            for date, key, row_id, account in cache.execute(statement, params):
                rank = (date is None, -(date or 0), side.kind, -row_id)
                held = first.get(key)
                if held is None or rank < held[0]:
                    first[key] = (rank, side.kind, date, row_id, account)
                members.setdefault(key, []).append((side.kind, row_id))
        found = sorted(first.items(), key=lambda each: _place((each[1][2], each[0])))
        if edge is not None:
            found = [each for each in found if _place((each[1][2], each[0])) > _place(edge)]
        shown = found if limit is None else found[:limit]
        labels = _subjects(cache, [(kind, row_id) for _, (_, kind, _, row_id, _) in shown])
        counts = _counted(cache, sides, {key: members[key] for key, _ in shown}, retired)
    groups = tuple(
        Group(
            (key,),
            _label(Mode.CONVERSATION, (key,), labels.get((kind, row_id))),
            counts.get(key, Counts()),
            True,
            newest=date,
            account=account,
        )
        for key, (_, kind, date, row_id, account) in shown
    )
    return Page(groups, len(found) > len(shown))


def _matching_key(side: _Side) -> str:
    """Build a view's row's conversation key: its thread's, or its own without one; a retired
    account's copy's own, always (D7). Over a vault row, with its thread ``vt``."""
    if side.kind == SERVER:
        return "coalesce('t' || s.thread, 's' || s.id)"
    alone = "v.account IN (SELECT value FROM json_each(:explorer_retired))"
    return f"(CASE WHEN {alone} THEN 'v' || v.id ELSE coalesce('t' || vt.value, 'v' || v.id) END)"


def _threaded(side: _Side) -> str:
    """A side's FROM clause, a vault row's thread joined last, once for each row (#160)."""
    return side.rows if side.kind == SERVER else f"{side.rows} CROSS JOIN {VAULT_THREAD_TABLE} vt"


def _every_row(side: _Side) -> str:
    """Build the statement that reads each of a view's side's rows: its INTERNALDATE, its
    conversation's key, its id and its account."""
    a = side.alias
    return (
        f"SELECT {a}.internal_date, {_matching_key(side)}, {a}.id, {a}.account "  # noqa: S608
        f"FROM {_threaded(side)} WHERE {side.where}"
    )


def _subjects(
    cache: sqlite3.Connection, rows: Sequence[tuple[int, int]]
) -> dict[tuple[int, int], str | None]:
    """Read some rows' subjects, as the List shows them, by each row's kind and id."""
    found: dict[tuple[int, int], str | None] = {}
    for kind, column, rows_from in (
        (SERVER, SERVER_SUBJECT_ALONE, "server_messages s"),
        (VAULT, VAULT_SUBJECT, _VAULT_SHOWN_ROWS),
    ):
        ids = [row_id for each, row_id in rows if each == kind]
        if not ids:
            continue
        alias = "s" if kind == SERVER else "v"
        statement = (
            f"SELECT {alias}.id, {column} FROM {rows_from} "  # noqa: S608 - constants
            f"WHERE {alias}.id IN (SELECT value FROM json_each(?))"
        )
        for row_id, subject in cache.execute(statement, (json.dumps(ids),)):
            found[kind, row_id] = subject
    return found


def _counted(
    cache: sqlite3.Connection,
    sides: Sequence[_Side],
    members: dict[str, list[tuple[int, int]]],
    retired: str,
) -> dict[str, Counts]:
    """Count some conversations of a view's mail from their rows alone, each side's by their
    ids, as a folder's are counted (:func:`_sums`)."""
    found: dict[str, list[int]] = {}
    for side in sides:
        ids = [row_id for rows in members.values() for kind, row_id in rows if kind == side.kind]
        if not ids:
            continue
        a = side.alias
        statement = (
            f"SELECT {_matching_key(side)}, count(*), {_sums(side)} "  # noqa: S608 - constants
            f"FROM {_threaded(side)} WHERE {side.where} AND {a}.id IN {_IDS} GROUP BY 1"
        )
        params = {
            **side.params,
            "explorer_seen": _SEEN,
            "explorer_ids": json.dumps(ids),
            "explorer_retired": retired,
        }
        for key, rows, unread, copies in cache.execute(statement, params):
            counts = found.setdefault(key, [0, 0, 0, 0])
            counts[0 if side.kind == SERVER else 1] += rows
            counts[2] += unread
            counts[3] += copies
    return {key: Counts(*counts) for key, counts in found.items()}


def _folder_conversations(
    cache: sqlite3.Connection, source: Source, scope: Scope, after: Group | None, limit: int | None
) -> Page:
    """Read a page of a folder's conversations, after a group: each side's walk, merged in the
    level's order, then the page's counts.

    Read to its end (no limit), the level takes each side's conversations at their newest rows
    on that side, and keeps a conversation's first of the two: the newer; of two as new, the
    server's, since a server row comes first among rows of a date. That is what a page's walk
    tests each row for, and costs a whole level less.

    Raises:
        ValueError: For a folder kept to some of its rows (:attr:`Source.within`): a
            conversation's newest row is found among all of the folder's.
    """
    if source.within is not None:
        raise ValueError("a level of conversations reads a whole folder")
    edge = None if after is None else (after.newest, after.key)
    with read_transaction(cache):
        sides = _sides(source, scope)
        server = next((side for side in sides if side.kind == SERVER), None)
        vault = next((side for side in sides if side.kind != SERVER), None)
        local = limit is None
        wanted = None if local else limit + 1
        walks = []
        if server is not None:
            walks.append(_server_walk(source, server, vault, local=local))
        if vault is not None:
            walks.append(_vault_walk(source, scope, server, vault, local=local))
        if local:
            found = _first_of_each([_leaders(cache, walk, None, None) for walk in walks])
        else:
            found = [each for walk in walks for each in _leaders(cache, walk, edge, wanted)]
        found.sort(key=_place)
        if local and edge is not None:
            found = [leader for leader in found if _place(leader) > _place(edge)]
        shown = found if limit is None else found[:limit]
        keys = [key for _, key, _, _ in shown]
        counts = _conversation_counts(cache, source, scope, sides, keys, whole=local)
    groups = tuple(
        Group((key,), _label(Mode.CONVERSATION, (key,), label), counts[key], True, newest=date)
        for date, key, _, label in shown
    )
    return Page(groups, len(found) > len(shown))


# --- Reading a level --------------------------------------------------------------------------


def page(
    cache: sqlite3.Connection,
    source: Listed,
    scope: Scope,
    mode: Mode,
    parent: Sequence[str] = (),
    *,
    after: Group | None = None,
    limit: int | None = PAGE,
    days: bool = False,
    tz: tzinfo | None = None,
) -> Page:
    """Read a page of a level's groups, by keyset, every count of each known.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        source: The folder; or folders listed as one, as All Inboxes, or a view's mail
            (#163), whose groups are counted across their folders and accounts.
        scope: Which of its rows, as the List shows them.
        mode: How to group them.
        parent: The group whose groups to read; empty for the top level.
        after: The last group of the page before, as read then; None for the first page.
        limit: The most groups; None for all of them after ``after``.
        days: Whether date groups go down to days.
        tz: The time zone of date groups; None for the local one.

    Returns:
        The groups that hold mail, in their order: dates newest first, then mail without a
        date; senders with the most mail first; conversations newest first. None at all for a
        parent that is a leaf, or that no group can have.
    """
    parent = tuple(parent)
    if not valid(mode, parent, days=days) or (parent and is_leaf(mode, parent, days=days)):
        return Page((), False)
    if mode is Mode.CONVERSATION:
        return _conversations(cache, source, scope, after, limit)
    level, order = _whole(cache, source, scope, mode, parent, days, tz)
    if after is not None:
        edge = _order(mode, after, order)
        level = [group for group in level if _order(mode, group, order) > edge]
    if limit is None or len(level) <= limit:
        return Page(tuple(level), False)
    return Page(tuple(level[:limit]), True)


def groups(
    cache: sqlite3.Connection,
    source: Listed,
    scope: Scope,
    mode: Mode,
    parent: Sequence[str] = (),
    *,
    days: bool = False,
    tz: tzinfo | None = None,
) -> list[Group]:
    """Read every group of a level, unpaged, every count of each known: :func:`page` with no
    limit.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        source: The folder, folders listed as one, or a view's mail.
        scope: Which of its rows, as the List shows them.
        mode: How to group them.
        parent: The group whose groups to read; empty for the top level.
        days: Whether date groups go down to days.
        tz: The time zone of date groups; None for the local one.

    Returns:
        The groups that hold mail, in their order.
    """
    return list(page(cache, source, scope, mode, parent, limit=None, days=days, tz=tz).groups)


def server_ids(
    cache: sqlite3.Connection, source: Source, scope: Scope, chosen: Iterable[Within]
) -> list[int]:
    """Read the server rows of some groups, for archiving them (``e``): the server's rows the
    List lists in each, in the scope. The Vault scope lists none.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        source: The folder.
        scope: Which of its rows.
        chosen: The groups' rows (:func:`within`).

    Returns:
        The ``server_messages`` ids, each once, oldest row first.
    """
    found = server_rows(cache, source, scope, chosen)
    return sorted({row for rows in found.values() for row in rows})


def server_rows(
    cache: sqlite3.Connection, source: Listed, scope: Scope, chosen: Iterable[Within]
) -> dict[str, list[int]]:
    """Read the server rows of some groups by account, for archiving them (``e``): the
    server's rows the List lists in each, in the scope; of a folder, of each folder of a
    unified list, or of a view's mail (#163), whose groups span accounts. The Vault scope lists
    none.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        source: The folder, folders listed as one, or a view's mail.
        scope: Which of its rows.
        chosen: The groups' rows (:func:`within`).

    Returns:
        Each account's ``server_messages`` ids, each once, oldest row first.
    """
    found: dict[str, set[int]] = {}
    with read_transaction(cache):
        for each in chosen:
            for account, rows in _listed_server_rows(cache, kept_to(source, each), scope).items():
                found.setdefault(account, set()).update(rows)
    return {account: sorted(rows) for account, rows in found.items()}


def _label(mode: Mode, path: tuple[str, ...], label: str | None) -> str:
    """What a group is called: a year, a month or a day, a domain or an address, or a
    conversation's subject."""
    key = path[-1]
    match mode:
        case Mode.DATE:
            if key == UNDATED:
                return "(no date)"
            if len(path) == 1:
                return key
            if len(path) == 2:
                return calendar.month_name[int(key[-2:])]
            found = _DAY.match(key)
            if found is None:  # Never: a level's keys are its own.
                return key
            day = date(int(found[1]), int(found[2]), int(found[3]))
            return f"{calendar.day_name[day.weekday()]} {day.day}"
        case Mode.SENDER:
            if len(path) == 1:
                return key or "(no domain)"
            return key or "(no address)"
        case _:
            return label or "(no subject)"


def _order(mode: Mode, group: Group, buckets: dict[str, int]) -> tuple[object, ...]:
    """Where a group comes in its level: dates newest first; senders with the most mail first;
    conversations newest first."""
    match mode:
        case Mode.DATE:
            return (buckets.get(group.key, len(buckets)),)
        case Mode.SENDER:
            return (group.key == "", -group.counts.emails, group.key)
        case _:
            return (group.newest is None, -(group.newest or 0), group.key)


# --- Where Explorer was left (D19) ------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Position:
    """Where Explorer was left in a folder, kept in ``cache.db``'s ``ui_state`` (D19) so that
    the next launch opens on it (:mod:`mail_archive.core.ui_state`).

    Attributes:
        shown: Whether the folder shows Explorer rather than the List.
        mode: How it groups the folder's mail.
        days: Whether its date groups go down to days.
        path: The group the cursor is on; empty for the first.
        rows: Whether that group's messages show in its place.
    """

    shown: bool = False
    mode: Mode = Mode.DATE
    days: bool = False
    path: tuple[str, ...] = ()
    rows: bool = False

    def dumps(self) -> str:
        """Write it as ``ui_state`` keeps it: JSON.

        Returns:
            The text.
        """
        return json.dumps(
            {
                "shown": self.shown,
                "mode": self.mode.value,
                "days": self.days,
                "path": list(self.path),
                "rows": self.rows,
            },
            separators=(",", ":"),
        )

    @classmethod
    def loads(cls, text: str) -> Position:
        """Read it as ``ui_state`` keeps it. Losing it is harmless (D19), so anything this app
        can't read, as a later release may write, reads as its default: a path no group of the
        mode can have as the top of the folder.

        Args:
            text: The text.

        Returns:
            The position.
        """
        try:
            kept = json.loads(text)
        except ValueError:
            return cls()
        if not isinstance(kept, dict):
            return cls()
        try:
            mode = Mode(kept.get("mode", Mode.DATE.value))
        except ValueError:
            mode = Mode.DATE
        days = kept.get("days") is True
        path = kept.get("path")
        listed = tuple(path) if isinstance(path, list) else ()
        if not valid(mode, listed, days=days):
            listed = ()
        return cls(
            shown=kept.get("shown") is True,
            mode=mode,
            days=days,
            path=listed,
            rows=kept.get("rows") is True and bool(listed) and is_leaf(mode, listed, days=days),
        )
