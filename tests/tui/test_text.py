"""How the TUI words and fits what it shows (#7): dates, senders, the state banner, and text
from mail made safe to draw (D20)."""

from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from rich.cells import cell_len

from mail_archive.core.state import Detail, MessageState, Place
from mail_archive.tui.text import (
    DATE_WIDTH,
    NO_DATE,
    NO_SENDER,
    NO_SUBJECT,
    as_of,
    banner,
    fit,
    full_date,
    list_date,
    mailbox,
    one_line,
    sender,
    subject,
)

NOW = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)  # A Thursday.


def at(**delta: float) -> int:
    """Unix seconds some time before NOW."""
    return int((NOW - timedelta(**delta)).timestamp())


@pytest.mark.parametrize(
    ("seconds", "shown"),
    [
        (at(hours=2), "10:00 AM"),
        (at(hours=11, minutes=55), "12:05 AM"),
        (int(NOW.timestamp()) + 3600, "1:00 PM"),
        (at(days=1), "Yesterday"),
        (at(days=2), "Tuesday"),
        (at(days=6), "Friday"),
        (at(days=7), "Sep 24"),
        (at(days=300), "Dec 5, 2025"),
        (None, ""),
    ],
)
def test_list_dates_read_as_a_mail_client_shows_them(seconds: int | None, shown: str) -> None:
    """A time today, "Yesterday", a weekday this past week, then the day, with its year when
    it isn't this one; never wider than the column."""
    assert list_date(seconds, NOW, UTC) == shown
    assert len(shown) <= DATE_WIDTH


def test_dates_are_shown_in_the_zone_given() -> None:
    """The same moment is another day in another zone (D18: the local zone by default)."""
    moment = int(datetime(2026, 9, 30, 23, 30, tzinfo=UTC).timestamp())
    assert list_date(moment, NOW, UTC) == "Yesterday"
    assert list_date(moment, NOW, timezone(timedelta(hours=2))) == "1:30 AM"
    assert full_date(moment, UTC) == "Wed, Sep 30, 2026, 11:30 PM"


@pytest.mark.parametrize(
    ("seconds", "tz"),
    [
        (10**12, UTC),  # Year 33658.
        (-(10**12), UTC),  # Before year 1.
        (10**20, UTC),  # Past the platform's time_t.
        (int(datetime(9999, 12, 31, 23, 0, tzinfo=UTC).timestamp()), timezone(timedelta(hours=2))),
        (10**12, None),  # In the local zone.
    ],
)
def test_a_date_python_cant_show_reads_as_dashes(seconds: int, tz: timezone | None) -> None:
    """A date out of Python's range, as a far-future Date header can claim, never raises: the
    list, the reader and the header show NO_DATE (#86's known limit)."""
    assert list_date(seconds, NOW, tz) == NO_DATE
    assert full_date(seconds, tz) == NO_DATE
    assert as_of(seconds, NOW, tz) == f"as of {NO_DATE}"
    assert len(NO_DATE) <= DATE_WIDTH


def test_a_moment_the_local_zone_dates_9999_12_31_shows_that_day(local_zone: str) -> None:
    """In the local zone, as the app runs, a moment the zone dates 9999-12-31 shows that day in
    the list, the reader and the header, west of UTC and east, up to the day's last second,
    which west of UTC is in year 10000 at UTC (#374). It used to read as NO_DATE, as does one
    past that day there still."""
    midnight = int(datetime(9999, 12, 31, tzinfo=ZoneInfo(local_zone)).timestamp())
    for seconds, time in ((midnight, "12:00 AM"), (midnight + 86399, "11:59 PM")):
        assert list_date(seconds, NOW, None) == "Dec 31, 9999"
        assert full_date(seconds, None) == f"Fri, Dec 31, 9999, {time}"
        assert as_of(seconds, NOW, None) == "as of Dec 31, 9999"
    assert len("Dec 31, 9999") <= DATE_WIDTH
    past = midnight + 86400
    assert list_date(past, NOW, None) == NO_DATE
    assert full_date(past, None) == NO_DATE
    assert as_of(past, NOW, None) == f"as of {NO_DATE}"


def test_as_of_says_how_old_the_states_are() -> None:
    """Today's time, else the day; and a folder never synced says so."""
    assert as_of(at(hours=3), NOW, UTC) == "as of 9:00 AM"
    assert as_of(at(days=3), NOW, UTC) == "as of Monday"
    assert as_of(None, NOW, UTC) == "not synced yet"


@pytest.mark.parametrize(
    ("state", "words"),
    [
        (MessageState(Place.SERVER_ONLY), "On the server · not in your vault"),
        (MessageState(Place.IN_VAULT), "In your vault · on the server too"),
        (
            MessageState(Place.IN_VAULT, Detail.SERVER_COPY_IN_TRASH),
            "In your vault · server copy in Trash",
        ),
        (
            MessageState(Place.IN_VAULT, Detail.SERVER_COPY_UNKNOWN, backup=True),
            "In your vault · server copy unknown · on backup drive",
        ),
        (MessageState(Place.ONLY_COPY), "Only copy · not on the server any more"),
    ],
)
def test_the_banner_says_where_a_message_lives_in_d10s_words(
    state: MessageState, words: str
) -> None:
    """Each state, and each detail of "in your vault", in the words D10 gives them."""
    assert banner(state) == words


def test_text_from_mail_is_made_safe_on_one_line() -> None:
    """Controls, bidirectional controls and line breaks go, and a tab becomes a space, since a
    tab written to a terminal moves its cursor (D20)."""
    hostile = "Re:" + chr(0x1B) + "[2J\tQ3" + chr(0x202E) + "\r\nreport" + chr(0x9B)
    assert one_line(hostile) == "Re:[2J Q3 report"
    assert one_line(None) == ""


def test_senders_and_subjects_fall_back_when_missing() -> None:
    """The name, else the address, else a placeholder; a recipient in full."""
    assert sender("Ines Moreau", "ines@example.com") == "Ines Moreau"
    assert sender(" ", "ines@example.com") == "ines@example.com"
    assert sender(None, None) == NO_SENDER
    assert subject("  ") == NO_SUBJECT
    assert mailbox("Ines", "ines@example.com") == "Ines <ines@example.com>"
    assert mailbox(None, "ines@example.com") == "ines@example.com"
    assert mailbox(None, None) == ""


@pytest.mark.parametrize("width", [0, 1, 5, 12, 40])
def test_fit_cuts_with_an_ellipsis_or_pads_to_the_cells_given(width: int) -> None:
    """Text takes exactly the cells it is given, wide characters counted as two."""
    for text in ("Lunch on Friday?", "会議の議題について", "Café ☁"):
        fitted = fit(text, width)
        assert cell_len(fitted) == width
        if width and cell_len(text) > width:
            assert fitted.rstrip().endswith("…")
