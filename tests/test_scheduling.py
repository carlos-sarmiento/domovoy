"""Regression tests for scheduling / DST / timezone fixes.

Covers scheduling in
``domovoy/plugins/callbacks/__init__.py`` and ``domovoy/plugins/time/__init__.py``.
"""

from __future__ import annotations

import asyncio
import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from domovoy.applications.types import Interval
from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.services.callback_register import CallbackRegister
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.plugins.callbacks import CallbacksPlugin

_NY = "America/New_York"


class _FakeConfig:
    """Stand-in for MainConfig exposing just what the scheduling paths read."""

    def __init__(self, timezone: str) -> None:
        self.timezone = timezone

    def get_timezone(self):  # mirrors MainConfig.get_timezone
        import pytz  # noqa: PLC0415

        return pytz.timezone(self.timezone)

    def get_astral_location(self):
        return None


def _patch_config(timezone: str):
    """Patch get_main_config in every module the scheduling paths import it from."""
    cfg = _FakeConfig(timezone)
    patchers = [
        patch("domovoy.plugins.callbacks.get_main_config", return_value=cfg),
        patch("domovoy.plugins.time.get_main_config", return_value=cfg),
        patch("domovoy.core.utils.get_main_config", return_value=cfg),
        patch("domovoy.core.services.callback_register.get_main_config", return_value=cfg),
        patch("domovoy.core.app_infra.get_main_config", return_value=cfg),
    ]
    return patchers


def _make_register(timezone: str) -> CallbackRegister:
    resources = DomovoyServiceResources(
        start_dependent_apps_callback=AsyncMock(),
        stop_dependent_apps_callback=AsyncMock(),
        get_all_apps_by_name=AsyncMock(return_value={}),
    )
    with patch("domovoy.core.services.callback_register.get_main_config", return_value=_FakeConfig(timezone)):
        return CallbackRegister(resources, MagicMock())


def _make_wrapper() -> AppWrapper:
    return AppWrapper(
        config=MagicMock(),
        app_name="test_app",
        filepath="/test/path.py",
        module_name="test_module",
        class_name="TestApp",
        status=AppStatus.RUNNING,
        logging_config_name="test",
        app_name_for_logs="TestApp.test_app",
    )


# --------------------------------------------------------------------------
# Time plugin zoneinfo migration
# --------------------------------------------------------------------------


class TestTimePluginTimezone:
    def test_make_datetime_aware_uses_correct_offset(self, mock_app_wrapper: AppWrapper) -> None:
        from domovoy.plugins.time import TimePlugin  # noqa: PLC0415

        patchers = _patch_config(_NY)
        for p in patchers:
            p.start()
        try:
            plugin = TimePlugin("time", mock_app_wrapper)
            naive = datetime.datetime(2023, 1, 1, 8, 0, 0)  # noqa: DTZ001
            aware = plugin.make_datetime_aware(dt=naive)
            # Standard time in NY on Jan 1 is UTC-5, NOT the pytz LMT -04:56 bug.
            assert aware.utcoffset() == datetime.timedelta(hours=-5)
            assert aware.tzinfo is not None
        finally:
            for p in patchers:
                p.stop()

    def test_make_datetime_aware_dst_offset(self, mock_app_wrapper: AppWrapper) -> None:
        from domovoy.plugins.time import TimePlugin  # noqa: PLC0415

        patchers = _patch_config(_NY)
        for p in patchers:
            p.start()
        try:
            plugin = TimePlugin("time", mock_app_wrapper)
            # July is DST in NY -> UTC-4.
            aware = plugin.make_datetime_aware(dt=datetime.datetime(2023, 7, 1, 8, 0, 0))  # noqa: DTZ001
            assert aware.utcoffset() == datetime.timedelta(hours=-4)
        finally:
            for p in patchers:
                p.stop()

    def test_make_datetime_aware_explicit_tz(self, mock_app_wrapper: AppWrapper) -> None:
        from domovoy.plugins.time import TimePlugin  # noqa: PLC0415

        patchers = _patch_config("UTC")
        for p in patchers:
            p.start()
        try:
            plugin = TimePlugin("time", mock_app_wrapper)
            aware = plugin.make_datetime_aware(
                dt=datetime.datetime(2023, 1, 1, 8, 0, 0),  # noqa: DTZ001
                tz=ZoneInfo(_NY),
            )
            assert aware.utcoffset() == datetime.timedelta(hours=-5)
        finally:
            for p in patchers:
                p.stop()


# --------------------------------------------------------------------------
# run_daily wall-clock, DST-safe, string parsing
# --------------------------------------------------------------------------


class TestRunDailyNextOccurrence:
    def _plugin(self, timezone: str) -> CallbacksPlugin:
        register = _make_register(timezone)
        return CallbacksPlugin("callbacks", _make_wrapper(), register)

    def test_next_daily_occurrence_is_wall_clock_across_dst(self) -> None:
        patchers = _patch_config(_NY)
        for p in patchers:
            p.start()
        try:
            plugin = self._plugin(_NY)
            tz = ZoneInfo(_NY)
            target = datetime.time(8, 0, 0)

            # 2023-03-12 02:00 is the US spring-forward transition.
            # Just before 08:00 on the 11th (still standard time, UTC-5): the
            # next 08:00 occurrence is that same morning.
            before = datetime.datetime(2023, 3, 11, 6, 0, 0, tzinfo=tz)
            occ_before = plugin._CallbacksPlugin__next_daily_occurrence(target, after=before)  # type: ignore[attr-defined]
            assert occ_before.date() == datetime.date(2023, 3, 11)
            assert occ_before.hour == 8
            assert occ_before.utcoffset() == datetime.timedelta(hours=-5)

            # Just before 08:00 on the 12th (after spring-forward, DST, UTC-4):
            # wall-clock time is still 08:00 but the offset changed.
            after = datetime.datetime(2023, 3, 12, 6, 0, 0, tzinfo=tz)
            occ_after = plugin._CallbacksPlugin__next_daily_occurrence(target, after=after)  # type: ignore[attr-defined]
            assert occ_after.date() == datetime.date(2023, 3, 12)
            assert occ_after.hour == 8
            assert occ_after.utcoffset() == datetime.timedelta(hours=-4)

            # The wall-clock time held at 08:00 across the transition (no fixed
            # 86400s drift) even though the UTC offset flipped from -5 to -4.
            gap = occ_after.astimezone(datetime.UTC) - occ_before.astimezone(datetime.UTC)
            # ~23h of real time between the two 08:00 fires across spring-forward.
            assert gap == datetime.timedelta(hours=23)
        finally:
            for p in patchers:
                p.stop()

    def test_next_daily_occurrence_bumps_to_tomorrow_when_past(self) -> None:
        patchers = _patch_config("UTC")
        for p in patchers:
            p.start()
        try:
            plugin = self._plugin("UTC")
            tz = ZoneInfo("UTC")
            after = datetime.datetime(2023, 1, 1, 10, 0, 0, tzinfo=tz)
            occ = plugin._CallbacksPlugin__next_daily_occurrence(  # type: ignore[attr-defined]
                datetime.time(8, 0, 0),
                after=after,
            )
            assert occ.date() == datetime.date(2023, 1, 2)
            assert occ.hour == 8
        finally:
            for p in patchers:
                p.stop()

    def test_run_daily_accepts_string_time_and_schedules_aware(self) -> None:
        patchers = _patch_config(_NY)
        for p in patchers:
            p.start()
        try:
            plugin = self._plugin(_NY)

            async def cb() -> None:
                pass

            callback_id = plugin.run_daily(cb, "23:30:00")
            assert isinstance(callback_id, str)  # single time always returns str
            assert callback_id.startswith("scheduler-")
            reg = plugin._wrapper.scheduler_callbacks[callback_id]
            assert reg.start is not None
            # String time must produce a tz-aware start, not a naive one.
            assert reg.start.tzinfo is not None
            assert reg.start.hour == 23
            assert reg.start.minute == 30
        finally:
            for p in patchers:
                p.stop()


# --------------------------------------------------------------------------
# End-to-end firing tests with a real scheduler
# --------------------------------------------------------------------------


@pytest.mark.asyncio
class TestSchedulingE2E:
    async def _run_plugin(self, timezone: str):
        register = _make_register(timezone)
        register.start()
        wrapper = _make_wrapper()
        plugin = CallbacksPlugin("callbacks", wrapper, register)
        return plugin, register, wrapper

    async def test_run_every_fires_plain_function_callback(self) -> None:
        """A non-method callback scheduled by run_every must actually run."""
        patchers = _patch_config("UTC")
        for p in patchers:
            p.start()
        try:
            plugin, register, _ = await self._run_plugin("UTC")
            fired = asyncio.Event()
            calls = []

            def plain_callback() -> None:  # NOT a bound method - the bug trigger
                calls.append(1)
                fired.set()

            plugin.run_every(Interval(milliseconds=50), plain_callback)

            await asyncio.wait_for(fired.wait(), timeout=3.0)
            assert calls  # the user callback ran (no swallowed AttributeError)
            register.stop()
        finally:
            for p in patchers:
                p.stop()

    async def test_run_in_fires_and_passes_positional_args(self) -> None:
        """Run_in forwards positional args and honors milliseconds."""
        patchers = _patch_config("UTC")
        for p in patchers:
            p.start()
        try:
            plugin, register, _ = await self._run_plugin("UTC")
            fired = asyncio.Event()
            received = []

            def cb(marker: str) -> None:
                received.append(marker)
                fired.set()

            # Passing a positional arg used to raise TypeError.
            plugin.run_in(Interval(milliseconds=50), cb, "hello")

            await asyncio.wait_for(fired.wait(), timeout=3.0)
            assert received == ["hello"]
            register.stop()
        finally:
            for p in patchers:
                p.stop()

    async def test_run_daily_returns_cancellable_id(self) -> None:
        """Run_daily returns a registered, cancellable id reused by the self-reschedule."""
        patchers = _patch_config("UTC")
        for p in patchers:
            p.start()
        try:
            plugin, register, wrapper = await self._run_plugin("UTC")

            def cb() -> None:
                pass

            callback_id = plugin.run_daily(cb, datetime.time(3, 0, 0))
            assert callback_id in wrapper.scheduler_callbacks
            plugin.cancel_callback(callback_id)
            assert callback_id not in wrapper.scheduler_callbacks
            register.stop()
        finally:
            for p in patchers:
                p.stop()


# --------------------------------------------------------------------------
# run_once boundary / microsecond
# --------------------------------------------------------------------------


class TestRunOnce:
    def test_run_once_does_not_raise_on_current_second(self) -> None:
        """A target equal to 'now' at second resolution schedules tomorrow instead of raising."""
        patchers = _patch_config("UTC")
        for p in patchers:
            p.start()
        try:
            register = _make_register("UTC")
            plugin = CallbacksPlugin("callbacks", _make_wrapper(), register)

            now = datetime.datetime.now(tz=ZoneInfo("UTC"))
            # Second-resolution current time-of-day (no microseconds). The old
            # code carried ``now``'s microseconds and could raise
            # "cannot schedule in the past" at this exact boundary.
            current_time = datetime.time(now.hour, now.minute, now.second)

            async def cb() -> None:
                pass

            callback_id = plugin.run_once(current_time, cb)
            assert callback_id.startswith("scheduler-")
            reg = plugin._wrapper.scheduler_callbacks[callback_id]
            assert reg.start is not None
            # The target had no microseconds, so the scheduled start has none.
            assert reg.start.microsecond == 0
        finally:
            for p in patchers:
                p.stop()


# --------------------------------------------------------------------------
# Sun event day advancement (pure helper)
# --------------------------------------------------------------------------


class TestSunEventDayAdvance:
    def test_next_future_sun_event_returns_base_date(self) -> None:
        """The base date lets the reschedule advance one day across a midnight-crossing delta."""
        from astral import LocationInfo  # noqa: PLC0415
        from astral.location import Location  # noqa: PLC0415

        patchers = _patch_config(_NY)
        for p in patchers:
            p.start()
        try:
            register = _make_register(_NY)
            plugin = CallbacksPlugin("callbacks", _make_wrapper(), register)
            loc = Location(LocationInfo("NY", "USA", _NY, 40.71, -74.01))

            # sunset + 8h pushes the fire past midnight onto the following day.
            # Anchor to today so the real-clock future check finds occurrences.
            delta = Interval(hours=8)
            base = datetime.datetime.now(tz=ZoneInfo(_NY)).date()
            occ, returned_base = plugin._CallbacksPlugin__next_future_sun_event(  # type: ignore[attr-defined]
                "sunset",
                loc,
                delta,
                base,
            )
            # The fire time lands after midnight, so its calendar date is ahead
            # of the astronomical base date (the bug's trigger condition).
            assert occ.date() > returned_base

            # Advancing the base date by one day yields the *next* day's event
            # (no skipped day).
            next_occ, next_base = plugin._CallbacksPlugin__next_future_sun_event(  # type: ignore[attr-defined]
                "sunset",
                loc,
                delta,
                returned_base + datetime.timedelta(days=1),
            )
            assert next_base == returned_base + datetime.timedelta(days=1)
            # Consecutive occurrences are ~24h apart (one real day), not ~48h.
            gap = next_occ.astimezone(datetime.UTC) - occ.astimezone(datetime.UTC)
            assert datetime.timedelta(hours=20) <= gap <= datetime.timedelta(hours=28)
        finally:
            for p in patchers:
                p.stop()
