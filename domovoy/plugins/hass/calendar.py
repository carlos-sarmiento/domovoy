from __future__ import annotations

import datetime
from dataclasses import dataclass
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class CalendarEvent:
    """A single calendar event, always with tz-aware datetimes.

    All-day events (date-only in HA or ICS) are converted to midnight in the
    configured timezone.
    """

    summary: str
    start: datetime.datetime  # always tz-aware
    end: datetime.datetime  # always tz-aware
    all_day: bool
    description: str | None = None
    location: str | None = None
    uid: str | None = None


def _date_to_midnight(d: datetime.date, tz: ZoneInfo) -> datetime.datetime:
    """Convert a date to midnight in the given timezone."""
    return datetime.datetime.combine(d, datetime.time.min, tzinfo=tz)
