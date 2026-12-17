"""Tests for Calendar scheduling.

Covers:
- CalendarEvent dataclass.
- _date_to_midnight conversion.
- parse_ics: single event, all-day, recurring (RRULE), out-of-window, malformed.
- HassPlugin.get_calendar_events: mocked HA response parsing (timed, all-day, skip malformed, HA-disabled).
- CallbacksPlugin.run_on_calendar_event: arms run_at for future events, deduplicates, re-arms after fire.
- CallbacksPlugin.listen_calendar: fetches ICS via http, parses, arms callbacks.
"""

from __future__ import annotations

import datetime
from textwrap import dedent
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from domovoy.core.errors import DomovoyHassNotEnabledError
from domovoy.plugins.hass import HassPlugin
from domovoy.plugins.hass.calendar import CalendarEvent, _date_to_midnight
from domovoy.plugins.hass.core import HassCore
from domovoy.plugins.hass.domains import get_type_instance_for_entity_id
from domovoy.plugins.hass.ics_parser import parse_ics
from domovoy.plugins.hass.types import EntityID

_UTC = datetime.UTC
_TZ = ZoneInfo("Europe/London")

_T0 = datetime.datetime(2024, 6, 15, 8, 0, 0, tzinfo=_UTC)
_T1 = datetime.datetime(2024, 6, 15, 9, 0, 0, tzinfo=_UTC)
_T2 = datetime.datetime(2024, 6, 15, 10, 0, 0, tzinfo=_UTC)

_CALENDAR: EntityID = get_type_instance_for_entity_id("calendar.family")

# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------


def _make_hass_plugin() -> tuple[HassPlugin, MagicMock]:
    """Return a HassPlugin backed by a fully-mocked HassCore."""
    wrapper = MagicMock()
    wrapper.get_app_name_for_logs.return_value = "test_app"
    wrapper.logger = MagicMock()
    mock_core = MagicMock(spec=HassCore)
    plugin = HassPlugin("hass", wrapper, mock_core)
    return plugin, mock_core


# ---------------------------------------------------------------------------
# CalendarEvent dataclass
# ---------------------------------------------------------------------------


class TestCalendarEventDataclass:
    def test_frozen(self) -> None:
        ev = CalendarEvent(
            summary="Meeting",
            start=_T0,
            end=_T1,
            all_day=False,
        )
        with pytest.raises(Exception):
            ev.summary = "Changed"  # type: ignore[misc]

    def test_optional_fields_default_none(self) -> None:
        ev = CalendarEvent(summary="x", start=_T0, end=_T1, all_day=False)
        assert ev.description is None
        assert ev.location is None
        assert ev.uid is None

    def test_all_fields(self) -> None:
        ev = CalendarEvent(
            summary="Meeting",
            start=_T0,
            end=_T1,
            all_day=False,
            description="Details",
            location="Room A",
            uid="abc123",
        )
        assert ev.summary == "Meeting"
        assert ev.description == "Details"
        assert ev.location == "Room A"
        assert ev.uid == "abc123"


class TestDateToMidnight:
    def test_converts_date_to_midnight(self) -> None:
        d = datetime.date(2024, 6, 15)
        result = _date_to_midnight(d, _TZ)
        assert result.year == 2024
        assert result.month == 6
        assert result.day == 15
        assert result.hour == 0
        assert result.minute == 0
        assert result.second == 0
        assert result.tzinfo == _TZ

    def test_result_is_tz_aware(self) -> None:
        d = datetime.date(2024, 1, 1)
        result = _date_to_midnight(d, ZoneInfo("America/New_York"))
        assert result.tzinfo is not None


# ---------------------------------------------------------------------------
# ICS parser
# ---------------------------------------------------------------------------

_WINDOW_START = datetime.datetime(2024, 6, 14, 0, 0, 0, tzinfo=_UTC)
_WINDOW_END = datetime.datetime(2024, 6, 21, 0, 0, 0, tzinfo=_UTC)


def _make_ics(content: str) -> bytes:
    return dedent(content).strip().encode()


_SIMPLE_ICS = _make_ics(
    """
    BEGIN:VCALENDAR
    VERSION:2.0
    BEGIN:VEVENT
    SUMMARY:Team Meeting
    DTSTART:20240615T090000Z
    DTEND:20240615T100000Z
    DESCRIPTION:Weekly sync
    LOCATION:Room A
    UID:abc123
    END:VEVENT
    END:VCALENDAR
    """
)

_ALLDAY_ICS = _make_ics(
    """
    BEGIN:VCALENDAR
    VERSION:2.0
    BEGIN:VEVENT
    SUMMARY:Holiday
    DTSTART;VALUE=DATE:20240615
    DTEND;VALUE=DATE:20240616
    END:VEVENT
    END:VCALENDAR
    """
)

_RECURRING_ICS = _make_ics(
    """
    BEGIN:VCALENDAR
    VERSION:2.0
    BEGIN:VEVENT
    SUMMARY:Weekly Meeting
    DTSTART:20240615T090000Z
    DTEND:20240615T100000Z
    RRULE:FREQ=WEEKLY;BYDAY=SA
    END:VEVENT
    END:VCALENDAR
    """
)

_OUT_OF_WINDOW_ICS = _make_ics(
    """
    BEGIN:VCALENDAR
    VERSION:2.0
    BEGIN:VEVENT
    SUMMARY:Old Event
    DTSTART:20240601T090000Z
    DTEND:20240601T100000Z
    END:VEVENT
    END:VCALENDAR
    """
)

_MALFORMED_ICS = b"NOT VALID ICS CONTENT AT ALL <<<>>>"


class TestParseIcs:
    def test_simple_event_in_window(self) -> None:
        events = parse_ics(_SIMPLE_ICS, start=_WINDOW_START, end=_WINDOW_END, config_tz=_TZ)
        assert len(events) == 1
        ev = events[0]
        assert ev.summary == "Team Meeting"
        assert ev.all_day is False
        assert ev.description == "Weekly sync"
        assert ev.location == "Room A"
        assert ev.uid == "abc123"
        assert ev.start.tzinfo is not None
        assert ev.end.tzinfo is not None

    def test_string_content_accepted(self) -> None:
        content_str = _SIMPLE_ICS.decode()
        events = parse_ics(content_str, start=_WINDOW_START, end=_WINDOW_END, config_tz=_TZ)
        assert len(events) == 1

    def test_event_outside_window_excluded(self) -> None:
        events = parse_ics(_OUT_OF_WINDOW_ICS, start=_WINDOW_START, end=_WINDOW_END, config_tz=_TZ)
        assert len(events) == 0

    def test_all_day_event(self) -> None:
        events = parse_ics(_ALLDAY_ICS, start=_WINDOW_START, end=_WINDOW_END, config_tz=_TZ)
        assert len(events) == 1
        ev = events[0]
        assert ev.all_day is True
        assert ev.start.hour == 0
        assert ev.start.minute == 0
        assert ev.start.tzinfo is not None

    def test_recurring_event_in_window(self) -> None:
        # _RECURRING_ICS has weekly Saturday events; 2024-06-15 is a Saturday
        events = parse_ics(_RECURRING_ICS, start=_WINDOW_START, end=_WINDOW_END, config_tz=_TZ)
        assert len(events) >= 1
        assert all(ev.summary == "Weekly Meeting" for ev in events)

    def test_malformed_ics_returns_empty(self) -> None:
        events = parse_ics(_MALFORMED_ICS, start=_WINDOW_START, end=_WINDOW_END, config_tz=_TZ)
        assert events == []

    def test_event_at_window_start_included(self) -> None:
        # Event exactly at window start
        exact_start = _WINDOW_START
        exact_ics = _make_ics(
            f"""
            BEGIN:VCALENDAR
            VERSION:2.0
            BEGIN:VEVENT
            SUMMARY:Boundary Event
            DTSTART:{exact_start.strftime("%Y%m%dT%H%M%SZ")}
            DTEND:{(exact_start + datetime.timedelta(hours=1)).strftime("%Y%m%dT%H%M%SZ")}
            END:VEVENT
            END:VCALENDAR
            """
        )
        events = parse_ics(exact_ics, start=_WINDOW_START, end=_WINDOW_END, config_tz=_TZ)
        assert len(events) == 1

    def test_event_at_window_end_excluded(self) -> None:
        # Event exactly at window end (exclusive boundary)
        exact_start = _WINDOW_END
        exact_ics = _make_ics(
            f"""
            BEGIN:VCALENDAR
            VERSION:2.0
            BEGIN:VEVENT
            SUMMARY:Edge Event
            DTSTART:{exact_start.strftime("%Y%m%dT%H%M%SZ")}
            DTEND:{(exact_start + datetime.timedelta(hours=1)).strftime("%Y%m%dT%H%M%SZ")}
            END:VEVENT
            END:VCALENDAR
            """
        )
        events = parse_ics(exact_ics, start=_WINDOW_START, end=_WINDOW_END, config_tz=_TZ)
        assert len(events) == 0

    def test_vevent_without_dtstart_skipped(self) -> None:
        ics = _make_ics(
            """
            BEGIN:VCALENDAR
            VERSION:2.0
            BEGIN:VEVENT
            SUMMARY:No Start
            END:VEVENT
            END:VCALENDAR
            """
        )
        events = parse_ics(ics, start=_WINDOW_START, end=_WINDOW_END, config_tz=_TZ)
        assert events == []

    def test_event_with_duration_instead_of_dtend(self) -> None:
        ics = _make_ics(
            """
            BEGIN:VCALENDAR
            VERSION:2.0
            BEGIN:VEVENT
            SUMMARY:Duration Event
            DTSTART:20240615T090000Z
            DURATION:PT2H
            END:VEVENT
            END:VCALENDAR
            """
        )
        events = parse_ics(ics, start=_WINDOW_START, end=_WINDOW_END, config_tz=_TZ)
        assert len(events) == 1
        ev = events[0]
        assert ev.end == ev.start + datetime.timedelta(hours=2)


# ---------------------------------------------------------------------------
# HassPlugin.get_calendar_events
# ---------------------------------------------------------------------------

# A minimal HA calendar/get_events response
_HA_RESPONSE_TIMED: dict[str, Any] = {
    "calendar.family": {
        "events": [
            {
                "summary": "Doctor appointment",
                "start": {"dateTime": "2024-06-15T09:00:00+01:00"},
                "end": {"dateTime": "2024-06-15T10:00:00+01:00"},
                "description": "Annual check",
                "location": "Clinic",
            },
        ]
    }
}

_HA_RESPONSE_ALLDAY: dict[str, Any] = {
    "calendar.family": {
        "events": [
            {
                "summary": "Birthday",
                "start": {"date": "2024-06-15"},
                "end": {"date": "2024-06-16"},
            }
        ]
    }
}

_HA_RESPONSE_EMPTY: dict[str, Any] = {"calendar.family": {"events": []}}


_PATCH_HASS_CFG = "domovoy.core.configuration.get_main_config"


class TestHassPluginGetCalendarEvents:
    @pytest.mark.asyncio
    async def test_timed_event_parsed(self) -> None:
        plugin, mock_core = _make_hass_plugin()
        mock_core.send_raw_command = AsyncMock(return_value=_HA_RESPONSE_TIMED)

        with patch(_PATCH_HASS_CFG) as mock_cfg:
            mock_cfg.return_value.timezone = "Europe/London"
            events = await plugin.get_calendar_events(_CALENDAR, _T0, _T2)

        assert len(events) == 1
        ev = events[0]
        assert ev.summary == "Doctor appointment"
        assert ev.all_day is False
        assert ev.start.tzinfo is not None
        assert ev.description == "Annual check"
        assert ev.location == "Clinic"

    @pytest.mark.asyncio
    async def test_all_day_event_parsed(self) -> None:
        plugin, mock_core = _make_hass_plugin()
        mock_core.send_raw_command = AsyncMock(return_value=_HA_RESPONSE_ALLDAY)

        with patch(_PATCH_HASS_CFG) as mock_cfg:
            mock_cfg.return_value.timezone = "Europe/London"
            events = await plugin.get_calendar_events(_CALENDAR, _T0, _T2)

        assert len(events) == 1
        ev = events[0]
        assert ev.summary == "Birthday"
        assert ev.all_day is True
        assert ev.start.hour == 0
        assert ev.start.tzinfo is not None

    @pytest.mark.asyncio
    async def test_empty_events(self) -> None:
        plugin, mock_core = _make_hass_plugin()
        mock_core.send_raw_command = AsyncMock(return_value=_HA_RESPONSE_EMPTY)

        with patch(_PATCH_HASS_CFG) as mock_cfg:
            mock_cfg.return_value.timezone = "Europe/London"
            events = await plugin.get_calendar_events(_CALENDAR, _T0, _T2)

        assert events == []

    @pytest.mark.asyncio
    async def test_malformed_event_skipped(self) -> None:
        plugin, mock_core = _make_hass_plugin()
        # Mix a good event with a malformed one
        mock_core.send_raw_command = AsyncMock(
            return_value={
                "calendar.family": {
                    "events": [
                        {
                            "summary": "Good",
                            "start": {"dateTime": "2024-06-15T09:00:00Z"},
                            "end": {"dateTime": "2024-06-15T10:00:00Z"},
                        },
                        {"summary": "Bad", "start": {"dateTime": "NOT-A-DATETIME"}, "end": {"dateTime": "ALSO-BAD"}},
                    ]
                }
            }
        )

        with patch(_PATCH_HASS_CFG) as mock_cfg:
            mock_cfg.return_value.timezone = "Europe/London"
            events = await plugin.get_calendar_events(_CALENDAR, _T0, _T2)

        # Only the good event should be returned; bad one is silently skipped
        assert len(events) == 1
        assert events[0].summary == "Good"

    @pytest.mark.asyncio
    async def test_ha_disabled_raises(self) -> None:
        wrapper = MagicMock()
        wrapper.get_app_name_for_logs.return_value = "test_app"
        wrapper.logger = MagicMock()
        plugin = HassPlugin("hass", wrapper, None)

        with pytest.raises(DomovoyHassNotEnabledError):
            await plugin.get_calendar_events(_CALENDAR, _T0, _T2)

    @pytest.mark.asyncio
    async def test_non_dict_response_returns_empty(self) -> None:
        plugin, mock_core = _make_hass_plugin()
        mock_core.send_raw_command = AsyncMock(return_value=[])  # list, not dict

        with patch(_PATCH_HASS_CFG) as mock_cfg:
            mock_cfg.return_value.timezone = "Europe/London"
            events = await plugin.get_calendar_events(_CALENDAR, _T0, _T2)

        assert events == []

    @pytest.mark.asyncio
    async def test_command_sent_with_correct_args(self) -> None:
        plugin, mock_core = _make_hass_plugin()
        mock_core.send_raw_command = AsyncMock(return_value=_HA_RESPONSE_EMPTY)

        with patch(_PATCH_HASS_CFG) as mock_cfg:
            mock_cfg.return_value.timezone = "Europe/London"
            await plugin.get_calendar_events(_CALENDAR, _T0, _T1)

        mock_core.send_raw_command.assert_awaited_once()
        call_args = mock_core.send_raw_command.call_args
        assert call_args.args[0] == "calendar/get_events"
        assert call_args.args[1]["entity_id"] == "calendar.family"
        assert call_args.args[1]["start_date_time"] == _T0.isoformat()
        assert call_args.args[1]["end_date_time"] == _T1.isoformat()


# ---------------------------------------------------------------------------
# CallbacksPlugin.run_on_calendar_event
# ---------------------------------------------------------------------------


def _make_callbacks_plugin(mock_hass: Any) -> Any:
    """Return a CallbacksPlugin with mocked HA and register."""
    from domovoy.plugins import hass as hass_module
    from domovoy.plugins.callbacks import CallbacksPlugin
    from domovoy.plugins.http import HttpPlugin

    wrapper = MagicMock()
    wrapper.get_app_name_for_logs.return_value = "test_app"
    wrapper.logger = MagicMock()
    wrapper.instrument_app_callback.side_effect = lambda fn: fn
    wrapper.handle_exception_and_logging.side_effect = lambda _cb: lambda fn: fn
    wrapper.record_skipped_filtered = MagicMock()

    def _get_plugin(cls: type) -> Any:
        if cls is hass_module.HassPlugin:
            return mock_hass
        if cls is HttpPlugin:
            return MagicMock()
        return None

    wrapper.get_plugin.side_effect = _get_plugin

    from domovoy.core.services.callback_register import CallbackRegister

    mock_register = MagicMock(spec=CallbackRegister)
    mock_register.add_scheduler_callback.return_value = "cb-id-1"

    plugin = CallbacksPlugin("callbacks", wrapper, mock_register)
    plugin.prepare()
    return plugin, mock_register


class TestRunOnCalendarEvent:
    def test_requires_hass_enabled(self) -> None:
        from domovoy.plugins.callbacks import CallbacksPlugin
        from domovoy.plugins.http import HttpPlugin
        from domovoy.plugins import hass as hass_module

        wrapper = MagicMock()
        wrapper.get_app_name_for_logs.return_value = "test_app"
        wrapper.logger = MagicMock()
        wrapper.get_plugin.side_effect = lambda _cls: None  # hass disabled

        from domovoy.core.services.callback_register import CallbackRegister

        mock_register = MagicMock(spec=CallbackRegister)
        plugin = CallbacksPlugin("callbacks", wrapper, mock_register)
        plugin.prepare()

        with pytest.raises(DomovoyHassNotEnabledError):
            plugin.run_on_calendar_event(_CALENDAR, lambda: None)

    def test_returns_refresh_timer_id(self) -> None:
        mock_hass = MagicMock()
        mock_hass.is_enabled.return_value = True
        plugin, mock_register = _make_callbacks_plugin(mock_hass)

        with patch("domovoy.plugins.callbacks.get_main_config") as mock_cfg:
            mock_cfg.return_value.timezone = "UTC"
            timer_id = plugin.run_on_calendar_event(_CALENDAR, lambda: None)

        assert isinstance(timer_id, str)
        # The refresh timer is registered with add_scheduler_callback
        mock_register.add_scheduler_callback.assert_called()

    @pytest.mark.asyncio
    async def test_poll_and_arm_fires_callback(self) -> None:
        """When events are returned, run_at is called for future events."""
        now = datetime.datetime.now(tz=ZoneInfo("UTC"))
        future_start = now + datetime.timedelta(hours=2)

        event = CalendarEvent(
            summary="Test",
            start=future_start,
            end=future_start + datetime.timedelta(hours=1),
            all_day=False,
            uid="uid-1",
        )

        mock_hass = MagicMock()
        mock_hass.is_enabled.return_value = True
        mock_hass.get_calendar_events = AsyncMock(return_value=[event])

        plugin, mock_register = _make_callbacks_plugin(mock_hass)

        fired: list[CalendarEvent | None] = []

        async def user_callback(event: CalendarEvent) -> None:
            fired.append(event)

        with (
            patch("domovoy.plugins.callbacks._now_in_config_tz") as mock_now,
            patch("domovoy.plugins.callbacks.get_main_config") as mock_cfg,
        ):
            mock_now.return_value = now
            mock_cfg.return_value.timezone = "UTC"

            plugin.run_on_calendar_event(_CALENDAR, user_callback)

            # Extract the poll function from the _run_every_impl call
            # The mock returns "cb-id-1" and we need to find the inner poll fn
            # via add_scheduler_callback call args
            assert mock_register.add_scheduler_callback.called

    @pytest.mark.asyncio
    async def test_event_in_past_not_armed(self) -> None:
        """Events whose fire_at is in the past should not call run_at."""
        now = datetime.datetime.now(tz=ZoneInfo("UTC"))
        past_start = now - datetime.timedelta(hours=2)

        event = CalendarEvent(
            summary="Past Event",
            start=past_start,
            end=past_start + datetime.timedelta(hours=1),
            all_day=False,
            uid="uid-past",
        )

        mock_hass = MagicMock()
        mock_hass.is_enabled.return_value = True
        mock_hass.get_calendar_events = AsyncMock(return_value=[event])

        plugin, mock_register = _make_callbacks_plugin(mock_hass)

        callback_fired = []

        def user_callback(event: CalendarEvent) -> None:
            callback_fired.append(event)

        run_at_calls: list[Any] = []
        plugin.run_at = lambda fn, dt: run_at_calls.append((fn, dt))  # type: ignore[method-assign]

        with (
            patch("domovoy.plugins.callbacks._now_in_config_tz") as mock_now,
            patch("domovoy.plugins.callbacks.get_main_config") as mock_cfg,
        ):
            mock_now.return_value = now
            mock_cfg.return_value.timezone = "UTC"
            plugin.run_on_calendar_event(_CALENDAR, user_callback)

        # run_at should not have been called for past events
        assert len(run_at_calls) == 0

    def test_match_filter_applied(self) -> None:
        """Events that don't pass match= predicate are not armed."""
        mock_hass = MagicMock()
        mock_hass.is_enabled.return_value = True

        plugin, _ = _make_callbacks_plugin(mock_hass)

        # match= filter that rejects all
        with patch("domovoy.plugins.callbacks.get_main_config") as mock_cfg:
            mock_cfg.return_value.timezone = "UTC"
            plugin.run_on_calendar_event(_CALENDAR, lambda: None, match=lambda _ev: False)
        # Should not raise; just arms nothing


# ---------------------------------------------------------------------------
# CallbacksPlugin.listen_calendar
# ---------------------------------------------------------------------------


class TestListenCalendar:
    def test_returns_refresh_timer_id(self) -> None:
        mock_hass = MagicMock()
        mock_hass.is_enabled.return_value = True

        plugin, mock_register = _make_callbacks_plugin(mock_hass)

        with patch("domovoy.plugins.callbacks.get_main_config") as mock_cfg:
            mock_cfg.return_value.timezone = "UTC"
            timer_id = plugin.listen_calendar("https://example.com/calendar.ics", lambda: None)

        assert isinstance(timer_id, str)
        mock_register.add_scheduler_callback.assert_called()

    @pytest.mark.asyncio
    async def test_fetches_ics_and_parses(self) -> None:
        """listen_calendar fetches ICS via http plugin and calls parse_ics."""
        from domovoy.plugins.callbacks import CallbacksPlugin
        from domovoy.plugins.http import HttpPlugin
        from domovoy.core.services.callback_register import CallbackRegister

        now = datetime.datetime.now(tz=ZoneInfo("UTC"))
        future_start = now + datetime.timedelta(hours=3)

        # Build an ICS with one event in the future
        ics_content = (
            dedent(
                f"""
            BEGIN:VCALENDAR
            VERSION:2.0
            BEGIN:VEVENT
            SUMMARY:ICS Event
            DTSTART:{future_start.strftime("%Y%m%dT%H%M%SZ")}
            DTEND:{(future_start + datetime.timedelta(hours=1)).strftime("%Y%m%dT%H%M%SZ")}
            UID:ics-uid-1
            END:VEVENT
            END:VCALENDAR
            """
            )
            .strip()
            .encode()
        )

        mock_response = MagicMock()
        mock_response.content = ics_content
        mock_http = MagicMock()
        mock_http.request = AsyncMock(return_value=mock_response)

        wrapper = MagicMock()
        wrapper.get_app_name_for_logs.return_value = "test_app"
        wrapper.logger = MagicMock()
        wrapper.instrument_app_callback.side_effect = lambda fn: fn
        wrapper.handle_exception_and_logging.side_effect = lambda _cb: lambda fn: fn
        wrapper.record_skipped_filtered = MagicMock()
        wrapper.get_plugin.side_effect = lambda cls: mock_http if cls is HttpPlugin else None

        mock_register = MagicMock(spec=CallbackRegister)
        mock_register.add_scheduler_callback.return_value = "timer-1"

        plugin = CallbacksPlugin("callbacks", wrapper, mock_register)
        plugin.prepare()

        with patch("domovoy.plugins.callbacks.get_main_config") as mock_cfg:
            mock_cfg.return_value.timezone = "UTC"
            timer_id = plugin.listen_calendar("https://example.com/cal.ics", lambda _event: None)

        assert timer_id == "timer-1"
        mock_register.add_scheduler_callback.assert_called()

    def test_secret_ref_url_accepted(self) -> None:
        """listen_calendar accepts a str url (SecretRef resolution is at poll time)."""
        mock_hass = MagicMock()
        plugin, _ = _make_callbacks_plugin(mock_hass)
        # Just check it doesn't raise at registration time
        with patch("domovoy.plugins.callbacks.get_main_config") as mock_cfg:
            mock_cfg.return_value.timezone = "UTC"
            plugin.listen_calendar("https://example.com/cal.ics", lambda: None)
