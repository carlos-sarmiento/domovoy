"""Tests for history and long-term statistics queries.

Covers:
- HistoricalState, StatRow, StatisticMetadata dataclass parsing.
- HassPlugin.get_history: mocked WS response, minimal flag, last= shorthand,
  time-window params, empty results, error propagation, HA-disabled.
- HassPlugin.get_statistics: mocked WS response, units, empty results, error propagation.
- HassPlugin.get_statistics_metadata: mocked WS response, id filter, empty, error.
- HassCore.get_history / get_statistics / get_statistics_metadata: command payload
  forwarding.
"""

from __future__ import annotations

import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.applications.types import Interval
from domovoy.core.errors import DomovoyHassNotEnabledError
from domovoy.plugins.hass import HassPlugin
from domovoy.plugins.hass.core import HassCore
from domovoy.plugins.hass.domains import get_type_instance_for_entity_id
from domovoy.plugins.hass.exceptions import HassApiCommandError, HassHistoryError
from domovoy.plugins.hass.history import HistoricalState, StatisticMetadata, StatRow
from domovoy.plugins.hass.types import EntityID

# Typed entity ids used throughout.
_TEMP_SENSOR: EntityID = get_type_instance_for_entity_id("sensor.temperature")
_ENERGY_SENSOR: EntityID = get_type_instance_for_entity_id("sensor.energy")

# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------

_UTC = datetime.UTC

_T0 = datetime.datetime(2024, 3, 15, 10, 0, 0, tzinfo=_UTC)
_T1 = datetime.datetime(2024, 3, 15, 11, 0, 0, tzinfo=_UTC)
_T2 = datetime.datetime(2024, 3, 15, 12, 0, 0, tzinfo=_UTC)

# Minimal history response as returned by history/history_during_period.
# Keys use the compact aliases HA sends in minimal mode.
HISTORY_MINIMAL = {
    "sensor.temperature": [
        {"s": "21.5", "lc": _T0.isoformat(), "lu": _T0.isoformat()},
        {"s": "22.0", "lc": _T1.isoformat(), "lu": _T1.isoformat()},
    ],
}

# Full history response (includes attributes and context).
HISTORY_FULL = {
    "sensor.temperature": [
        {
            "state": "21.5",
            "last_changed": _T0.isoformat(),
            "last_updated": _T0.isoformat(),
            "attributes": {"unit_of_measurement": "°C"},
            "context": {"id": "ctx1"},
        },
    ],
}

# Statistics response as returned by recorder/statistics_during_period.
STATISTICS_RESPONSE: dict[str, list[dict[str, Any]]] = {
    "sensor.energy": [
        {
            "start": _T0.isoformat(),
            "end": _T1.isoformat(),
            "mean": 1.5,
            "min": 1.0,
            "max": 2.0,
            "sum": 3.0,
            "state": 3.0,
            "change": 0.5,
        },
        {
            "start": _T1.isoformat(),
            "end": _T2.isoformat(),
            "mean": None,
            "min": None,
            "max": None,
            "sum": 4.0,
            "state": 4.0,
            "change": 1.0,
        },
    ],
}

# Metadata response as returned by recorder/get_statistics_metadata.
METADATA_RESPONSE: list[dict[str, Any]] = [
    {
        "statistic_id": "sensor.energy",
        "name": "Energy",
        "source": "recorder",
        "unit_of_measurement": "kWh",
        "has_mean": False,
        "has_sum": True,
    },
    {
        "statistic_id": "sensor.temperature",
        "name": None,
        "source": "recorder",
        "unit_of_measurement": "°C",
        "has_mean": True,
        "has_sum": False,
    },
]


# ---------------------------------------------------------------------------
# Low-level dataclass parsing tests
# ---------------------------------------------------------------------------


class TestHistoricalStateParsing:
    def test_parse_minimal_keys(self) -> None:
        row = HISTORY_MINIMAL["sensor.temperature"][0]
        hs = HistoricalState.from_dict(row)
        assert hs.state == "21.5"
        assert hs.last_changed == _T0
        assert hs.last_updated == _T0
        assert hs.attributes == {}
        assert hs.context == {}

    def test_parse_full_keys(self) -> None:
        row = HISTORY_FULL["sensor.temperature"][0]
        hs = HistoricalState.from_dict(row)
        assert hs.state == "21.5"
        assert hs.attributes == {"unit_of_measurement": "°C"}
        assert hs.context == {"id": "ctx1"}

    def test_parse_string_timestamp(self) -> None:
        hs = HistoricalState.from_dict(
            {"s": "on", "lc": "2024-03-15T10:00:00+00:00", "lu": "2024-03-15T10:00:00+00:00"}
        )
        assert hs.last_changed.tzinfo is _UTC

    def test_parse_naive_timestamp_gets_utc(self) -> None:
        # HA occasionally omits tz info in compact mode.
        hs = HistoricalState.from_dict({"s": "off", "lc": "2024-03-15T10:00:00", "lu": "2024-03-15T10:00:00"})
        assert hs.last_changed.tzinfo is _UTC

    def test_parse_datetime_object_passthrough(self) -> None:
        # When parse_datetimes=True in the WS API, HA sends datetime objects directly.
        hs = HistoricalState.from_dict({"s": "on", "lc": _T0, "lu": _T0})
        assert hs.last_changed == _T0


class TestStatRowParsing:
    def test_parse_full_row(self) -> None:
        row = STATISTICS_RESPONSE["sensor.energy"][0]
        sr = StatRow.from_dict(row)
        assert sr.start == _T0
        assert sr.end == _T1
        assert sr.mean == pytest.approx(1.5)
        assert sr.min == pytest.approx(1.0)
        assert sr.max == pytest.approx(2.0)
        assert sr.sum == pytest.approx(3.0)
        assert sr.state == pytest.approx(3.0)
        assert sr.change == pytest.approx(0.5)

    def test_parse_none_fields(self) -> None:
        row = STATISTICS_RESPONSE["sensor.energy"][1]
        sr = StatRow.from_dict(row)
        assert sr.mean is None
        assert sr.min is None
        assert sr.max is None
        assert sr.sum == pytest.approx(4.0)

    def test_parse_missing_end(self) -> None:
        row: dict[str, Any] = {"start": _T0.isoformat(), "sum": 1.0}
        sr = StatRow.from_dict(row)
        assert sr.end is None

    def test_frozen(self) -> None:
        sr = StatRow.from_dict(STATISTICS_RESPONSE["sensor.energy"][0])
        with pytest.raises(Exception):
            sr.mean = 99.0  # type: ignore[misc]


class TestStatisticMetadataParsing:
    def test_parse_full(self) -> None:
        m = StatisticMetadata.from_dict(METADATA_RESPONSE[0])
        assert m.statistic_id == "sensor.energy"
        assert m.name == "Energy"
        assert m.source == "recorder"
        assert m.unit_of_measurement == "kWh"
        assert m.has_mean is False
        assert m.has_sum is True

    def test_parse_none_name(self) -> None:
        m = StatisticMetadata.from_dict(METADATA_RESPONSE[1])
        assert m.name is None
        assert m.has_mean is True
        assert m.has_sum is False

    def test_empty_name_string_becomes_none(self) -> None:
        m = StatisticMetadata.from_dict({"statistic_id": "x", "name": "", "source": "r"})
        assert m.name is None


# ---------------------------------------------------------------------------
# HassPlugin integration tests (mocked HassCore)
# ---------------------------------------------------------------------------


def _make_plugin() -> tuple[HassPlugin, MagicMock]:
    """Return a HassPlugin backed by a fully-mocked HassCore."""
    wrapper = MagicMock()
    wrapper.get_app_name_for_logs.return_value = "test_app"
    wrapper.logger = MagicMock()

    mock_core = MagicMock(spec=HassCore)
    plugin = HassPlugin("hass", wrapper, mock_core)
    return plugin, mock_core


def _make_plugin_no_hass() -> HassPlugin:
    """Return a HassPlugin with HA disabled (hass_core=None)."""
    wrapper = MagicMock()
    wrapper.get_app_name_for_logs.return_value = "test_app"
    wrapper.logger = MagicMock()
    return HassPlugin("hass", wrapper, None)


# --- get_history ---


class TestHassPluginGetHistory:
    @pytest.mark.asyncio
    async def test_basic_history(self) -> None:
        plugin, mock_core = _make_plugin()
        mock_core.get_history = AsyncMock(return_value=HISTORY_MINIMAL)

        result = await plugin.get_history(_TEMP_SENSOR, start=_T0)

        assert "sensor.temperature" in result
        states = result["sensor.temperature"]
        assert len(states) == 2
        assert states[0].state == "21.5"
        assert states[1].state == "22.0"
        mock_core.get_history.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_last_shorthand(self) -> None:
        plugin, mock_core = _make_plugin()
        mock_core.get_history = AsyncMock(return_value={})

        await plugin.get_history(_TEMP_SENSOR, last=Interval(hours=1))

        call_kwargs = mock_core.get_history.call_args.kwargs
        # start should be approximately now - 1h; just check it's a datetime
        assert isinstance(call_kwargs["start"], datetime.datetime)
        assert call_kwargs["start"].tzinfo is _UTC

    @pytest.mark.asyncio
    async def test_minimal_flag_forwarded(self) -> None:
        plugin, mock_core = _make_plugin()
        mock_core.get_history = AsyncMock(return_value={})

        await plugin.get_history(_TEMP_SENSOR, start=_T0, minimal=False)
        call_kwargs = mock_core.get_history.call_args.kwargs
        assert call_kwargs["minimal"] is False

    @pytest.mark.asyncio
    async def test_significant_changes_only_forwarded(self) -> None:
        plugin, mock_core = _make_plugin()
        mock_core.get_history = AsyncMock(return_value={})

        await plugin.get_history(_TEMP_SENSOR, start=_T0, significant_changes_only=True)
        call_kwargs = mock_core.get_history.call_args.kwargs
        assert call_kwargs["significant_changes_only"] is True

    @pytest.mark.asyncio
    async def test_end_forwarded(self) -> None:
        plugin, mock_core = _make_plugin()
        mock_core.get_history = AsyncMock(return_value={})

        await plugin.get_history(_TEMP_SENSOR, start=_T0, end=_T1)
        call_kwargs = mock_core.get_history.call_args.kwargs
        assert call_kwargs["end"] == _T1

    @pytest.mark.asyncio
    async def test_entity_id_list(self) -> None:
        plugin, mock_core = _make_plugin()
        mock_core.get_history = AsyncMock(return_value=HISTORY_MINIMAL)

        result = await plugin.get_history([_TEMP_SENSOR], start=_T0)
        assert "sensor.temperature" in result

    @pytest.mark.asyncio
    async def test_empty_result(self) -> None:
        plugin, mock_core = _make_plugin()
        mock_core.get_history = AsyncMock(return_value={})

        result = await plugin.get_history(_TEMP_SENSOR, start=_T0)
        assert result == {}

    @pytest.mark.asyncio
    async def test_command_error_raises_history_error(self) -> None:
        plugin, mock_core = _make_plugin()
        exc = HassApiCommandError(
            command_id=1,
            code="unknown_error",  # type: ignore[arg-type]
            message="not found",
            full_response={},
            original_command={},
        )
        mock_core.get_history = AsyncMock(side_effect=exc)

        with pytest.raises(HassHistoryError) as exc_info:
            await plugin.get_history(_TEMP_SENSOR, start=_T0)

        assert exc_info.value.command == "history/history_during_period"
        assert "sensor.temperature" in exc_info.value.context

    @pytest.mark.asyncio
    async def test_hass_disabled_raises(self) -> None:
        plugin = _make_plugin_no_hass()
        with pytest.raises(DomovoyHassNotEnabledError):
            await plugin.get_history(_TEMP_SENSOR, start=_T0)

    @pytest.mark.asyncio
    async def test_both_start_and_last_raises(self) -> None:
        plugin, _ = _make_plugin()
        with pytest.raises(ValueError, match="not both"):
            await plugin.get_history(_TEMP_SENSOR, start=_T0, last=Interval(hours=1))

    @pytest.mark.asyncio
    async def test_neither_start_nor_last_raises(self) -> None:
        plugin, _ = _make_plugin()
        with pytest.raises(ValueError, match="at least one"):
            await plugin.get_history(_TEMP_SENSOR)


# --- get_statistics ---


class TestHassPluginGetStatistics:
    @pytest.mark.asyncio
    async def test_basic_statistics(self) -> None:
        plugin, mock_core = _make_plugin()
        mock_core.get_statistics = AsyncMock(return_value=STATISTICS_RESPONSE)

        result = await plugin.get_statistics("sensor.energy", "hour", _T0)

        assert "sensor.energy" in result
        rows = result["sensor.energy"]
        assert len(rows) == 2
        assert rows[0].sum == pytest.approx(3.0)
        assert rows[1].mean is None

    @pytest.mark.asyncio
    async def test_string_id_wrapped_to_list(self) -> None:
        plugin, mock_core = _make_plugin()
        mock_core.get_statistics = AsyncMock(return_value={})

        await plugin.get_statistics("sensor.energy", "hour", _T0)
        call_kwargs = mock_core.get_statistics.call_args.kwargs
        assert call_kwargs["statistic_ids"] == ["sensor.energy"]

    @pytest.mark.asyncio
    async def test_multiple_ids_list(self) -> None:
        plugin, mock_core = _make_plugin()
        mock_core.get_statistics = AsyncMock(return_value=STATISTICS_RESPONSE)

        await plugin.get_statistics(["sensor.energy", "sensor.other"], "hour", _T0)
        # The call should pass both ids to core
        call_kwargs = mock_core.get_statistics.call_args.kwargs
        assert "sensor.energy" in call_kwargs["statistic_ids"]
        assert "sensor.other" in call_kwargs["statistic_ids"]

    @pytest.mark.asyncio
    async def test_end_and_units_forwarded(self) -> None:
        plugin, mock_core = _make_plugin()
        mock_core.get_statistics = AsyncMock(return_value={})

        await plugin.get_statistics("sensor.energy", "hour", _T0, end=_T2, units={"energy": "kWh"})
        call_kwargs = mock_core.get_statistics.call_args.kwargs
        assert call_kwargs["end"] == _T2
        assert call_kwargs["units"] == {"energy": "kWh"}

    @pytest.mark.asyncio
    async def test_empty_result(self) -> None:
        plugin, mock_core = _make_plugin()
        mock_core.get_statistics = AsyncMock(return_value={})

        result = await plugin.get_statistics("sensor.energy", "hour", _T0)
        assert result == {}

    @pytest.mark.asyncio
    async def test_command_error_raises_history_error(self) -> None:
        plugin, mock_core = _make_plugin()
        exc = HassApiCommandError(
            command_id=2,
            code="unknown_error",  # type: ignore[arg-type]
            message="fail",
            full_response={},
            original_command={},
        )
        mock_core.get_statistics = AsyncMock(side_effect=exc)

        with pytest.raises(HassHistoryError) as exc_info:
            await plugin.get_statistics("sensor.energy", "hour", _T0)

        assert exc_info.value.command == "recorder/statistics_during_period"

    @pytest.mark.asyncio
    async def test_hass_disabled_raises(self) -> None:
        plugin = _make_plugin_no_hass()
        with pytest.raises(DomovoyHassNotEnabledError):
            await plugin.get_statistics("sensor.energy", "hour", _T0)


# --- get_statistics_metadata ---


class TestHassPluginGetStatisticsMetadata:
    @pytest.mark.asyncio
    async def test_basic_metadata(self) -> None:
        plugin, mock_core = _make_plugin()
        mock_core.get_statistics_metadata = AsyncMock(return_value=METADATA_RESPONSE)

        result = await plugin.get_statistics_metadata()

        assert len(result) == 2
        ids = {m.statistic_id for m in result}
        assert "sensor.energy" in ids
        assert "sensor.temperature" in ids

    @pytest.mark.asyncio
    async def test_filter_by_id(self) -> None:
        plugin, mock_core = _make_plugin()
        mock_core.get_statistics_metadata = AsyncMock(return_value=[METADATA_RESPONSE[0]])

        result = await plugin.get_statistics_metadata("sensor.energy")
        assert len(result) == 1
        assert result[0].statistic_id == "sensor.energy"
        # Confirm id was passed to core as a list
        call_args = mock_core.get_statistics_metadata.call_args
        assert call_args.args[0] == ["sensor.energy"]

    @pytest.mark.asyncio
    async def test_list_of_ids(self) -> None:
        plugin, mock_core = _make_plugin()
        mock_core.get_statistics_metadata = AsyncMock(return_value=METADATA_RESPONSE)

        await plugin.get_statistics_metadata(["sensor.energy", "sensor.temperature"])
        call_args = mock_core.get_statistics_metadata.call_args
        assert call_args.args[0] == ["sensor.energy", "sensor.temperature"]

    @pytest.mark.asyncio
    async def test_none_returns_all(self) -> None:
        plugin, mock_core = _make_plugin()
        mock_core.get_statistics_metadata = AsyncMock(return_value=METADATA_RESPONSE)

        await plugin.get_statistics_metadata(None)
        call_args = mock_core.get_statistics_metadata.call_args
        assert call_args.args[0] is None

    @pytest.mark.asyncio
    async def test_empty_result(self) -> None:
        plugin, mock_core = _make_plugin()
        mock_core.get_statistics_metadata = AsyncMock(return_value=[])

        result = await plugin.get_statistics_metadata()
        assert result == []

    @pytest.mark.asyncio
    async def test_command_error_raises_history_error(self) -> None:
        plugin, mock_core = _make_plugin()
        exc = HassApiCommandError(
            command_id=3,
            code="unknown_error",  # type: ignore[arg-type]
            message="fail",
            full_response={},
            original_command={},
        )
        mock_core.get_statistics_metadata = AsyncMock(side_effect=exc)

        with pytest.raises(HassHistoryError) as exc_info:
            await plugin.get_statistics_metadata()

        assert exc_info.value.command == "recorder/get_statistics_metadata"

    @pytest.mark.asyncio
    async def test_hass_disabled_raises(self) -> None:
        plugin = _make_plugin_no_hass()
        with pytest.raises(DomovoyHassNotEnabledError):
            await plugin.get_statistics_metadata()


# ---------------------------------------------------------------------------
# HassCore method tests (WS command payload forwarding)
# ---------------------------------------------------------------------------


def _make_core() -> tuple[HassCore, AsyncMock]:
    resources = MagicMock()
    resources.config = {"hass_url": "ws://localhost:8123", "hass_access_token": "token"}
    resources.start_dependent_apps_callback = AsyncMock()
    resources.stop_dependent_apps_callback = AsyncMock()

    event_publisher = MagicMock()
    event_publisher.publish_event = AsyncMock()

    core = HassCore(resources, event_publisher)
    mock_api = AsyncMock()
    mock_api.stop = MagicMock()
    mock_api.is_connected = MagicMock(return_value=True)
    core._HassCore__hass_api = mock_api  # type: ignore[attr-defined]
    core._HassCore__is_running = True  # type: ignore[attr-defined]
    return core, mock_api


class TestHassCoreHistoryCommands:
    @pytest.mark.asyncio
    async def test_get_history_sends_correct_command(self) -> None:
        core, mock_api = _make_core()
        mock_api.send_command = AsyncMock(return_value=HISTORY_MINIMAL)

        eid = get_type_instance_for_entity_id("sensor.temperature")
        await core.get_history(entity_ids=[eid], start=_T0, end=_T1, minimal=True, significant_changes_only=False)

        mock_api.send_command.assert_awaited_once()
        cmd_type, cmd_args = mock_api.send_command.call_args.args
        assert cmd_type == "history/history_during_period"
        assert cmd_args["entity_ids"] == ["sensor.temperature"]
        assert "start_time" in cmd_args
        assert cmd_args["end_time"] == _T1.isoformat()
        assert cmd_args["minimal_response"] is True
        assert cmd_args["no_attributes"] is True

    @pytest.mark.asyncio
    async def test_get_history_no_end(self) -> None:
        core, mock_api = _make_core()
        mock_api.send_command = AsyncMock(return_value={})

        eid = get_type_instance_for_entity_id("sensor.temperature")
        await core.get_history(entity_ids=[eid], start=_T0, end=None, minimal=True, significant_changes_only=False)

        _, cmd_args = mock_api.send_command.call_args.args
        assert "end_time" not in cmd_args

    @pytest.mark.asyncio
    async def test_get_statistics_sends_correct_command(self) -> None:
        core, mock_api = _make_core()
        mock_api.send_command = AsyncMock(return_value=STATISTICS_RESPONSE)

        await core.get_statistics(
            statistic_ids=["sensor.energy"],
            period="hour",
            start=_T0,
            end=_T2,
            units={"energy": "kWh"},
        )

        mock_api.send_command.assert_awaited_once()
        cmd_type, cmd_args = mock_api.send_command.call_args.args
        assert cmd_type == "recorder/statistics_during_period"
        assert cmd_args["statistic_ids"] == ["sensor.energy"]
        assert cmd_args["period"] == "hour"
        assert cmd_args["start_time"] == _T0.isoformat()
        assert cmd_args["end_time"] == _T2.isoformat()
        assert cmd_args["units"] == {"energy": "kWh"}

    @pytest.mark.asyncio
    async def test_get_statistics_no_end_no_units(self) -> None:
        core, mock_api = _make_core()
        mock_api.send_command = AsyncMock(return_value={})

        await core.get_statistics(statistic_ids=["sensor.energy"], period="hour", start=_T0, end=None, units=None)

        _, cmd_args = mock_api.send_command.call_args.args
        assert "end_time" not in cmd_args
        assert "units" not in cmd_args

    @pytest.mark.asyncio
    async def test_get_statistics_metadata_no_filter(self) -> None:
        core, mock_api = _make_core()
        mock_api.send_command = AsyncMock(return_value=METADATA_RESPONSE)

        await core.get_statistics_metadata(None)

        cmd_type, cmd_args = mock_api.send_command.call_args.args
        assert cmd_type == "recorder/get_statistics_metadata"
        assert "statistic_ids" not in cmd_args

    @pytest.mark.asyncio
    async def test_get_statistics_metadata_with_filter(self) -> None:
        core, mock_api = _make_core()
        mock_api.send_command = AsyncMock(return_value=[METADATA_RESPONSE[0]])

        await core.get_statistics_metadata(["sensor.energy"])

        _, cmd_args = mock_api.send_command.call_args.args
        assert cmd_args["statistic_ids"] == ["sensor.energy"]

    @pytest.mark.asyncio
    async def test_get_history_returns_empty_on_non_dict(self) -> None:
        """If HA ever returns a list instead of a dict, we get an empty result (safety)."""
        core, mock_api = _make_core()
        mock_api.send_command = AsyncMock(return_value=[])

        eid = get_type_instance_for_entity_id("sensor.temperature")
        result = await core.get_history(
            entity_ids=[eid], start=_T0, end=None, minimal=True, significant_changes_only=False
        )
        assert result == {}

    @pytest.mark.asyncio
    async def test_get_statistics_metadata_returns_empty_on_non_list(self) -> None:
        """If HA returns a dict, we safely return empty (safety)."""
        core, mock_api = _make_core()
        mock_api.send_command = AsyncMock(return_value={})

        result = await core.get_statistics_metadata(None)
        assert result == []
