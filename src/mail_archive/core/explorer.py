"""Explorer (#11): a folder's mail as a tree of groups, by date, by sender or by conversation.

Explorer (docs/PLAN.md §6.3) browses one folder in a scope as the List lists it, each message on
its own (:func:`mail_archive.core.listing.page`): the server's rows the scope shows, and in All
the vault copies the server has no present copy of. It groups them and changes nothing: a group
is a view over ``cache.db`` and ``vault.db``, which makes no mailbox and moves no file.

**Modes** (:class:`Mode`):

- **Date**: years, then months, then, with ``days``, days, by INTERNALDATE in the local time zone
  (D18), as the List sorts. Mail without one is in a group of its own, *(no date)*, last.
- **Sender**: domains, then addresses, by the sender's address as the List shows it, which sync
  and the search index write with :func:`~mail_archive.core.identity.normalize_address` (#3). A
  domain is what follows an address's last ``@``; an address without one is under *(no
  domain)*, and mail without an address under *(no address)* there.
- **Conversation**: the folder's conversations (#10), newest first, each with its messages in the
  folder in the scope. A message without a thread yet is a conversation of its own, and so is
  each of a retired account's (D7), as the List shows them.

**Paths** name a group: its key at each level from the top, as text, so that they keep in
``cache.db``'s ``ui_state`` (D19, :class:`Position`): a year ``2026``, a month ``2026-10``, a day
``2026-10-18``, or :data:`UNDATED`; a domain, then an address; a conversation ``t<thread>``, or
``s<row>`` and ``v<row>`` for a server row or a vault copy on its own.

**Counts** come from set-based SQL, never from loading a level's rows: a statement per side,
which for dates is one range of the folder's index by date per group. A group's emails and
unread come first (:func:`groups`); how many of its server rows have a vault copy second
(:func:`in_vault`), since that tests each row as the List's states do
(:data:`~mail_archive.core.state.SERVER_IN_VAULT`) and costs several times more. The TUI shows a
level as soon as the first is read, as the List shows its rows before its header's counts. A
vault copy is in the vault, so the vault side needs no second count.

**A group's rows** are the List's rows that fall in it: :func:`within` gives them as a
:class:`~mail_archive.core.listing.Within` of the folder's source, built from the same rules as
the counts, which the TUI's list reads for a group's messages, a search inside the group runs
within (``/``), and :func:`server_ids` takes the server rows of, for archiving the group (``e``).

Nothing here imports Textual; the TUI calls it on its data thread (D6). Sender names, addresses
and subjects are untrusted text (D20), which the TUI draws through ``safe_line()``.

Typical usage example:

    with attach_vault(cache, vault):
        years = groups(cache, inbox, Scope.ALL, Mode.DATE)
        copies = in_vault(cache, inbox, Scope.ALL, Mode.DATE)
        months = groups(cache, inbox, Scope.ALL, Mode.DATE, years[0].path)
"""

import calendar
import json
import re
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, tzinfo
from enum import StrEnum

from mail_archive.core.conversations import VAULT_THREAD
from mail_archive.core.db import read_transaction
from mail_archive.core.listing import (
    SERVER,
    SERVER_ADDRESS_ALONE,
    SERVER_FROM_ADDRESS,
    SERVER_FROM_NAME,
    SERVER_SHOWN_JOINS,
    SERVER_SUBJECT,
    VAULT_ADDRESS_ALONE,
    VAULT_FROM_ADDRESS,
    VAULT_FROM_NAME,
    VAULT_SHOWN_JOINS,
    VAULT_SUBJECT,
    Scope,
    Source,
    Within,
    _Side,
    _sides,
)
from mail_archive.core.listing import server_ids as _folder_server_ids
from mail_archive.core.search import _day_start
from mail_archive.core.state import SERVER_IN_VAULT, VAULT_SCHEMA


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
        server_in_vault: How many of its server rows have a vault copy; None until counted
            (:func:`in_vault`).
    """

    server: int = 0
    vault: int = 0
    unread: int = 0
    server_in_vault: int | None = None

    @property
    def emails(self) -> int:
        """How many messages it holds."""
        return self.server + self.vault

    @property
    def in_vault(self) -> int | None:
        """How many of them are in the vault, or None until the server's are counted. A vault
        copy is in the vault."""
        if self.server_in_vault is None:
            return None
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
    """

    path: tuple[str, ...]
    label: str
    counts: Counts
    leaf: bool
    name: str | None = None
    newest: int | None = None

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
        or a day; ``(0, 0)`` for the group of mail without a date; None for a path no date
        group has.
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
            return _start(date(year, 1, 1), tz), _start(_next_year(year), tz)
        month = parts[1]
        if month is None or int(month[1]) != year:
            return None
        first = date(year, int(month[2]), 1)
        if len(path) == 2:
            return _start(first, tz), _start(_next_month(first), tz)
        day = parts[2]
        if day is None or (int(day[1]), int(day[2])) != (year, first.month):
            return None
        when = date(year, first.month, int(day[3]))
    except ValueError:  # No such year, month or day.
        return None
    return _start(when, tz), _start(when + timedelta(days=1), tz)


def _next_year(year: int) -> date:
    """The first day of the next year; past the last a date holds, the last day."""
    return date(year + 1, 1, 1) if year < date.max.year else date.max


def _next_month(first: date) -> date:
    """The first day of the next month."""
    if first.month == 12:
        return _next_year(first.year)
    return date(first.year, first.month + 1, 1)


def _start(day: date, tz: tzinfo | None) -> int:
    """When a day starts in a time zone, as search's ``after:`` takes a day (D18), so that a
    date group holds what ``after:`` its first day and ``before:`` the next finds."""
    return _day_start(day, tz)


def _local(moment: int, tz: tzinfo | None) -> datetime:
    """A moment in a time zone; None for the local one. One a date can't hold reads as the
    first or last day it can."""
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


def within(mode: Mode, path: Sequence[str], *, tz: tzinfo | None = None) -> Within | None:
    """Give a group's rows: what the List's rows in it meet, by the rules its counts use.

    Args:
        mode: The mode.
        path: The group's path; empty for the whole folder.
        tz: The time zone of date groups; None for the local one.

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
            server = "s.internal_date >= :within_after AND s.internal_date < :within_before"
            vault = "v.internal_date >= :within_after AND v.internal_date < :within_before"
            return Within(server, vault, params)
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


def _both(first: Within | None, second: Within | None) -> Within | None:
    """Rows that meet both of two conditions."""
    if first is None or second is None:
        return first or second
    return Within(
        f"({first.server}) AND ({second.server})",
        f"({first.vault}) AND ({second.vault})",
        first.params + second.params,
    )


def _within_source(source: Source, mode: Mode, path: Sequence[str], tz: tzinfo | None) -> Source:
    """The folder kept to a group's rows; the folder itself for the top."""
    return replace(source, within=_both(source.within, within(mode, path, tz=tz)))


# --- Counting ---------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Bucket:
    """One date group of a level: its key, and the INTERNALDATEs it holds, or None for mail
    without one."""

    key: str
    span: tuple[int, int] | None


def _buckets(
    cache: sqlite3.Connection,
    source: Source,
    sides: Sequence[_Side],
    parent: Sequence[str],
    days: bool,
    tz: tzinfo | None,
) -> list[_Bucket]:
    """List the date groups a level can have, newest first: the years from the folder's first
    to its last, with the group of mail without a date; a year's months; a month's days."""
    if not parent:
        dates = _dates(cache, source, sides)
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


def _dates(cache: sqlite3.Connection, source: Source, sides: Sequence[_Side]) -> list[int]:
    """Find the first and last INTERNALDATEs of the folders that some sides read, each from an
    end of its index by date: of every row the folder holds, which spans those the sides list."""
    tables = []
    for side in sides:
        if side.kind == SERVER and source.server_folder is not None:
            tables.append(("server_messages", source.server_folder))
        elif side.kind != SERVER:
            tables += [(f"{VAULT_SCHEMA}.messages", folder) for folder in source.vault_folders]
    found: list[int] = []
    for table, folder_id in tables:
        for which in ("min", "max"):
            (moment,) = cache.execute(
                f"SELECT {which}(internal_date) FROM {table} WHERE folder_id = ?",  # noqa: S608
                (folder_id,),
            ).fetchone()
            if moment is not None:
                found.append(moment)
    return found


def _date_column(side: _Side) -> str:
    """A side's INTERNALDATE column."""
    return "s.internal_date" if side.kind == SERVER else "v.internal_date"


def _by_date(
    cache: sqlite3.Connection, side: _Side, buckets: Sequence[_Bucket], counted: str
) -> dict[str, tuple[int, int]]:
    """Count a side's rows in each date group, one range of its index by date each.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        side: The side.
        buckets: The groups.
        counted: What to add up besides the rows, such as whether a row is unread.

    Returns:
        Each group's rows and sum, by its key; none for a group without rows.
    """
    column = _date_column(side)
    parts = []
    params: dict[str, object] = {**side.params, "explorer_seen": _SEEN}
    for number, bucket in enumerate(buckets):
        params[f"explorer_key{number}"] = bucket.key
        if bucket.span is None:
            when = f"{column} IS NULL"
        else:
            when = f"{column} >= :explorer_after{number} AND {column} < :explorer_before{number}"
            params[f"explorer_after{number}"], params[f"explorer_before{number}"] = bucket.span
        parts.append(
            f"SELECT :explorer_key{number}, count(*), coalesce(sum({counted}), 0) "  # noqa: S608
            f"FROM {side.rows} WHERE {side.where} AND {when}"
        )
    if not parts:
        return {}
    found = cache.execute(" UNION ALL ".join(parts), params).fetchall()
    return {key: (rows, total) for key, rows, total in found if rows}


def _shown_rows(side: _Side) -> str:
    """A side's rows, with what they show joined: their senders and subjects, as the List's."""
    if side.kind == SERVER:
        return f"{side.rows} {SERVER_SHOWN_JOINS}"
    return f"{VAULT_SCHEMA}.messages v {VAULT_SHOWN_JOINS}"


def _key_sql(side: _Side, mode: Mode, level: int, retired: bool) -> tuple[str, str]:
    """The key a side's row has at a level of the sender or conversation mode, and what labels
    its group: an address group's sender's name, a conversation's subject; else NULL."""
    server = side.kind == SERVER
    if mode is Mode.SENDER:
        address = SERVER_FROM_ADDRESS if server else VAULT_FROM_ADDRESS
        if level == 0:
            return _domain_sql(address), "NULL"
        return f"coalesce({address}, '')", SERVER_FROM_NAME if server else VAULT_FROM_NAME
    if server:
        return "coalesce('t' || s.thread, 's' || s.id)", SERVER_SUBJECT
    if retired:  # Each message on its own, as the List shows them (D7).
        return "'v' || v.id", VAULT_SUBJECT
    return f"coalesce('t' || {VAULT_THREAD}, 'v' || v.id)", VAULT_SUBJECT


def _by_key(
    cache: sqlite3.Connection,
    side: _Side,
    mode: Mode,
    level: int,
    retired: bool,
    counted: str,
) -> list[tuple[str, int, int, int | None, str | None]]:
    """Count a side's rows by their keys at a level of the sender or conversation mode.

    Returns:
        Each key's rows, sum and newest INTERNALDATE, and its label from that newest row: SQLite
        takes a bare column from the row that ``max()`` picks.
    """
    key, label = _key_sql(side, mode, level, retired)
    statement = f"""
        SELECT {key} AS explorer_key, count(*), coalesce(sum({counted}), 0),
            max({_date_column(side)}), {label}
        FROM {_shown_rows(side)} WHERE {side.where}
        GROUP BY explorer_key
        """  # noqa: S608 - built from constants
    params = {**side.params, "explorer_seen": _SEEN}
    return cache.execute(statement, params).fetchall()


def _level_sides(
    source: Source, scope: Scope, mode: Mode, parent: Sequence[str], tz: tzinfo | None
) -> list[_Side]:
    """The sides a level reads: the folder's in the scope, kept to the parent group's rows."""
    return _sides(_within_source(source, mode, parent, tz), scope)


def groups(
    cache: sqlite3.Connection,
    source: Source,
    scope: Scope,
    mode: Mode,
    parent: Sequence[str] = (),
    *,
    days: bool = False,
    tz: tzinfo | None = None,
) -> list[Group]:
    """Count the groups of a level, with each group's emails and unread, in set-based SQL.

    How many of each group's server rows have a vault copy is left for :func:`in_vault`; in the
    Vault scope there are none, so it is known here.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        source: The folder.
        scope: Which of its rows, as the List shows them.
        mode: How to group them.
        parent: The group whose groups to count; empty for the top level.
        days: Whether date groups go down to days.
        tz: The time zone of date groups; None for the local one.

    Returns:
        The groups that hold mail, in their order: dates newest first, then mail without a
        date; senders with the most mail first; conversations newest first. None at all for a
        parent that is a leaf, or that no group can have.
    """
    parent = tuple(parent)
    if not valid(mode, parent, days=days) or (parent and is_leaf(mode, parent, days=days)):
        return []
    level = len(parent)
    with read_transaction(cache):
        sides = _level_sides(source, scope, mode, parent, tz)
        server: dict[str, tuple[int, int]] = {}
        vault: dict[str, tuple[int, int]] = {}
        labels: dict[str, tuple[int | None, str | None]] = {}
        if mode is Mode.DATE:
            buckets = _buckets(cache, source, sides, parent, days, tz)
            for side in sides:
                counted = _SERVER_UNREAD if side.kind == SERVER else _VAULT_UNREAD
                (server if side.kind == SERVER else vault).update(
                    _by_date(cache, side, buckets, counted)
                )
            order = {bucket.key: number for number, bucket in enumerate(buckets)}
        else:
            for side in sides:
                counted = _SERVER_UNREAD if side.kind == SERVER else _VAULT_UNREAD
                found = _by_key(cache, side, mode, level, source.retired, counted)
                for key, rows, unread, newest, label in found:
                    (server if side.kind == SERVER else vault)[key] = (rows, unread)
                    held = labels.get(key)
                    if held is None or (newest is not None and (held[0] or 0) < newest):
                        labels[key] = (newest, label)
            order = {}
    reads_server = any(side.kind == SERVER for side in sides)
    found_groups = []
    for key in {*server, *vault}:
        on_server, unread_server = server.get(key, (0, 0))
        in_vault_side, unread_vault = vault.get(key, (0, 0))
        counts = Counts(
            on_server,
            in_vault_side,
            unread_server + unread_vault,
            None if reads_server and on_server else 0,
        )
        newest, label = labels.get(key, (None, None))
        path = (*parent, key)
        found_groups.append(
            Group(
                path,
                _label(mode, path, label),
                counts,
                is_leaf(mode, path, days=days),
                name=label if mode is Mode.SENDER and level == 1 else None,
                newest=newest,
            )
        )
    return sorted(found_groups, key=lambda group: _order(mode, group, order))


def in_vault(
    cache: sqlite3.Connection,
    source: Source,
    scope: Scope,
    mode: Mode,
    parent: Sequence[str] = (),
    *,
    days: bool = False,
    tz: tzinfo | None = None,
) -> dict[str, int]:
    """Count how many of each group's server rows have a vault copy, for :func:`groups`' level:
    the List's own test (:data:`~mail_archive.core.state.SERVER_IN_VAULT`), in set-based SQL.

    Args:
        cache: The header cache, with ``vault.db`` attached.
        source: The folder.
        scope: Which of its rows.
        mode: How to group them.
        parent: The group whose groups to count; empty for the top level.
        days: Whether date groups go down to days.
        tz: The time zone of date groups; None for the local one.

    Returns:
        Each group's count, by its key; none for a group without server rows.
    """
    parent = tuple(parent)
    if not valid(mode, parent, days=days) or (parent and is_leaf(mode, parent, days=days)):
        return {}
    with read_transaction(cache):
        level = _level_sides(source, scope, mode, parent, tz)
        sides = [side for side in level if side.kind == SERVER]
        counts: dict[str, int] = {}
        for side in sides:
            if mode is Mode.DATE:
                # The level's groups, as groups() lists them, from every side it reads.
                buckets = _buckets(cache, source, level, parent, days, tz)
                found = _by_date(cache, side, buckets, SERVER_IN_VAULT)
                counts.update({key: total for key, (_, total) in found.items()})
            else:
                for key, _, total, _, _ in _by_key(
                    cache, side, mode, len(parent), source.retired, SERVER_IN_VAULT
                ):
                    counts[key] = total
    return counts


def counted(groups_found: Iterable[Group], copies: dict[str, int]) -> list[Group]:
    """Give a level's groups their server rows' vault copies, from :func:`in_vault`.

    Args:
        groups_found: The level's groups.
        copies: How many of each group's server rows have a vault copy, by its key.

    Returns:
        The groups, with every count known.
    """
    return [
        group
        if group.counts.server_in_vault is not None
        else replace(group, counts=replace(group.counts, server_in_vault=copies.get(group.key, 0)))
        for group in groups_found
    ]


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
    if scope is Scope.VAULT:
        return []
    found: set[int] = set()
    with read_transaction(cache):
        for each in chosen:
            found.update(
                _folder_server_ids(cache, replace(source, within=_both(source.within, each)))
            )
    return sorted(found)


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
