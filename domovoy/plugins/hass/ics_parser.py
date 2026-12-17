from __future__ import annotations

import datetime
import logging
from typing import Any
from zoneinfo import ZoneInfo

import icalendar
from dateutil import rrule as dateutil_rrule

from domovoy.plugins.hass.calendar import CalendarEvent, _date_to_midnight

_log = logging.getLogger(__name__)


def _ensure_aware(dt: datetime.datetime, tz: ZoneInfo) -> datetime.datetime:
    """Make a datetime tz-aware using the given tz if it is naive."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt


def _to_datetime(value: datetime.datetime | datetime.date, tz: ZoneInfo) -> tuple[datetime.datetime, bool]:
    """Convert a dtstart/dtend value to a tz-aware datetime.

    Returns ``(dt, is_all_day)``.
    """
    if isinstance(value, datetime.datetime):
        return _ensure_aware(value, tz), False
    # date-only → all-day
    return _date_to_midnight(value, tz), True


def parse_ics(
    content: bytes | str,
    *,
    start: datetime.datetime,
    end: datetime.datetime,
    config_tz: ZoneInfo,
) -> list[CalendarEvent]:
    """Parse ICS content and return events whose start falls within ``[start, end)``.

    Handles:
    - Normal single-occurrence events.
    - All-day events (``dtstart`` is a ``datetime.date``) — converted to midnight in *config_tz*.
    - Recurring events via RRULE — expanded and filtered to the window.
    - Malformed events are logged and skipped; a bad event never aborts the whole parse.

    Args:
        content: Raw ICS bytes or string.
        start: Window start (tz-aware).
        end: Window end (tz-aware, exclusive).
        config_tz: Timezone used to localise all-day events and naive datetimes.

    Returns:
        List of :class:`CalendarEvent` objects in no guaranteed order.

    """
    if isinstance(content, str):
        content = content.encode()

    try:
        cal = icalendar.Calendar.from_ical(content)
    except Exception:
        _log.exception("Failed to parse ICS content")
        return []

    events: list[CalendarEvent] = []

    for component in cal.walk():
        if component.name != "VEVENT":
            continue

        try:
            _parse_vevent(component, start=start, end=end, config_tz=config_tz, events=events)
        except Exception:
            summary = component.get("SUMMARY", "<no summary>")
            _log.warning("Skipping malformed VEVENT (summary=%r): %s", summary, "", exc_info=True)

    return events


def _parse_vevent(
    vevent: icalendar.Component,
    *,
    start: datetime.datetime,
    end: datetime.datetime,
    config_tz: ZoneInfo,
    events: list[CalendarEvent],
) -> None:
    """Parse a single VEVENT component and append matching occurrences to *events*."""
    dtstart_raw = vevent.get("DTSTART")
    if dtstart_raw is None:
        return

    dtstart_value: Any = dtstart_raw.dt  # type: ignore[union-attr]
    dtstart_dt, all_day = _to_datetime(dtstart_value, config_tz)

    dtend_dt: datetime.datetime
    dtend_raw = vevent.get("DTEND")
    if dtend_raw is not None:
        dtend_dt, _ = _to_datetime(dtend_raw.dt, config_tz)  # type: ignore[union-attr]
    elif vevent.get("DURATION") is not None:
        duration_prop: Any = vevent["DURATION"]
        duration: datetime.timedelta = duration_prop.dt
        dtend_dt = dtstart_dt + duration
    else:
        # Default: zero-duration (or 1-day for all-day)
        dtend_dt = dtstart_dt + datetime.timedelta(days=1) if all_day else dtstart_dt

    # Common fields
    summary = str(vevent.get("SUMMARY", ""))
    description_raw = vevent.get("DESCRIPTION")
    description = str(description_raw) if description_raw is not None else None
    location_raw = vevent.get("LOCATION")
    location = str(location_raw) if location_raw is not None else None
    uid_raw = vevent.get("UID")
    uid = str(uid_raw) if uid_raw is not None else None

    rrule_prop = vevent.get("RRULE")
    if rrule_prop is not None:
        # Expand recurring events within the window.
        rrule_str = rrule_prop.to_ical().decode()

        # rrulestr needs a naive dtstart to avoid TZ-mismatch issues; we
        # re-apply the tz when comparing against the window.
        dtstart_naive = dtstart_dt.replace(tzinfo=None)
        event_duration = dtend_dt - dtstart_dt

        try:
            rule = dateutil_rrule.rrulestr(f"RRULE:{rrule_str}", dtstart=dtstart_naive)
        except Exception:
            _log.warning("Could not parse RRULE %r for event %r; treating as non-recurring", rrule_str, summary)
            # Fall through to single-occurrence handling below.
        else:
            # Convert the window bounds to naive for comparison.
            window_start_naive = start.astimezone(config_tz).replace(tzinfo=None)
            window_end_naive = end.astimezone(config_tz).replace(tzinfo=None)

            for occurrence_naive in rule.between(window_start_naive, window_end_naive, inc=True):
                occurrence_start = occurrence_naive.replace(tzinfo=config_tz)
                if occurrence_start >= end:
                    continue
                occurrence_end = occurrence_start + event_duration
                events.append(
                    CalendarEvent(
                        summary=summary,
                        start=occurrence_start,
                        end=occurrence_end,
                        all_day=all_day,
                        description=description,
                        location=location,
                        uid=uid,
                    ),
                )
            return

    # Single-occurrence: include if start is within [window_start, window_end).
    if start <= dtstart_dt < end:
        events.append(
            CalendarEvent(
                summary=summary,
                start=dtstart_dt,
                end=dtend_dt,
                all_day=all_day,
                description=description,
                location=location,
                uid=uid,
            ),
        )
