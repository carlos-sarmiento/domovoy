"""Tests for Date / Time / Datetime entities.

Covers:
- DateConfig, TimeConfig, DatetimeConfig construction and wire entity_type values
- create_date, create_time, create_datetime config wiring (default_state serialisation,
  entity_type passed to service)
- ServEntDate.get_state() -> datetime.date | None (str, datetime, unknown, None)
- ServEntDate.set_to() accepts datetime.date, rejects datetime.datetime and str
- ServEntTime.get_state() -> datetime.time | None
- ServEntTime.set_to() accepts datetime.time, strips tzinfo before wire
- ServEntDatetime.get_state() -> tz-aware datetime.datetime | None
- ServEntDatetime.set_to() localises naive datetimes to app tz
- on_change typed callbacks for each wrapper
- inventory registration via _register_entity
- availability inheritance from ServEntEntity base (set_unavailable/set_available)
"""

# ruff: noqa: FBT001, FBT002

from __future__ import annotations

import datetime
import zoneinfo
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.core.app_infra import AppStatus
from domovoy.plugins.servents import ServentsPlugin
from domovoy.plugins.servents.datetime_entities import (
    DateConfig,
    DateEntityType,
    DatetimeConfig,
    DatetimeEntityType,
    TimeConfig,
    TimeEntityType,
)
from domovoy.plugins.servents.entities import ServEntDate, ServEntDatetime, ServEntTime

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_UTC = datetime.timezone.utc
_EASTERN = zoneinfo.ZoneInfo("America/New_York")


def _make_servents_plugin(
    tz: datetime.tzinfo | None = None,
) -> tuple[ServentsPlugin, MagicMock, MagicMock, MagicMock]:
    """Create a ServentsPlugin with mocked dependencies."""
    wrapper = MagicMock()
    wrapper.get_app_name_for_logs.return_value = "test_app"
    wrapper.logger = MagicMock()
    wrapper.status = AppStatus.RUNNING

    plugin = ServentsPlugin("servents_v2", wrapper)

    mock_hass = MagicMock()
    mock_callbacks = MagicMock()
    mock_meta = MagicMock()
    mock_meta.get_app_name.return_value = "test_app"
    mock_meta.get_module_name.return_value = "test_module"
    mock_meta.get_class_name.return_value = "TestClass"
    mock_meta.get_config_tz.return_value = tz or _UTC

    plugin_for_test = cast("Any", plugin)
    plugin_for_test._ServentsPlugin__hass = mock_hass
    plugin_for_test._ServentsPlugin__callbacks = mock_callbacks
    plugin_for_test._ServentsPlugin__meta = mock_meta

    plugin.post_prepare()

    return plugin, mock_hass, mock_callbacks, mock_meta


async def _invoke_as_listen_state_would(wrapper_callback: Any, *, old: Any, new: Any) -> None:
    """Invoke a captured on_change wrapper the way listen_state dispatches it."""
    await wrapper_callback(old=old, new=new)


# ---------------------------------------------------------------------------
# Config dataclasses: entity_type wire values
# ---------------------------------------------------------------------------


class TestDateConfig:
    def test_entity_type_is_date_string(self) -> None:
        cfg = DateConfig(servent_id="x", name="X")
        assert str(cfg.entity_type) == "date"
        assert cfg.entity_type == DateEntityType.DATE

    def test_default_state_none_by_default(self) -> None:
        cfg = DateConfig(servent_id="x", name="X")
        assert cfg.default_state is None


class TestTimeConfig:
    def test_entity_type_is_time_string(self) -> None:
        cfg = TimeConfig(servent_id="x", name="X")
        assert str(cfg.entity_type) == "time"
        assert cfg.entity_type == TimeEntityType.TIME

    def test_default_state_none_by_default(self) -> None:
        cfg = TimeConfig(servent_id="x", name="X")
        assert cfg.default_state is None


class TestDatetimeConfig:
    def test_entity_type_is_date_time_string(self) -> None:
        cfg = DatetimeConfig(servent_id="x", name="X")
        assert str(cfg.entity_type) == "date_time"
        assert cfg.entity_type == DatetimeEntityType.DATETIME

    def test_default_state_none_by_default(self) -> None:
        cfg = DatetimeConfig(servent_id="x", name="X")
        assert cfg.default_state is None


# ---------------------------------------------------------------------------
# DateEntityType / TimeEntityType / DatetimeEntityType StrEnum values
# ---------------------------------------------------------------------------


class TestDateEntityType:
    def test_date_entity_type_is_str(self) -> None:
        assert isinstance(DateEntityType.DATE, str)

    def test_date_entity_type_value(self) -> None:
        assert DateEntityType.DATE == "date"


class TestTimeEntityType:
    def test_time_entity_type_is_str(self) -> None:
        assert isinstance(TimeEntityType.TIME, str)

    def test_time_entity_type_value(self) -> None:
        assert TimeEntityType.TIME == "time"


class TestDatetimeEntityType:
    def test_datetime_entity_type_is_str(self) -> None:
        assert isinstance(DatetimeEntityType.DATETIME, str)

    def test_datetime_entity_type_value(self) -> None:
        assert DatetimeEntityType.DATETIME == "date_time"


# ---------------------------------------------------------------------------
# create_date: config wiring
# ---------------------------------------------------------------------------


class TestCreateDate:
    async def test_create_date_calls_create_entity(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["date.test_app_vacation_end"]

        entity = await plugin.create_date(servent_id="vacation_end", name="Vacation Ends")

        mock_hass.services.servents.create_entity.assert_called_once()
        assert isinstance(entity, ServEntDate)

    async def test_create_date_entity_type_in_payload(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["date.test_app_d"]

        await plugin.create_date(servent_id="d", name="Date")

        call_args = mock_hass.services.servents.create_entity.call_args
        cfg_dict = call_args.kwargs["entities"][0]
        assert cfg_dict["entity_type"] == "date"

    async def test_create_date_default_state_serialised_to_iso(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["date.test_app_d"]

        default = datetime.date(2026, 7, 2)
        await plugin.create_date(servent_id="d", name="Date", default_state=default)

        call_args = mock_hass.services.servents.create_entity.call_args
        cfg_dict = call_args.kwargs["entities"][0]
        assert cfg_dict["default_state"] == "2026-07-02"

    async def test_create_date_no_default_state(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["date.test_app_d"]

        await plugin.create_date(servent_id="d", name="Date")

        call_args = mock_hass.services.servents.create_entity.call_args
        cfg_dict = call_args.kwargs["entities"][0]
        # None default_state should be stripped (strip_none_and_enums_from_containers)
        assert cfg_dict.get("default_state") is None

    async def test_create_date_registers_in_inventory(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["date.test_app_vac"]

        await plugin.create_date(servent_id="vac", name="Vacation")

        entities = plugin.list_entities()
        assert len(entities) == 1
        entry = entities[0]
        assert entry["servent_id"] == "test_app-vac"
        assert entry["entity_type"] == "date"

    async def test_create_date_without_on_change_does_not_call_listen_state(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["date.test_app_d"]

        await plugin.create_date(servent_id="d", name="Date")

        mock_callbacks.listen_state.assert_not_called()

    async def test_create_date_with_on_change_calls_listen_state(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["date.test_app_d"]
        mock_callbacks.listen_state.return_value = ["cb_id_date"]

        async def on_change(new: datetime.date | None, old: datetime.date | None) -> None:
            pass

        await plugin.create_date(servent_id="d", name="Date", on_change=on_change)

        mock_callbacks.listen_state.assert_called_once()


# ---------------------------------------------------------------------------
# create_time: config wiring
# ---------------------------------------------------------------------------


class TestCreateTime:
    async def test_create_time_calls_create_entity(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["time.test_app_wake"]

        entity = await plugin.create_time(servent_id="wake", name="Wake-up Time")

        mock_hass.services.servents.create_entity.assert_called_once()
        assert isinstance(entity, ServEntTime)

    async def test_create_time_entity_type_in_payload(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["time.test_app_t"]

        await plugin.create_time(servent_id="t", name="Time")

        call_args = mock_hass.services.servents.create_entity.call_args
        cfg_dict = call_args.kwargs["entities"][0]
        assert cfg_dict["entity_type"] == "time"

    async def test_create_time_default_state_serialised_to_hh_mm_ss(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["time.test_app_t"]

        default = datetime.time(7, 30, 0)
        await plugin.create_time(servent_id="t", name="Time", default_state=default)

        call_args = mock_hass.services.servents.create_entity.call_args
        cfg_dict = call_args.kwargs["entities"][0]
        assert cfg_dict["default_state"] == "07:30:00"

    async def test_create_time_default_state_with_tz_strips_tzinfo(self) -> None:
        """Timezone info is stripped from time default because HA time is local/naive."""
        plugin, mock_hass, _, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["time.test_app_t"]

        default = datetime.time(9, 0, 0, tzinfo=_UTC)
        await plugin.create_time(servent_id="t", name="Time", default_state=default)

        call_args = mock_hass.services.servents.create_entity.call_args
        cfg_dict = call_args.kwargs["entities"][0]
        # Should be plain "09:00:00" without +00:00
        assert cfg_dict["default_state"] == "09:00:00"

    async def test_create_time_registers_in_inventory(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["time.test_app_wake"]

        await plugin.create_time(servent_id="wake", name="Wake-up Time")

        entities = plugin.list_entities()
        assert len(entities) == 1
        assert entities[0]["entity_type"] == "time"

    async def test_create_time_without_on_change_does_not_call_listen_state(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["time.test_app_t"]

        await plugin.create_time(servent_id="t", name="Time")

        mock_callbacks.listen_state.assert_not_called()

    async def test_create_time_with_on_change_calls_listen_state(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["time.test_app_t"]
        mock_callbacks.listen_state.return_value = ["cb_time_1"]

        async def on_change(new: datetime.time | None, old: datetime.time | None) -> None:
            pass

        await plugin.create_time(servent_id="t", name="Time", on_change=on_change)

        mock_callbacks.listen_state.assert_called_once()


# ---------------------------------------------------------------------------
# create_datetime: config wiring
# ---------------------------------------------------------------------------


class TestCreateDatetime:
    async def test_create_datetime_calls_create_entity(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["date_time.test_app_dt"]

        entity = await plugin.create_datetime(servent_id="dt", name="Datetime")

        mock_hass.services.servents.create_entity.assert_called_once()
        assert isinstance(entity, ServEntDatetime)

    async def test_create_datetime_entity_type_in_payload(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["date_time.test_app_dt"]

        await plugin.create_datetime(servent_id="dt", name="Datetime")

        call_args = mock_hass.services.servents.create_entity.call_args
        cfg_dict = call_args.kwargs["entities"][0]
        assert cfg_dict["entity_type"] == "date_time"

    async def test_create_datetime_aware_default_state_serialised(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["date_time.test_app_dt"]

        default = datetime.datetime(2026, 7, 2, 14, 30, 0, tzinfo=_UTC)
        await plugin.create_datetime(servent_id="dt", name="Datetime", default_state=default)

        call_args = mock_hass.services.servents.create_entity.call_args
        cfg_dict = call_args.kwargs["entities"][0]
        # Should be full ISO string with offset
        assert "2026-07-02" in cfg_dict["default_state"]
        assert "14:30:00" in cfg_dict["default_state"]

    async def test_create_datetime_naive_default_localised_to_app_tz(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin(tz=_EASTERN)
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["date_time.test_app_dt"]

        # Naive datetime — should be localised to Eastern time
        default = datetime.datetime(2026, 7, 2, 8, 0, 0)
        await plugin.create_datetime(servent_id="dt", name="Datetime", default_state=default)

        call_args = mock_hass.services.servents.create_entity.call_args
        cfg_dict = call_args.kwargs["entities"][0]
        # Should include timezone offset for Eastern time (not UTC/+00:00)
        assert "2026-07-02" in cfg_dict["default_state"]
        assert "+00:00" not in cfg_dict["default_state"]

    async def test_create_datetime_registers_in_inventory(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["date_time.test_app_dt"]

        await plugin.create_datetime(servent_id="dt", name="Datetime")

        entities = plugin.list_entities()
        assert len(entities) == 1
        assert entities[0]["entity_type"] == "date_time"

    async def test_create_datetime_without_on_change_does_not_call_listen_state(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["date_time.test_app_dt"]

        await plugin.create_datetime(servent_id="dt", name="Datetime")

        mock_callbacks.listen_state.assert_not_called()

    async def test_create_datetime_with_on_change_calls_listen_state(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["date_time.test_app_dt"]
        mock_callbacks.listen_state.return_value = ["cb_dt_1"]

        async def on_change(new: datetime.datetime | None, old: datetime.datetime | None) -> None:
            pass

        await plugin.create_datetime(servent_id="dt", name="Datetime", on_change=on_change)

        mock_callbacks.listen_state.assert_called_once()


# ---------------------------------------------------------------------------
# ServEntDate.get_state() typed parsing
# ---------------------------------------------------------------------------


class TestServEntDateGetState:
    def _make_entity(self, mock_hass: MagicMock, servent_id: str = "test_app-d") -> ServEntDate:
        config = DateConfig(servent_id=servent_id, name="Date")
        device_config = MagicMock()
        device_config.device_id = "test_app"
        return ServEntDate(mock_hass, servent_id, config, device_config)

    def test_get_state_from_iso_string(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = ["date.test_app_d"]
        mock_full_state = MagicMock()
        mock_full_state.state = "2026-07-02"
        mock_hass.get_full_state.return_value = mock_full_state

        result = entity.get_state()
        assert result == datetime.date(2026, 7, 2)
        assert isinstance(result, datetime.date)

    def test_get_state_from_datetime_object(self) -> None:
        """HA WS parser may return datetime when it parses a date string with context."""
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = ["date.test_app_d"]
        mock_full_state = MagicMock()
        # A datetime object — get_state should extract just the date part
        mock_full_state.state = datetime.datetime(2026, 7, 2, 0, 0, 0, tzinfo=_UTC)
        mock_hass.get_full_state.return_value = mock_full_state

        result = entity.get_state()
        assert result == datetime.date(2026, 7, 2)

    def test_get_state_returns_none_for_unknown(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = ["date.test_app_d"]
        mock_full_state = MagicMock()
        mock_full_state.state = "unknown"
        mock_hass.get_full_state.return_value = mock_full_state

        result = entity.get_state()
        assert result is None

    def test_get_state_returns_none_when_entity_not_found(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = []

        result = entity.get_state()
        assert result is None

    def test_get_state_returns_none_for_invalid_str(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = ["date.test_app_d"]
        mock_full_state = MagicMock()
        mock_full_state.state = "not-a-date"
        mock_hass.get_full_state.return_value = mock_full_state

        result = entity.get_state()
        assert result is None


# ---------------------------------------------------------------------------
# ServEntDate.set_to() typed serialisation
# ---------------------------------------------------------------------------


class TestServEntDateSetTo:
    def _make_entity(self, mock_hass: MagicMock) -> ServEntDate:
        config = DateConfig(servent_id="test_app-d", name="Date")
        device_config = MagicMock()
        device_config.device_id = "test_app"
        return ServEntDate(mock_hass, "test_app-d", config, device_config)

    async def test_set_to_serialises_date_to_iso_string(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_entity(mock_hass)

        await entity.set_to(datetime.date(2026, 7, 2))

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["state"] == "2026-07-02"
        assert call_kwargs["available"] is True

    async def test_set_to_datetime_raises_type_error(self) -> None:
        """Datetime is a subclass of date; set_to must reject it to avoid silent date-only serialisation."""
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)

        with pytest.raises(TypeError, match="not datetime"):
            await entity.set_to(datetime.datetime(2026, 7, 2, 8, 0, 0))  # type: ignore[arg-type]

    async def test_set_to_non_date_raises_type_error(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)

        with pytest.raises(TypeError, match=r"expects a datetime\.date"):
            await entity.set_to("2026-07-02")  # type: ignore[arg-type]

    async def test_set_to_restores_availability(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_entity(mock_hass)
        entity._is_unavailable = True

        await entity.set_to(datetime.date(2026, 7, 2))

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["available"] is True
        assert not entity.is_unavailable()


# ---------------------------------------------------------------------------
# ServEntTime.get_state() typed parsing
# ---------------------------------------------------------------------------


class TestServEntTimeGetState:
    def _make_entity(self, mock_hass: MagicMock, servent_id: str = "test_app-t") -> ServEntTime:
        config = TimeConfig(servent_id=servent_id, name="Time")
        device_config = MagicMock()
        device_config.device_id = "test_app"
        return ServEntTime(mock_hass, servent_id, config, device_config)

    def test_get_state_from_hh_mm_ss_string(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = ["time.test_app_t"]
        mock_full_state = MagicMock()
        mock_full_state.state = "07:30:00"
        mock_hass.get_full_state.return_value = mock_full_state

        result = entity.get_state()
        assert result == datetime.time(7, 30, 0)
        assert isinstance(result, datetime.time)

    def test_get_state_from_time_object(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = ["time.test_app_t"]
        mock_full_state = MagicMock()
        mock_full_state.state = datetime.time(7, 30, 0)
        mock_hass.get_full_state.return_value = mock_full_state

        result = entity.get_state()
        assert result == datetime.time(7, 30, 0)

    def test_get_state_returns_none_for_unknown(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = ["time.test_app_t"]
        mock_full_state = MagicMock()
        mock_full_state.state = "unknown"
        mock_hass.get_full_state.return_value = mock_full_state

        result = entity.get_state()
        assert result is None

    def test_get_state_returns_none_when_entity_not_found(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = []

        result = entity.get_state()
        assert result is None

    def test_get_state_returns_none_for_invalid_str(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = ["time.test_app_t"]
        mock_full_state = MagicMock()
        mock_full_state.state = "not-a-time"
        mock_hass.get_full_state.return_value = mock_full_state

        result = entity.get_state()
        assert result is None


# ---------------------------------------------------------------------------
# ServEntTime.set_to() typed serialisation
# ---------------------------------------------------------------------------


class TestServEntTimeSetTo:
    def _make_entity(self, mock_hass: MagicMock) -> ServEntTime:
        config = TimeConfig(servent_id="test_app-t", name="Time")
        device_config = MagicMock()
        device_config.device_id = "test_app"
        return ServEntTime(mock_hass, "test_app-t", config, device_config)

    async def test_set_to_serialises_time_to_hh_mm_ss(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_entity(mock_hass)

        await entity.set_to(datetime.time(7, 30, 0))

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["state"] == "07:30:00"
        assert call_kwargs["available"] is True

    async def test_set_to_strips_tzinfo_before_sending(self) -> None:
        """HA time entities are always local/naive; tz info must be stripped."""
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_entity(mock_hass)

        await entity.set_to(datetime.time(9, 0, 0, tzinfo=_UTC))

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        # No timezone offset in the serialised string
        assert call_kwargs["state"] == "09:00:00"
        assert "+" not in call_kwargs["state"]

    async def test_set_to_non_time_raises_type_error(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)

        with pytest.raises(TypeError, match=r"expects a datetime\.time"):
            await entity.set_to("07:30")  # type: ignore[arg-type]

    async def test_set_to_restores_availability(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_entity(mock_hass)
        entity._is_unavailable = True

        await entity.set_to(datetime.time(7, 30, 0))

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["available"] is True
        assert not entity.is_unavailable()


# ---------------------------------------------------------------------------
# ServEntDatetime.get_state() typed parsing
# ---------------------------------------------------------------------------


class TestServEntDatetimeGetState:
    def _make_entity(
        self,
        mock_hass: MagicMock,
        servent_id: str = "test_app-dt",
        tz: datetime.tzinfo | None = None,
    ) -> ServEntDatetime:
        config = DatetimeConfig(servent_id=servent_id, name="Datetime")
        device_config = MagicMock()
        device_config.device_id = "test_app"
        entity = ServEntDatetime(mock_hass, servent_id, config, device_config, tz=tz or _UTC)
        return entity

    def test_get_state_from_iso_string_with_tz(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = ["date_time.test_app_dt"]
        mock_full_state = MagicMock()
        mock_full_state.state = "2026-07-02T14:30:00+00:00"
        mock_hass.get_full_state.return_value = mock_full_state

        result = entity.get_state()
        assert result is not None
        assert result.year == 2026
        assert result.month == 7
        assert result.day == 2
        assert result.hour == 14
        assert result.minute == 30
        assert result.tzinfo is not None

    def test_get_state_from_aware_datetime_object(self) -> None:
        """HA WS parser returns tz-aware datetime objects for ISO strings with offset."""
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = ["date_time.test_app_dt"]
        mock_full_state = MagicMock()
        mock_full_state.state = datetime.datetime(2026, 7, 2, 14, 30, 0, tzinfo=_UTC)
        mock_hass.get_full_state.return_value = mock_full_state

        result = entity.get_state()
        assert result is not None
        assert result.tzinfo is not None

    def test_get_state_localises_naive_datetime(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass, tz=_EASTERN)

        mock_hass.get_entity_id_by_attribute.return_value = ["date_time.test_app_dt"]
        mock_full_state = MagicMock()
        # Naive datetime from state
        mock_full_state.state = datetime.datetime(2026, 7, 2, 8, 0, 0)
        mock_hass.get_full_state.return_value = mock_full_state

        result = entity.get_state()
        assert result is not None
        assert result.tzinfo is not None
        assert result.tzinfo == _EASTERN

    def test_get_state_returns_none_for_unknown(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = ["date_time.test_app_dt"]
        mock_full_state = MagicMock()
        mock_full_state.state = "unknown"
        mock_hass.get_full_state.return_value = mock_full_state

        result = entity.get_state()
        assert result is None

    def test_get_state_returns_none_when_entity_not_found(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = []

        result = entity.get_state()
        assert result is None

    def test_get_state_returns_none_for_invalid_str(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = ["date_time.test_app_dt"]
        mock_full_state = MagicMock()
        mock_full_state.state = "not-a-datetime"
        mock_hass.get_full_state.return_value = mock_full_state

        result = entity.get_state()
        assert result is None


# ---------------------------------------------------------------------------
# ServEntDatetime.set_to() typed serialisation
# ---------------------------------------------------------------------------


class TestServEntDatetimeSetTo:
    def _make_entity(
        self,
        mock_hass: MagicMock,
        tz: datetime.tzinfo | None = None,
    ) -> ServEntDatetime:
        config = DatetimeConfig(servent_id="test_app-dt", name="Datetime")
        device_config = MagicMock()
        device_config.device_id = "test_app"
        return ServEntDatetime(mock_hass, "test_app-dt", config, device_config, tz=tz or _UTC)

    async def test_set_to_aware_datetime_serialises_correctly(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_entity(mock_hass)

        dt = datetime.datetime(2026, 7, 2, 14, 30, 0, tzinfo=_UTC)
        await entity.set_to(dt)

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert "2026-07-02" in call_kwargs["state"]
        assert "14:30:00" in call_kwargs["state"]
        assert call_kwargs["available"] is True

    async def test_set_to_naive_datetime_localised_to_tz(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_entity(mock_hass, tz=_EASTERN)

        # Naive datetime — should be localised to Eastern
        dt = datetime.datetime(2026, 7, 2, 8, 0, 0)
        await entity.set_to(dt)

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        state_str: str = call_kwargs["state"]
        # Should contain timezone offset (not UTC +00:00 since we used Eastern)
        assert "2026-07-02" in state_str
        assert "08:00:00" in state_str
        assert "+00:00" not in state_str

    async def test_set_to_naive_datetime_falls_back_to_utc_when_no_tz(self) -> None:
        """When no tz is injected, naive datetimes should be localised to UTC."""
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        config = DatetimeConfig(servent_id="test_app-dt", name="Datetime")
        device_config = MagicMock()
        device_config.device_id = "test_app"
        entity = ServEntDatetime(mock_hass, "test_app-dt", config, device_config, tz=None)

        dt = datetime.datetime(2026, 7, 2, 8, 0, 0)
        await entity.set_to(dt)

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        # Should fall back to UTC offset
        assert "+00:00" in call_kwargs["state"]

    async def test_set_to_non_datetime_raises_type_error(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)

        with pytest.raises(TypeError, match=r"expects a datetime\.datetime"):
            await entity.set_to("2026-07-02T08:00:00")  # type: ignore[arg-type]

    async def test_set_to_restores_availability(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_entity(mock_hass)
        entity._is_unavailable = True

        await entity.set_to(datetime.datetime(2026, 7, 2, 8, 0, 0, tzinfo=_UTC))

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["available"] is True
        assert not entity.is_unavailable()


# ---------------------------------------------------------------------------
# on_change typed callbacks for each entity type
# ---------------------------------------------------------------------------


class TestServEntDateOnChange:
    async def test_on_change_receives_date_values(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["date.test_app_d"]

        captured_callback: Any = None

        def capture(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            nonlocal captured_callback
            captured_callback = callback
            return ["date_cb_1"]

        mock_callbacks.listen_state.side_effect = capture

        received: list[tuple[Any, Any]] = []

        async def on_change(new: datetime.date | None, old: datetime.date | None) -> None:
            received.append((new, old))

        await plugin.create_date(servent_id="d", name="Date", on_change=on_change)

        assert captured_callback is not None
        await _invoke_as_listen_state_would(captured_callback, old="2026-07-01", new="2026-07-02")

        assert len(received) == 1
        new_val, old_val = received[0]
        assert new_val == datetime.date(2026, 7, 2)
        assert old_val == datetime.date(2026, 7, 1)

    async def test_on_change_receives_none_for_unknown_new(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["date.test_app_d"]

        captured_callback: Any = None

        def capture(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            nonlocal captured_callback
            captured_callback = callback
            return ["date_cb_2"]

        mock_callbacks.listen_state.side_effect = capture

        received: list[tuple[Any, Any]] = []

        async def on_change(new: datetime.date | None, old: datetime.date | None) -> None:
            received.append((new, old))

        await plugin.create_date(servent_id="d", name="Date", on_change=on_change)

        await _invoke_as_listen_state_would(captured_callback, old="2026-07-01", new="unknown")

        new_val, old_val = received[0]
        assert new_val is None
        assert old_val == datetime.date(2026, 7, 1)

    async def test_on_change_receives_none_for_none_old(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["date.test_app_d"]

        captured_callback: Any = None

        def capture(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            nonlocal captured_callback
            captured_callback = callback
            return ["date_cb_3"]

        mock_callbacks.listen_state.side_effect = capture

        received: list[tuple[Any, Any]] = []

        async def on_change(new: datetime.date | None, old: datetime.date | None) -> None:
            received.append((new, old))

        await plugin.create_date(servent_id="d", name="Date", on_change=on_change)

        await _invoke_as_listen_state_would(captured_callback, old=None, new="2026-07-02")

        new_val, old_val = received[0]
        assert new_val == datetime.date(2026, 7, 2)
        assert old_val is None


class TestServEntTimeOnChange:
    async def test_on_change_receives_time_values(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["time.test_app_t"]

        captured_callback: Any = None

        def capture(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            nonlocal captured_callback
            captured_callback = callback
            return ["time_cb_1"]

        mock_callbacks.listen_state.side_effect = capture

        received: list[tuple[Any, Any]] = []

        async def on_change(new: datetime.time | None, old: datetime.time | None) -> None:
            received.append((new, old))

        await plugin.create_time(servent_id="t", name="Time", on_change=on_change)

        assert captured_callback is not None
        await _invoke_as_listen_state_would(captured_callback, old="07:00:00", new="07:30:00")

        assert len(received) == 1
        new_val, old_val = received[0]
        assert new_val == datetime.time(7, 30, 0)
        assert old_val == datetime.time(7, 0, 0)

    async def test_on_change_receives_none_for_unknown(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["time.test_app_t"]

        captured_callback: Any = None

        def capture(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            nonlocal captured_callback
            captured_callback = callback
            return ["time_cb_2"]

        mock_callbacks.listen_state.side_effect = capture

        received: list[tuple[Any, Any]] = []

        async def on_change(new: datetime.time | None, old: datetime.time | None) -> None:
            received.append((new, old))

        await plugin.create_time(servent_id="t", name="Time", on_change=on_change)

        await _invoke_as_listen_state_would(captured_callback, old="07:00:00", new="unknown")

        new_val, old_val = received[0]
        assert new_val is None
        assert old_val == datetime.time(7, 0, 0)


class TestServEntDatetimeOnChange:
    async def test_on_change_receives_aware_datetime_values(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["date_time.test_app_dt"]

        captured_callback: Any = None

        def capture(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            nonlocal captured_callback
            captured_callback = callback
            return ["dt_cb_1"]

        mock_callbacks.listen_state.side_effect = capture

        received: list[tuple[Any, Any]] = []

        async def on_change(new: datetime.datetime | None, old: datetime.datetime | None) -> None:
            received.append((new, old))

        await plugin.create_datetime(servent_id="dt", name="Datetime", on_change=on_change)

        assert captured_callback is not None

        old_dt = datetime.datetime(2026, 7, 1, 8, 0, 0, tzinfo=_UTC)
        new_dt = datetime.datetime(2026, 7, 2, 14, 30, 0, tzinfo=_UTC)
        await _invoke_as_listen_state_would(captured_callback, old=old_dt, new=new_dt)

        assert len(received) == 1
        new_val, old_val = received[0]
        assert new_val is not None
        assert old_val is not None
        assert new_val.tzinfo is not None
        assert old_val.tzinfo is not None

    async def test_on_change_receives_none_for_unknown(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["date_time.test_app_dt"]

        captured_callback: Any = None

        def capture(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            nonlocal captured_callback
            captured_callback = callback
            return ["dt_cb_2"]

        mock_callbacks.listen_state.side_effect = capture

        received: list[tuple[Any, Any]] = []

        async def on_change(new: datetime.datetime | None, old: datetime.datetime | None) -> None:
            received.append((new, old))

        await plugin.create_datetime(servent_id="dt", name="Datetime", on_change=on_change)

        old_dt = datetime.datetime(2026, 7, 1, 8, 0, 0, tzinfo=_UTC)
        await _invoke_as_listen_state_would(captured_callback, old=old_dt, new="unknown")

        new_val, old_val = received[0]
        assert new_val is None
        assert old_val is not None


# ---------------------------------------------------------------------------
# Availability inheritance (set_unavailable / set_available)
# ---------------------------------------------------------------------------


class TestServEntDatetimeAvailability:
    def _make_entity(self, mock_hass: MagicMock) -> ServEntDatetime:
        config = DatetimeConfig(servent_id="test_app-dt", name="Datetime")
        device_config = MagicMock()
        device_config.device_id = "test_app"
        return ServEntDatetime(mock_hass, "test_app-dt", config, device_config, tz=_UTC)

    async def test_set_unavailable_marks_entity_unavailable(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_entity(mock_hass)

        await entity.set_unavailable()

        assert entity.is_unavailable() is True
        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["available"] is False

    async def test_set_available_clears_unavailable_flag(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_entity(mock_hass)
        entity._is_unavailable = True

        await entity.set_available()

        assert entity.is_unavailable() is False

    async def test_set_to_clears_unavailable_flag(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_entity(mock_hass)
        entity._is_unavailable = True

        await entity.set_to(datetime.datetime(2026, 7, 2, 8, 0, 0, tzinfo=_UTC))

        assert not entity.is_unavailable()


class TestServEntDateAvailability:
    def _make_entity(self, mock_hass: MagicMock) -> ServEntDate:
        config = DateConfig(servent_id="test_app-d", name="Date")
        device_config = MagicMock()
        device_config.device_id = "test_app"
        return ServEntDate(mock_hass, "test_app-d", config, device_config)

    async def test_set_unavailable_marks_entity_unavailable(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_entity(mock_hass)

        await entity.set_unavailable()

        assert entity.is_unavailable() is True

    async def test_set_to_clears_unavailable_flag(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_entity(mock_hass)
        entity._is_unavailable = True

        await entity.set_to(datetime.date(2026, 7, 2))

        assert not entity.is_unavailable()


class TestServEntTimeAvailability:
    def _make_entity(self, mock_hass: MagicMock) -> ServEntTime:
        config = TimeConfig(servent_id="test_app-t", name="Time")
        device_config = MagicMock()
        device_config.device_id = "test_app"
        return ServEntTime(mock_hass, "test_app-t", config, device_config)

    async def test_set_unavailable_marks_entity_unavailable(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_entity(mock_hass)

        await entity.set_unavailable()

        assert entity.is_unavailable() is True

    async def test_set_to_clears_unavailable_flag(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_entity(mock_hass)
        entity._is_unavailable = True

        await entity.set_to(datetime.time(7, 30, 0))

        assert not entity.is_unavailable()
