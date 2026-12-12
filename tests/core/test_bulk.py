"""Bulk operations' date ranges (#15, D18): each preset, year and custom range starts where a
day starts in the time zone, around changes of daylight saving time and year boundaries; and the
years' counts are the engine's own selection's, as its dry run counts it."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from mail_archive.core.bulk import (
    DateRange,
    Preset,
    custom_range,
    preset_range,
    today,
    year_range,
    years,
)
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.jobs import plan_archive_delete, selection_counts
from mail_archive.core.vault import open_vault
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.mailbox import DemoMailbox
from tests.archiving import ACCOUNT, sync
from tests.messages import note

NEW_YORK = ZoneInfo("America/New_York")

#: Cuba's clocks skip from 00:00 to 01:00 as daylight saving time starts, and go back from 01:00
#: to 00:00 as it ends: so a day there may start at 01:00, and another has its midnight twice.
HAVANA = ZoneInfo("America/Havana")

#: Samoa's clocks run 13 or 14 hours ahead of UTC, so its new year comes before most others.
APIA = ZoneInfo("Pacific/Apia")


def local(moment: int, zone: ZoneInfo) -> datetime:
    """A moment, in Unix seconds, in a zone."""
    return datetime.fromtimestamp(moment, zone)


def starts(moment: int | None, day: date, zone: ZoneInfo) -> bool:
    """Whether a moment is where a day starts in a zone: the first moment of that day there,
    the moment before it on the day before."""
    assert moment is not None
    return local(moment, zone).date() == day and local(moment - 1, zone).date() < day


@pytest.mark.parametrize("zone", [NEW_YORK, HAVANA, APIA, UTC], ids=str)
@pytest.mark.parametrize(
    "on",
    [
        date(2026, 3, 7),  # The day before daylight saving time starts in New York and Havana.
        date(2026, 3, 8),  # The day it starts: 23 hours long there.
        date(2026, 3, 9),  # The day after.
        date(2026, 11, 1),  # The day it ends: 25 hours long.
        date(2026, 11, 2),
        date(2026, 1, 1),  # A year's first day.
        date(2025, 12, 31),  # A year's last.
        date(2024, 2, 29),  # A leap day.
    ],
)
def test_each_preset_starts_and_ends_where_its_days_start_in_the_zone(
    zone: ZoneInfo, on: date
) -> None:
    """Every preset's start is the first moment of its first day in the zone, and its end the
    first moment of the day after its last: so it holds whole days, 23 or 25 hours long around
    a change of daylight saving time, and its year starts and ends on January 1 there."""
    first_days = {
        Preset.TODAY: on,
        Preset.YESTERDAY: on - timedelta(days=1),
        Preset.LAST_WEEK: on - timedelta(days=6),
        Preset.LAST_30_DAYS: on - timedelta(days=29),
        Preset.LAST_90_DAYS: on - timedelta(days=89),
        Preset.THIS_YEAR: date(on.year, 1, 1),
        Preset.LAST_YEAR: date(on.year - 1, 1, 1),
    }
    ends = {Preset.YESTERDAY: on, Preset.LAST_YEAR: date(on.year, 1, 1)}
    for preset, first in first_days.items():
        found = preset_range(preset, on, zone)
        assert found.words == preset.value
        assert starts(found.after, first, zone), preset
        if preset in ends:
            assert starts(found.before, ends[preset], zone), preset
        else:
            assert found.before is None, preset
    assert preset_range(Preset.ALL, on, zone) == DateRange(None, None, "All")


def test_around_daylight_saving_time_a_day_lasts_as_long_as_the_clocks_say() -> None:
    """In New York, yesterday is 23 hours long the day after the clocks go forward, and 25 the
    day after they go back; the last week, from the change on, holds 6 days and 23 hours."""
    spring = preset_range(Preset.YESTERDAY, date(2026, 3, 9), NEW_YORK)
    autumn = preset_range(Preset.YESTERDAY, date(2026, 11, 2), NEW_YORK)
    assert spring.after is not None and spring.before is not None
    assert autumn.after is not None and autumn.before is not None
    assert spring.before - spring.after == 23 * 3600
    assert autumn.before - autumn.after == 25 * 3600
    assert local(spring.after, NEW_YORK) == datetime(2026, 3, 8, tzinfo=NEW_YORK)
    week = preset_range(Preset.LAST_WEEK, date(2026, 3, 14), NEW_YORK)
    assert week.after == int(datetime(2026, 3, 8, 5, tzinfo=UTC).timestamp())


def test_a_day_whose_midnight_was_skipped_starts_as_the_skip_ends() -> None:
    """In Havana the clocks go from 00:00 to 01:00 on 2026-03-08: Today starts at 01:00 that
    day, the day before ends there, and the day itself, Yesterday the day after, lasts 23
    hours."""
    today_range = preset_range(Preset.TODAY, date(2026, 3, 8), HAVANA)
    assert today_range.after is not None
    assert local(today_range.after, HAVANA).timetuple()[:5] == (2026, 3, 8, 1, 0)
    assert preset_range(Preset.YESTERDAY, date(2026, 3, 8), HAVANA).before == today_range.after
    yesterday = preset_range(Preset.YESTERDAY, date(2026, 3, 9), HAVANA)
    assert yesterday.after == today_range.after
    assert yesterday.before is not None
    assert yesterday.before - today_range.after == 23 * 3600


def test_a_year_starts_on_its_january_1_in_the_zone() -> None:
    """A year holds what its January 1 to the next one's hold in the zone: in Apia, 2026
    starts while it is still 2025 in UTC; the calendar's first and last years have no edge."""
    apia = year_range(2026, APIA)
    assert starts(apia.after, date(2026, 1, 1), APIA)
    assert starts(apia.before, date(2027, 1, 1), APIA)
    assert apia.after is not None
    assert apia.after < int(datetime(2026, 1, 1, tzinfo=UTC).timestamp())
    assert year_range(2026, UTC).after == int(datetime(2026, 1, 1, tzinfo=UTC).timestamp())
    assert year_range(1, UTC).after is None and year_range(9999, UTC).before is None
    assert year_range(2026, NEW_YORK).words == "2026"


def test_this_year_and_last_year_turn_over_at_new_year_in_the_zone() -> None:
    """At 23:30 on December 31 in New York it is already January 1 in UTC: the presets count
    from New York's day, so This year is still 2025 there."""
    now = datetime(2026, 1, 1, 4, 30, tzinfo=UTC)  # 2025-12-31 23:30 in New York.
    on = today(now, NEW_YORK)
    assert on == date(2025, 12, 31)
    this_year = preset_range(Preset.THIS_YEAR, on, NEW_YORK)
    assert this_year.after == year_range(2025, NEW_YORK).after
    last_year = preset_range(Preset.LAST_YEAR, on, NEW_YORK)
    assert (last_year.after, last_year.before) == (
        year_range(2024, NEW_YORK).after,
        year_range(2024, NEW_YORK).before,
    )


@pytest.mark.parametrize("local_zone", ["America/New_York", "America/Havana"], indirect=True)
def test_the_local_zone_is_the_one_the_machine_runs_in(local_zone: str) -> None:
    """With no zone given, the presets and years are the local zone's, as the app runs in the
    machine's (D18), around its changes of daylight saving time too."""
    zone = ZoneInfo(local_zone)
    for on in (date(2026, 3, 8), date(2026, 3, 9), date(2026, 11, 1), date(2026, 11, 2)):
        for preset in Preset:
            assert preset_range(preset, on, None) == preset_range(preset, on, zone), (on, preset)
    assert year_range(2026, None) == year_range(2026, zone)
    now = datetime(2026, 3, 8, 6, tzinfo=UTC)
    assert today(now, None) == today(now, zone)


def test_a_custom_range_holds_its_last_day_whole() -> None:
    """From one day to another holds both, the last up to the next day's start; either end may
    be left open; a last day before the first is refused."""
    found = custom_range(date(2026, 3, 1), date(2026, 3, 8), NEW_YORK)
    assert starts(found.after, date(2026, 3, 1), NEW_YORK)
    assert starts(found.before, date(2026, 3, 9), NEW_YORK)
    assert found.words == "2026-03-01 to 2026-03-08"
    one = custom_range(date(2026, 3, 8), date(2026, 3, 8), NEW_YORK)
    assert one.words == "2026-03-08"
    assert one.before is not None and one.after is not None
    assert one.before - one.after == 23 * 3600
    assert custom_range(None, date(2026, 3, 8), UTC).after is None
    assert custom_range(date(2026, 3, 8), None, UTC).before is None
    assert custom_range(None, None, UTC) == DateRange(None, None, "All")
    with pytest.raises(ValueError, match="before the first"):
        custom_range(date(2026, 3, 9), date(2026, 3, 8), UTC)


def test_bounds_are_times_in_utc_as_the_engine_takes_them() -> None:
    """A range's bounds are aware times, which the engine turns back into the same seconds."""
    found = year_range(2024, NEW_YORK)
    after, before = found.bounds
    assert after is not None and before is not None
    assert after.tzinfo is UTC and int(after.timestamp()) == found.after
    assert int(before.timestamp()) == found.before
    assert DateRange(None, None, "All").bounds == (None, None)


@pytest.fixture
def cache(demo_mailbox: DemoMailbox) -> Iterator[sqlite3.Connection]:
    """The shared demo's header cache, read only."""
    with closing(connect(demo_mailbox.backends.data_dir / CACHE_FILE, CACHE)) as connection:
        yield connection


@pytest.mark.parametrize(("account", "folder"), [("work", "INBOX"), ("personal", None)])
def test_each_years_count_is_what_the_dry_run_matches(
    demo_mailbox: DemoMailbox, cache: sqlite3.Connection, account: str, folder: str | None
) -> None:
    """Each year's count is the number of messages archive & delete's dry run matches in it, in
    a folder or a whole account, Gmail's All Mail alone; together, the years hold every message
    with a date."""
    found = years(cache, account, folder=folder, tz=NEW_YORK)
    assert found, "the demo has mail"
    assert [year for year, _ in found] == sorted((year for year, _ in found), reverse=True)
    with closing(open_vault(demo_mailbox.vault_root).open_db()) as vault_db:
        for year, number in found:
            after, before = year_range(year, NEW_YORK).bounds
            plan = plan_archive_delete(
                vault_db, cache, account, folder=folder, after=after, before=before
            )
            assert plan.matched == number, year
        whole = plan_archive_delete(vault_db, cache, account, folder=folder)
    undated = selection_counts(cache, account, [(None, None)], folder=folder)[0] - sum(
        number for _, number in found
    )
    assert whole.matched == sum(number for _, number in found) + undated
    assert undated >= 0


def test_years_of_nothing_are_none(cache: sqlite3.Connection) -> None:
    """A folder the cache doesn't have, or an account it doesn't, has no years."""
    assert years(cache, "work", folder="No such folder", tz=UTC) == []
    assert years(cache, "nobody", tz=UTC) == []


def test_a_wild_date_adds_its_year_alone(tmp_path: Path) -> None:
    """A message dated year 1, and one 9999, as a server's APPEND can date them, each add their
    own year to the list, read in one pass with no year between counted, and each year's count
    is what its range selects (#162)."""
    server = FakeImapServer()
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=datetime(2026, 3, 8, tzinfo=UTC))
    with closing(connect(tmp_path / "cache.db", CACHE)) as cache:
        sync(server, cache)
        rows = [row for (row,) in cache.execute("SELECT id FROM server_messages ORDER BY id")]
        wild = (datetime(1, 1, 1, 12, tzinfo=UTC), datetime(9999, 12, 31, 12, tzinfo=UTC))
        for row, moment in zip(rows[:2], wild, strict=True):
            cache.execute(
                "UPDATE server_messages SET internal_date = ? WHERE id = ?",
                (int(moment.timestamp()), row),
            )
        found = years(cache, ACCOUNT, folder="INBOX", tz=UTC)
        assert found == [(9999, 1), (2026, 1), (1, 1)]
        for year, number in found:
            span = year_range(year, UTC)
            counted = selection_counts(cache, ACCOUNT, [(span.after, span.before)], folder="INBOX")
            assert counted == [number], year


def test_a_new_year_the_clocks_went_back_across_counts_in_the_year_whose_range_holds_it(
    tmp_path: Path,
) -> None:
    """Arizona's clocks went back from war time to standard time at 00:01 on January 1, 1944,
    so from 06:01 to 06:59 UTC the wall clock read December 31, 1943 again, though 1944's range
    had begun: a message then counts in 1944, the year whose range holds it, so each year's
    count is what its range selects (#15's review, 2026-12-12)."""
    phoenix = ZoneInfo("America/Phoenix")
    moments = (
        datetime(1943, 12, 31, 12, tzinfo=UTC),  # The day before, in 1943 on any clock.
        datetime(1944, 1, 1, 6, 30, tzinfo=UTC),  # Between: 23:30 MST on December 31.
        datetime(1944, 6, 1, 12, tzinfo=UTC),
    )
    assert local(int(moments[1].timestamp()), phoenix).year == 1943
    server = FakeImapServer()
    for number, moment in enumerate(moments):
        server.add_message("INBOX", note(number), internal_date=moment)
    with closing(connect(tmp_path / "cache.db", CACHE)) as cache:
        sync(server, cache)
        found = years(cache, ACCOUNT, folder="INBOX", tz=phoenix)
        assert found == [(1944, 2), (1943, 1)]
        for year, number in found:
            span = year_range(year, phoenix)
            counted = selection_counts(cache, ACCOUNT, [(span.after, span.before)], folder="INBOX")
            assert counted == [number], year
