"""Bulk operations' date ranges (#15): what ``B`` picks a folder's mail by, by INTERNALDATE in
the local time zone (D18).

Bulk operations (docs/PLAN.md §6.3) pick mail three ways: a year, a preset, or a custom range of
days. Each is a :class:`DateRange`: the first moment it holds and the first moment after it, in
Unix seconds, each where a day starts in the time zone, as search's ``after:`` and ``before:``
take a day and Explorer's date groups hold one (``core.search._day_start``). So a year picked
here holds what Explorer's group of that year holds, around a change of daylight saving time
too: a day whose midnight the clocks skipped starts as the skip ends, and a day whose midnight
comes twice starts at the first.

The presets count from the day the clock says it is in the time zone:

- **Today:** since the day started.
- **Yesterday:** the day before, from its start to today's.
- **Last week:** the last 7 days, today included: since the start of the day 6 days before.
- **Last 30 days** and **Last 90 days:** the same, rolling over 30 and 90 days.
- **This year:** since January 1.
- **Last year:** the calendar year before, from its January 1 to this one's.
- **All:** every message, whatever its date, mail without one too.

A range with an end holds nothing from that moment on; one without holds mail dated later than
the clock, as a server with a fast clock dates it. Mail without an INTERNALDATE is only in All.

:func:`years` counts the mail of each year a selection holds, through the engine's own selection
(:func:`mail_archive.core.jobs.selection_dates`), so that the counts are of what archive &
delete would take. Nothing here imports Textual, and the counts run on a thread of the TUI's,
never the UI thread (D6).
"""

import sqlite3
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from enum import StrEnum

from mail_archive.core.explorer import _local
from mail_archive.core.jobs import selection_dates
from mail_archive.core.search import _day_start


class Preset(StrEnum):
    """A preset range of dates; the values are what the dialog calls them."""

    TODAY = "Today"
    YESTERDAY = "Yesterday"
    LAST_WEEK = "Last week"
    LAST_30_DAYS = "Last 30 days"
    LAST_90_DAYS = "Last 90 days"
    THIS_YEAR = "This year"
    LAST_YEAR = "Last year"
    ALL = "All"


#: How many days back each rolling preset starts, today being 0.
_DAYS_BACK = {
    Preset.TODAY: 0,
    Preset.LAST_WEEK: 6,
    Preset.LAST_30_DAYS: 29,
    Preset.LAST_90_DAYS: 89,
}


@dataclass(frozen=True, slots=True)
class DateRange:
    """Some INTERNALDATEs: from the first moment a range holds to the first after it.

    Attributes:
        after: The first moment it holds, in Unix seconds; None when it has no start.
        before: The first moment after it, in Unix seconds; None when it has no end.
        words: What it is called, such as ``2024`` or ``Last 30 days``.
    """

    after: int | None
    before: int | None
    words: str

    @property
    def bounds(self) -> tuple[datetime | None, datetime | None]:
        """Its start and its end as times in UTC, as the engine takes them
        (:func:`~mail_archive.core.jobs.plan_archive_delete`)."""
        return _time(self.after), _time(self.before)


def _time(moment: int | None) -> datetime | None:
    """A moment in Unix seconds as a time in UTC; None stays None, and one no date holds is the
    earliest or the latest time, as at the calendar's edges in a zone east or west of UTC."""
    if moment is None:
        return None
    try:
        return datetime.fromtimestamp(moment, UTC)
    except OverflowError, OSError, ValueError:
        return (datetime.min if moment < 0 else datetime.max).replace(tzinfo=UTC)


def today(now: datetime, tz: tzinfo | None) -> date:
    """Say what day it is in a time zone.

    Args:
        now: The time, with its zone.
        tz: The zone; None for the local one.

    Returns:
        The day.
    """
    return now.astimezone(tz).date()


def preset_range(preset: Preset, on: date, tz: tzinfo | None) -> DateRange:
    """Find the dates a preset holds.

    Args:
        preset: The preset.
        on: The day it is in the time zone (:func:`today`).
        tz: The time zone; None for the local one.

    Returns:
        The range, called by the preset's name.
    """
    words = preset.value
    if preset is Preset.ALL:
        return DateRange(None, None, words)
    if preset is Preset.YESTERDAY:
        return DateRange(_start(_days_before(on, 1), tz), _start(on, tz), words)
    if preset is Preset.THIS_YEAR:
        return DateRange(_start(date(on.year, 1, 1), tz), None, words)
    if preset is Preset.LAST_YEAR:
        this_year = _start(date(on.year, 1, 1), tz)
        if on.year == date.min.year:  # No year before the calendar's first: nothing is in it.
            return DateRange(this_year, this_year, words)
        return DateRange(_start(date(on.year - 1, 1, 1), tz), this_year, words)
    return DateRange(_start(_days_before(on, _DAYS_BACK[preset]), tz), None, words)


def year_range(year: int, tz: tzinfo | None) -> DateRange:
    """Find the dates a year holds: from its January 1 to the next one's, where each starts in
    the time zone; the calendar's first year from the earliest moment, and its last to the
    latest, as Explorer's groups at its edges hold them (#282).

    Args:
        year: The year, from 1 to 9999.
        tz: The time zone; None for the local one.

    Returns:
        The range, called by the year.
    """
    after = None if year <= date.min.year else _start(date(year, 1, 1), tz)
    before = None if year >= date.max.year else _start(date(year + 1, 1, 1), tz)
    return DateRange(after, before, str(year))


def custom_range(first: date | None, last: date | None, tz: tzinfo | None) -> DateRange:
    """Find the dates from one day to another, both included.

    Args:
        first: The first day; None for no start.
        last: The last day; None for no end.
        tz: The time zone; None for the local one.

    Returns:
        The range, called by its days, such as ``2024-01-01 to 2024-03-31``.

    Raises:
        ValueError: If the last day comes before the first.
    """
    if first is not None and last is not None and last < first:
        raise ValueError("the last day comes before the first")
    after = None if first is None or first == date.min else _start(first, tz)
    before = None if last is None or last == date.max else _start(last + timedelta(days=1), tz)
    if first is not None and last is not None:
        words = first.isoformat() if first == last else f"{first.isoformat()} to {last.isoformat()}"
    elif first is not None:
        words = f"from {first.isoformat()}"
    elif last is not None:
        words = f"to {last.isoformat()}"
    else:
        words = Preset.ALL.value
    return DateRange(after, before, words)


def years(
    cache: sqlite3.Connection,
    account: str,
    *,
    folder: str | None = None,
    ids: Collection[int] | None = None,
    tz: tzinfo | None = None,
) -> list[tuple[int, int]]:
    """Count a selection's mail in each year it holds, as archive & delete would select it.

    Its dates are read once, each counted in the year it falls in in the time zone, which is
    the year whose range (:func:`year_range`) holds it: so a wild date, as of year 1, adds one
    year to the list, not a read of every year between.

    Args:
        cache: The header cache.
        account: The account id.
        folder: Only this folder, as sync lists it.
        ids: Only these rows of the header cache's ``server_messages``, as a Gmail view's.
        tz: The time zone; None for the local one.

    Returns:
        Each year with mail in it, and how many messages, newest first.
    """
    starts: dict[int, int | None] = {}

    def start_of(year: int) -> int | None:
        """When a year starts, as :func:`year_range` has it; None for the calendar's first."""
        if year not in starts:
            starts[year] = year_range(year, tz).after
        return starts[year]

    def year_of(moment: int) -> int:
        """The year whose range holds a moment: its local year, unless the clocks went back
        across a New Year, as Arizona's did on January 1, 1944, so the wall clock reads the old
        year after the new one's range has begun, or forward, the other way round."""
        year = _local(moment, tz).year
        later, now = start_of(year + 1) if year < date.max.year else None, start_of(year)
        if later is not None and moment >= later:
            return year + 1
        if now is not None and moment < now:
            return year - 1
        return year

    counted = Counter(
        year_of(moment) for moment in selection_dates(cache, account, folder=folder, ids=ids)
    )
    return sorted(counted.items(), reverse=True)


def _start(day: date, tz: tzinfo | None) -> int:
    """When a day starts in a time zone, in Unix seconds (``core.search._day_start``)."""
    return _day_start(day, tz)


def _days_before(day: date, days: int) -> date:
    """The day some days before another; the calendar's first, if it starts later."""
    try:
        return day - timedelta(days=days)
    except OverflowError:
        return date.min
