"""Tests for Interval ergonomics (parsing, arithmetic, coercion).

Covers:
- Interval.parse() with valid strings, combinations, and invalid input
- Interval.from_timedelta() conversion
- to_interval() coercion of all three types (Interval, timedelta, str)
- Interval arithmetic (__add__, __mul__, __rmul__)
- Acceptance of str and timedelta at scheduling boundaries (run_in, run_every, timer)
"""

from __future__ import annotations

import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from domovoy.applications.types import Interval, to_interval
from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.services.callback_register import CallbackRegister
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.plugins.callbacks import CallbacksPlugin


class _FakeConfig:
    def __init__(self, timezone: str) -> None:
        self.timezone = timezone

    def get_timezone(self):
        import pytz  # noqa: PLC0415

        return pytz.timezone(self.timezone)

    def get_astral_location(self):
        return None


def _patch_config(timezone: str):
    cfg = _FakeConfig(timezone)
    return [
        patch("domovoy.plugins.callbacks.get_main_config", return_value=cfg),
        patch("domovoy.core.utils.get_main_config", return_value=cfg),
        patch("domovoy.core.services.callback_register.get_main_config", return_value=cfg),
        patch("domovoy.core.app_infra.get_main_config", return_value=cfg),
    ]


def _make_register(timezone: str) -> CallbackRegister:
    resources = DomovoyServiceResources(
        start_dependent_apps_callback=AsyncMock(),
        stop_dependent_apps_callback=AsyncMock(),
        get_all_apps_by_name=AsyncMock(return_value={}),
    )
    with patch("domovoy.core.services.callback_register.get_main_config", return_value=_FakeConfig(timezone)):
        return CallbackRegister(resources, MagicMock())


def _make_wrapper(*, status: AppStatus = AppStatus.RUNNING) -> AppWrapper:
    return AppWrapper(
        config=MagicMock(),
        app_name="test_app",
        filepath="/test/path.py",
        module_name="test_module",
        class_name="TestApp",
        status=status,
        logging_config_name="test",
        app_name_for_logs="TestApp.test_app",
    )


# --------------------------------------------------------------------------
# Interval.parse() tests
# --------------------------------------------------------------------------


class TestIntervalParse:
    """Test Interval.parse() with various valid and invalid inputs."""

    def test_parse_single_seconds(self) -> None:
        result = Interval.parse("90s")
        assert result.seconds == 90

    def test_parse_single_minutes(self) -> None:
        result = Interval.parse("5m")
        assert result.minutes == 5

    def test_parse_single_hours(self) -> None:
        result = Interval.parse("2h")
        assert result.hours == 2

    def test_parse_single_days(self) -> None:
        result = Interval.parse("3d")
        assert result.days == 3

    def test_parse_milliseconds(self) -> None:
        result = Interval.parse("500ms")
        assert result.milliseconds == 500

    def test_parse_combination_hours_minutes(self) -> None:
        result = Interval.parse("1h30m")
        assert result.hours == 1
        assert result.minutes == 30

    def test_parse_combination_hours_minutes_seconds(self) -> None:
        result = Interval.parse("1h30m15s")
        assert result.hours == 1
        assert result.minutes == 30
        assert result.seconds == 15

    def test_parse_combination_days_hours(self) -> None:
        result = Interval.parse("2d5h")
        assert result.days == 2
        assert result.hours == 5

    def test_parse_with_spaces(self) -> None:
        result = Interval.parse("1h 30m")
        assert result.hours == 1
        assert result.minutes == 30

    def test_parse_floating_point_seconds(self) -> None:
        result = Interval.parse("1.5s")
        assert result.seconds == 1
        assert result.milliseconds == 500

    def test_parse_unordered_units(self) -> None:
        result = Interval.parse("30m2d")
        assert result.minutes == 30
        assert result.days == 2

    def test_parse_empty_string_raises(self) -> None:
        with pytest.raises(ValueError, match="Invalid interval string"):
            Interval.parse("")

    def test_parse_none_raises(self) -> None:
        with pytest.raises(ValueError, match="Invalid interval string"):
            Interval.parse(None)  # type: ignore

    def test_parse_invalid_format_raises(self) -> None:
        with pytest.raises(ValueError, match="Invalid interval string"):
            Interval.parse("not_valid")

    def test_parse_unknown_unit_raises(self) -> None:
        with pytest.raises(ValueError, match="Unknown time unit"):
            Interval.parse("5x")

    def test_parse_duplicate_unit_raises(self) -> None:
        with pytest.raises(ValueError, match="Duplicate unit"):
            Interval.parse("5m10m")


# --------------------------------------------------------------------------
# Interval.from_timedelta() tests
# --------------------------------------------------------------------------


class TestIntervalFromTimedelta:
    """Test Interval.from_timedelta() conversion."""

    def test_from_timedelta_simple_seconds(self) -> None:
        td = datetime.timedelta(seconds=90)
        result = Interval.from_timedelta(td)
        assert result.total_seconds() == pytest.approx(90.0)

    def test_from_timedelta_simple_minutes(self) -> None:
        td = datetime.timedelta(minutes=5)
        result = Interval.from_timedelta(td)
        assert result.total_seconds() == pytest.approx(300.0)

    def test_from_timedelta_simple_hours(self) -> None:
        td = datetime.timedelta(hours=2)
        result = Interval.from_timedelta(td)
        assert result.total_seconds() == pytest.approx(7200.0)

    def test_from_timedelta_simple_days(self) -> None:
        td = datetime.timedelta(days=3)
        result = Interval.from_timedelta(td)
        assert result.total_seconds() == pytest.approx(259200.0)

    def test_from_timedelta_combination(self) -> None:
        td = datetime.timedelta(days=1, hours=2, minutes=30, seconds=45)
        result = Interval.from_timedelta(td)
        assert result.days == 1
        assert result.hours == 2
        assert result.minutes == 30
        assert result.seconds == 45

    def test_from_timedelta_with_microseconds(self) -> None:
        td = datetime.timedelta(seconds=1, microseconds=500000)
        result = Interval.from_timedelta(td)
        assert result.seconds == 1
        assert result.milliseconds == pytest.approx(500.0)

    def test_from_timedelta_roundtrip(self) -> None:
        original_td = datetime.timedelta(days=2, hours=3, minutes=15, seconds=30)
        interval = Interval.from_timedelta(original_td)
        reconstructed_td = interval.to_timedelta()
        assert reconstructed_td == original_td


# --------------------------------------------------------------------------
# to_interval() coercion tests
# --------------------------------------------------------------------------


class TestToInterval:
    """Test to_interval() coercion of Interval, timedelta, and str."""

    def test_coerce_interval_passthrough(self) -> None:
        original = Interval(minutes=5)
        result = to_interval(original)
        assert result is original

    def test_coerce_timedelta(self) -> None:
        td = datetime.timedelta(minutes=5)
        result = to_interval(td)
        assert isinstance(result, Interval)
        assert result.total_seconds() == pytest.approx(300.0)

    def test_coerce_string(self) -> None:
        result = to_interval("5m")
        assert isinstance(result, Interval)
        assert result.minutes == 5

    def test_coerce_invalid_type_raises(self) -> None:
        with pytest.raises(TypeError, match="Cannot coerce"):
            to_interval(123)  # type: ignore

    def test_coerce_invalid_string_raises(self) -> None:
        with pytest.raises(ValueError, match="Invalid interval string"):
            to_interval("invalid")


# --------------------------------------------------------------------------
# Interval arithmetic tests
# --------------------------------------------------------------------------


class TestIntervalArithmetic:
    """Test Interval __add__, __mul__, and __rmul__ operations."""

    def test_add_intervals(self) -> None:
        i1 = Interval(minutes=5)
        i2 = Interval(minutes=3)
        result = i1 + i2
        assert result.minutes == 8

    def test_add_intervals_mixed_units(self) -> None:
        i1 = Interval(hours=1, minutes=30)
        i2 = Interval(minutes=15)
        result = i1 + i2
        assert result.hours == 1
        assert result.minutes == 45

    def test_add_interval_invalid_type_raises(self) -> None:
        i = Interval(minutes=5)
        with pytest.raises(TypeError):
            i + 5  # type: ignore

    def test_multiply_interval_by_scalar(self) -> None:
        i = Interval(minutes=5)
        result = i * 3
        assert result.minutes == 15

    def test_multiply_interval_by_float(self) -> None:
        i = Interval(minutes=10)
        result = i * 1.5
        assert result.minutes == 15

    def test_multiply_scalar_by_interval(self) -> None:
        i = Interval(minutes=5)
        result = 3 * i
        assert result.minutes == 15

    def test_multiply_interval_invalid_type_raises(self) -> None:
        i = Interval(minutes=5)
        with pytest.raises(TypeError):
            i * "invalid"  # type: ignore


# --------------------------------------------------------------------------
# Scheduling API tests (accept str and timedelta)
# --------------------------------------------------------------------------


@pytest.fixture
def plugin_and_register():
    """Create a CallbacksPlugin with mocked scheduler and register."""
    patchers = _patch_config("UTC")
    for p in patchers:
        p.start()

    wrapper = _make_wrapper()
    register = _make_register("UTC")
    plugin = CallbacksPlugin("callbacks", wrapper, register)

    # Mock the register to avoid real scheduler interactions.
    register.add_scheduler_callback = MagicMock(return_value="callback-id-123")

    try:
        yield plugin, register
    finally:
        for p in patchers:
            p.stop()


class TestSchedulingAPIsAcceptNewTypes:
    """Test that run_in, run_every, and timer accept str and timedelta."""

    def test_run_in_accepts_interval(self, plugin_and_register) -> None:
        plugin, _ = plugin_and_register
        callback = AsyncMock()

        result = plugin.run_in(Interval(minutes=5), callback)
        assert isinstance(result, str)

    def test_run_in_accepts_timedelta(self, plugin_and_register) -> None:
        plugin, _ = plugin_and_register
        callback = AsyncMock()

        result = plugin.run_in(datetime.timedelta(minutes=5), callback)
        assert isinstance(result, str)

    def test_run_in_accepts_string(self, plugin_and_register) -> None:
        plugin, _ = plugin_and_register
        callback = AsyncMock()

        result = plugin.run_in("5m", callback)
        assert isinstance(result, str)

    def test_run_every_accepts_interval(self, plugin_and_register) -> None:
        plugin, _ = plugin_and_register
        callback = AsyncMock()

        result = plugin.run_every(Interval(minutes=5), callback)
        assert isinstance(result, str)

    def test_run_every_accepts_timedelta(self, plugin_and_register) -> None:
        plugin, _ = plugin_and_register
        callback = AsyncMock()

        result = plugin.run_every(datetime.timedelta(minutes=5), callback)
        assert isinstance(result, str)

    def test_run_every_accepts_string(self, plugin_and_register) -> None:
        plugin, _ = plugin_and_register
        callback = AsyncMock()

        result = plugin.run_every("5m", callback)
        assert isinstance(result, str)

    def test_timer_accepts_interval(self, plugin_and_register) -> None:
        plugin, _ = plugin_and_register
        callback = AsyncMock()

        result = plugin.timer(Interval(minutes=5), callback)
        assert hasattr(result, "is_active")

    def test_timer_accepts_timedelta(self, plugin_and_register) -> None:
        plugin, _ = plugin_and_register
        callback = AsyncMock()

        result = plugin.timer(datetime.timedelta(minutes=5), callback)
        assert hasattr(result, "is_active")

    def test_timer_accepts_string(self, plugin_and_register) -> None:
        plugin, _ = plugin_and_register
        callback = AsyncMock()

        result = plugin.timer("5m", callback)
        assert hasattr(result, "is_active")
