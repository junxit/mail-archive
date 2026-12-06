"""How the TUI words and fits what it shows: senders, subjects, dates, and cells of text.

Every string from mail or a server goes through :func:`one_line` before it is drawn, which runs
it through :func:`~mail_archive.core.text.safe_line` (D20) and turns its tabs into spaces, since
a tab written to a terminal moves the cursor. Widgets then draw it as Rich ``Text`` or as plain
segments, never as markup.

Dates are shown in the local time zone (D18), or the one the app was given, as tests do.
"""

import time
from datetime import datetime, timedelta, timezone, tzinfo

from rich.cells import cell_len, set_cell_size

from mail_archive.core.state import Detail, MessageState, Place
from mail_archive.core.text import safe_line

#: The widest a date in the list gets, as in "Sep 24, 2025".
DATE_WIDTH = 12

#: Below this many columns, the reader takes the list's place, and the sidebar hides until
#: ``\`` shows it (docs/PLAN.md §6.1).
NARROW = 100

#: What the list and the reader show for a missing field.
NO_SENDER = "(no sender)"
NO_SUBJECT = "(no subject)"

#: What a date that can't be shown reads as: one before year 1 or after 9999 in the zone it is
#: shown in, as a Date header can claim, which ``rebuild-index`` takes for a copy's date.
NO_DATE = "--"

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def one_line(text: str | None) -> str:
    """Make a one-line field from mail or a server safe to draw: :func:`safe_line`, with tabs
    as spaces.

    Args:
        text: The field, or None.

    Returns:
        It, safe; empty for None.
    """
    if not text:
        return ""
    return safe_line(text).replace("\t", " ")


def sender(name: str | None, address: str | None) -> str:
    """Name a message's sender for the list: the name, else the address.

    Returns:
        The sender, safe to draw, or :data:`NO_SENDER`.
    """
    return one_line(name).strip() or one_line(address).strip() or NO_SENDER


def mailbox(name: str | None, address: str | None) -> str:
    """Write a sender or a recipient in full, for the reader: ``Name <address>``.

    Returns:
        It, safe to draw; empty when both are missing.
    """
    shown_name, shown_address = one_line(name).strip(), one_line(address).strip()
    if shown_name and shown_address:
        return f"{shown_name} <{shown_address}>"
    return shown_name or shown_address


def subject(text: str | None) -> str:
    """Show a subject, or :data:`NO_SUBJECT`."""
    return one_line(text).strip() or NO_SUBJECT


def count(number: int, noun: str) -> str:
    """Say how many of something there are, such as ``1 message`` or ``2,000 messages``."""
    return f"{number:,} {noun}" if number == 1 else f"{number:,} {noun}s"


def size(number: int) -> str:
    """Say how big something is, in decimal units, as the command line and macOS's Finder do."""
    if number < 1000:
        return "1 byte" if number == 1 else f"{number:,} bytes"
    value = float(number)
    for unit in ("KB", "MB", "GB"):
        value /= 1000
        if value < 999.95:
            return f"{value:,.1f} {unit}"
    return f"{value / 1000:,.1f} TB"


def fit(text: str, width: int) -> str:
    """Fit text to a width in terminal cells: cut with an ellipsis, or padded with spaces.

    Args:
        text: The text, safe to draw.
        width: The cells it may take.

    Returns:
        Text that takes exactly ``width`` cells.
    """
    if width <= 0:
        return ""
    if cell_len(text) > width:
        return set_cell_size(text, width - 1) + "…"
    return set_cell_size(text, width)


def _time(moment: datetime) -> str:
    """Show a time of day, such as ``9:05 AM``."""
    hour = moment.hour % 12 or 12
    return f"{hour}:{moment.minute:02d} {'AM' if moment.hour < 12 else 'PM'}"


def _local(seconds: int, tz: tzinfo | None) -> datetime | None:
    """Turn Unix seconds into a time in a zone, the local one for None.

    A local time carries the offset the zone has at that moment, as ``time.localtime()`` reads
    it: ``astimezone()`` of the time ``fromtimestamp()`` gives would look a day later for a
    fold, past what Python's dates hold on 9999-12-31 (#374).

    Returns:
        The time; None when Python can't show it: for a year before 1 or after 9999 there, and
        in the local zone for 0001-01-01 too, as ``fromtimestamp()`` looks a day earlier.
    """
    try:
        moment = datetime.fromtimestamp(seconds, tz)
        if tz is not None:
            return moment
        local = time.localtime(seconds)
        return moment.replace(tzinfo=timezone(timedelta(seconds=local.tm_gmtoff), local.tm_zone))
    except ValueError, OverflowError, OSError:
        return None


def list_date(seconds: int | None, now: datetime, tz: tzinfo | None) -> str:
    """Show a message's date as the list does: a time today, "Yesterday", a weekday this past
    week, a day this year, or a day with its year.

    Args:
        seconds: The date, in Unix seconds, or None.
        now: The time now, in any zone.
        tz: The zone to show it in; None for the local one.

    Returns:
        The date, at most :data:`DATE_WIDTH` cells; empty for None, and :data:`NO_DATE` for
        one that can't be shown.
    """
    if seconds is None:
        return ""
    moment = _local(seconds, tz)
    if moment is None:
        return NO_DATE
    today = now.astimezone(moment.tzinfo).date()
    day = moment.date()
    if day == today:
        return _time(moment)
    if day == today - timedelta(days=1):
        return "Yesterday"
    if today - timedelta(days=6) <= day < today:
        return _DAYS[day.weekday()]
    if day.year == today.year:
        return f"{_MONTHS[day.month - 1]} {day.day}"
    return f"{_MONTHS[day.month - 1]} {day.day}, {day.year}"


def full_date(seconds: int | None, tz: tzinfo | None) -> str:
    """Show a date in full, for the reader, such as ``Thu, Sep 24, 2026, 11:12 AM``.

    Returns:
        The date; empty for None, and :data:`NO_DATE` for one that can't be shown.
    """
    if seconds is None:
        return ""
    moment = _local(seconds, tz)
    if moment is None:
        return NO_DATE
    weekday = _DAYS[moment.weekday()][:3]
    month = _MONTHS[moment.month - 1]
    return f"{weekday}, {month} {moment.day}, {moment.year}, {_time(moment)}"


def day(seconds: int | None, tz: tzinfo | None) -> str:
    """Show a date without a time, as the vault bin's purge dates are shown, such as
    ``Dec 20, 2026``.

    Args:
        seconds: The date, in Unix seconds, or None.
        tz: The zone to show it in; None for the local one.

    Returns:
        The date; empty for None, and :data:`NO_DATE` for one that can't be shown.
    """
    if seconds is None:
        return ""
    moment = _local(seconds, tz)
    if moment is None:
        return NO_DATE
    return f"{_MONTHS[moment.month - 1]} {moment.day}, {moment.year}"


def as_of(seconds: int | None, now: datetime, tz: tzinfo | None) -> str:
    """Say how old a folder's states are, for the list's header: "as of 9:14 AM" today, else
    "as of Sep 24", or "not synced yet".

    Returns:
        The note.
    """
    if seconds is None:
        return "not synced yet"
    moment = _local(seconds, tz)
    if moment is None:
        return f"as of {NO_DATE}"
    if moment.date() == now.astimezone(moment.tzinfo).date():
        return f"as of {_time(moment)}"
    return f"as of {list_date(seconds, now, tz)}"


def banner(state: MessageState) -> str:
    """Say where a message lives, in D10's words, for the reader's banner.

    Returns:
        The words, without the state's glyph.
    """
    match state.place:
        case Place.SERVER_ONLY:
            words = "On the server · not in your vault"
        case Place.ONLY_COPY:
            words = "Only copy · not on the server any more"
        case _ if state.detail is Detail.SERVER_COPY_IN_TRASH:
            words = "In your vault · server copy in Trash"
        case _ if state.detail is Detail.SERVER_COPY_UNKNOWN:
            words = "In your vault · server copy unknown"
        case _:
            words = "In your vault · on the server too"
    if state.backup:
        words += " · on backup drive"
    return words
