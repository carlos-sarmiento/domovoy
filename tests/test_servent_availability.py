"""Tests for availability control + auto-unavailable on app failure.

Two layers:

- Wrapper-level: ``set_unavailable`` / ``set_available`` roundtrip, ``set_to``
  auto-restore, and the ``update_state`` payload each produces.
- Engine-level: the lifecycle hook that marks an app's owned entities
  unavailable when the app enters FAILED/TERMINATED, including the per-entity
  opt-out and HA-down tolerance, plus the reload round-trip.
"""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.core.app_infra import AppStatus
from domovoy.core.engine.engine import AppEngine
from domovoy.plugins.servents import ExtraConfig, ServentsPlugin
from domovoy.plugins.servents.entities import ServEntSensor

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_hass_mock() -> MagicMock:
    """Build a hass plugin mock whose update_state is an awaitable AsyncMock."""
    mock_hass = MagicMock()
    mock_hass.services.servents.update_state = AsyncMock()
    return mock_hass


def _make_sensor(mock_hass: MagicMock, servent_id: str = "app-sensor") -> ServEntSensor:
    config = MagicMock()
    config.servent_id = servent_id
    config.name = "Sensor"
    device_config = MagicMock()
    device_config.device_id = "app"
    return ServEntSensor(mock_hass, servent_id, config, device_config)


def _make_servents_plugin() -> tuple[ServentsPlugin, MagicMock]:
    wrapper = MagicMock()
    wrapper.get_app_name_for_logs.return_value = "test_app"
    wrapper.logger = MagicMock()
    wrapper.status = AppStatus.RUNNING

    plugin = ServentsPlugin("servents", wrapper)

    mock_hass = _make_hass_mock()
    mock_callbacks = MagicMock()
    mock_meta = MagicMock()
    mock_meta.get_app_name.return_value = "test_app"
    mock_meta.get_module_name.return_value = "test_module"
    mock_meta.get_class_name.return_value = "TestClass"

    plugin_for_test = cast("Any", plugin)
    plugin_for_test._ServentsPlugin__hass = mock_hass
    plugin_for_test._ServentsPlugin__callbacks = mock_callbacks
    plugin_for_test._ServentsPlugin__meta = mock_meta

    plugin.post_prepare()
    return plugin, mock_hass


# ---------------------------------------------------------------------------
# Wrapper-level: set_unavailable / set_available / set_to restore
# ---------------------------------------------------------------------------


class TestWrapperAvailability:
    async def test_defaults_available_and_opt_in(self) -> None:
        sensor = _make_sensor(_make_hass_mock())
        assert sensor.is_unavailable() is False
        assert sensor.auto_unavailable is True

    async def test_set_unavailable_sends_available_false(self) -> None:
        mock_hass = _make_hass_mock()
        sensor = _make_sensor(mock_hass, "app-temp")

        await sensor.set_unavailable()

        mock_hass.services.servents.update_state.assert_awaited_once_with(
            servent_id="app-temp",
            available=False,
        )
        assert sensor.is_unavailable() is True

    async def test_set_available_sends_available_true(self) -> None:
        mock_hass = _make_hass_mock()
        sensor = _make_sensor(mock_hass, "app-temp")
        await sensor.set_unavailable()
        mock_hass.services.servents.update_state.reset_mock()

        await sensor.set_available()

        mock_hass.services.servents.update_state.assert_awaited_once_with(
            servent_id="app-temp",
            available=True,
        )
        assert sensor.is_unavailable() is False

    async def test_set_to_restores_availability(self) -> None:
        mock_hass = _make_hass_mock()
        sensor = _make_sensor(mock_hass, "app-temp")
        await sensor.set_unavailable()
        assert sensor.is_unavailable() is True
        mock_hass.services.servents.update_state.reset_mock()

        # A state write must carry available=True and clear the unavailable flag.
        await sensor.set_to(72.5)

        mock_hass.services.servents.update_state.assert_awaited_once()
        _, kwargs = mock_hass.services.servents.update_state.await_args
        assert kwargs["servent_id"] == "app-temp"
        assert kwargs["state"] == 72.5
        assert kwargs["available"] is True
        assert sensor.is_unavailable() is False

    async def test_unavailable_then_available_roundtrip(self) -> None:
        mock_hass = _make_hass_mock()
        sensor = _make_sensor(mock_hass)

        await sensor.set_unavailable()
        assert sensor.is_unavailable() is True
        await sensor.set_available()
        assert sensor.is_unavailable() is False
        await sensor.set_unavailable()
        assert sensor.is_unavailable() is True


# ---------------------------------------------------------------------------
# Plugin-level: per-entity opt-out plumbing + inventory access
# ---------------------------------------------------------------------------


class TestPluginOptOut:
    def test_register_default_is_opt_in(self) -> None:
        plugin, mock_hass = _make_servents_plugin()
        sensor = _make_sensor(mock_hass)
        plugin._register_entity(sensor)
        assert plugin.get_owned_entities() == [sensor]
        assert sensor.auto_unavailable is True

    def test_register_opt_out_via_creation_config(self) -> None:
        plugin, mock_hass = _make_servents_plugin()
        sensor = _make_sensor(mock_hass)
        plugin._register_entity(sensor, ExtraConfig(auto_unavailable=False))
        assert sensor.auto_unavailable is False

    def test_get_owned_entities_before_post_prepare(self) -> None:
        # get_owned_entities must be safe even if the inventory dict is absent.
        wrapper = MagicMock()
        plugin = ServentsPlugin("servents", wrapper)
        assert plugin.get_owned_entities() == []


# ---------------------------------------------------------------------------
# Engine-level lifecycle hook: __mark_app_entities_unavailable
# ---------------------------------------------------------------------------


def _bare_engine(hass_core: Any) -> AppEngine:
    engine = AppEngine.__new__(AppEngine)
    setattr(engine, "_AppEngine__hass_core", hass_core)  # noqa: B010
    return engine


def _wrapper_with_entities(entities: list[Any]) -> MagicMock:
    wrapper = MagicMock()
    wrapper.get_app_name_for_logs.return_value = "Fake.fake"
    wrapper.logger = MagicMock()
    servents_plugin = MagicMock()
    servents_plugin.get_owned_entities.return_value = entities
    wrapper.get_plugin.return_value = servents_plugin
    return wrapper


async def _mark(engine: AppEngine, wrapper: Any) -> None:
    await engine._AppEngine__mark_app_entities_unavailable(wrapper)  # type: ignore[attr-defined]


class TestEngineLifecycleHook:
    async def test_marks_owned_entities_unavailable(self) -> None:
        hass_core = MagicMock()
        hass_core.is_connected.return_value = True
        hass_core.call_service = AsyncMock()
        engine = _bare_engine(hass_core)

        s1 = _make_sensor(_make_hass_mock(), "fake-a")
        s2 = _make_sensor(_make_hass_mock(), "fake-b")
        wrapper = _wrapper_with_entities([s1, s2])

        await _mark(engine, wrapper)

        assert hass_core.call_service.await_count == 2
        sent_ids = {call.kwargs["service_data"]["servent_id"] for call in hass_core.call_service.await_args_list}
        assert sent_ids == {"fake-a", "fake-b"}
        for call in hass_core.call_service.await_args_list:
            assert call.kwargs["domain"] == "servents"
            assert call.kwargs["service"] == "update_state"
            assert call.kwargs["service_data"]["available"] is False
        assert s1.is_unavailable() is True
        assert s2.is_unavailable() is True

    async def test_opt_out_entity_is_skipped(self) -> None:
        hass_core = MagicMock()
        hass_core.is_connected.return_value = True
        hass_core.call_service = AsyncMock()
        engine = _bare_engine(hass_core)

        kept = _make_sensor(_make_hass_mock(), "fake-kept")
        kept.auto_unavailable = False
        flagged = _make_sensor(_make_hass_mock(), "fake-flagged")
        wrapper = _wrapper_with_entities([kept, flagged])

        await _mark(engine, wrapper)

        assert hass_core.call_service.await_count == 1
        assert hass_core.call_service.await_args.kwargs["service_data"]["servent_id"] == "fake-flagged"
        assert kept.is_unavailable() is False
        assert flagged.is_unavailable() is True

    async def test_already_unavailable_entity_is_skipped(self) -> None:
        hass_core = MagicMock()
        hass_core.is_connected.return_value = True
        hass_core.call_service = AsyncMock()
        engine = _bare_engine(hass_core)

        s = _make_sensor(_make_hass_mock(), "fake-a")
        s._is_unavailable = True  # already flagged
        wrapper = _wrapper_with_entities([s])

        await _mark(engine, wrapper)

        hass_core.call_service.assert_not_awaited()

    async def test_no_hass_core_is_noop(self) -> None:
        engine = _bare_engine(None)
        s = _make_sensor(_make_hass_mock(), "fake-a")
        wrapper = _wrapper_with_entities([s])

        # Must not raise and must not touch the entity.
        await _mark(engine, wrapper)
        assert s.is_unavailable() is False

    async def test_ha_disconnected_skips_without_raising(self) -> None:
        hass_core = MagicMock()
        hass_core.is_connected.return_value = False
        hass_core.call_service = AsyncMock()
        engine = _bare_engine(hass_core)

        s = _make_sensor(_make_hass_mock(), "fake-a")
        wrapper = _wrapper_with_entities([s])

        await _mark(engine, wrapper)

        hass_core.call_service.assert_not_awaited()
        assert s.is_unavailable() is False
        wrapper.logger.debug.assert_called()

    async def test_call_service_failure_is_swallowed(self) -> None:
        hass_core = MagicMock()
        hass_core.is_connected.return_value = True
        hass_core.call_service = AsyncMock(side_effect=RuntimeError("HA is down"))
        engine = _bare_engine(hass_core)

        s = _make_sensor(_make_hass_mock(), "fake-a")
        wrapper = _wrapper_with_entities([s])

        # Must not raise — a dead HA connection cannot stall app termination.
        await _mark(engine, wrapper)

        wrapper.logger.warning.assert_called()
        # The write failed, so the wrapper must NOT claim it is unavailable.
        assert s.is_unavailable() is False

    async def test_no_servents_plugin_is_noop(self) -> None:
        hass_core = MagicMock()
        hass_core.is_connected.return_value = True
        hass_core.call_service = AsyncMock()
        engine = _bare_engine(hass_core)

        wrapper = MagicMock()
        wrapper.get_plugin.return_value = None

        await _mark(engine, wrapper)
        hass_core.call_service.assert_not_awaited()


# ---------------------------------------------------------------------------
# Reload round-trip: a restarted app that re-reports state comes back available.
# ---------------------------------------------------------------------------


class TestReloadRoundTrip:
    async def test_reload_restores_availability_via_set_to(self) -> None:
        # Simulate: app fails -> engine flags entity unavailable -> app restarts
        # and re-reports state in initialize() -> availability restored.
        mock_hass = _make_hass_mock()
        sensor = _make_sensor(mock_hass, "app-temp")

        # 1. Engine-side flag (as __mark_app_entities_unavailable would do it).
        await sensor.set_unavailable()
        assert sensor.is_unavailable() is True

        # 2. Restarted app re-reports state.
        await sensor.set_to(21.0)

        # Availability is back on, no permanent strand.
        assert sensor.is_unavailable() is False
        last_kwargs = mock_hass.services.servents.update_state.await_args.kwargs
        assert last_kwargs["available"] is True


# ---------------------------------------------------------------------------
# Controllable entities inherit availability behavior through the shared base.
# ---------------------------------------------------------------------------


class TestControllableAvailability:
    def _make_light(self, mock_hass: MagicMock) -> Any:
        from domovoy.plugins.servents.controllable import LightConfig
        from domovoy.plugins.servents.entities import ServEntLight

        config = LightConfig(servent_id="app-lamp", name="Lamp", supports_brightness=True)
        return ServEntLight(
            mock_hass,
            "app-lamp",
            config,
            MagicMock(),
            on_command=lambda _c: None,
            logger=MagicMock(),
        )

    async def test_set_unavailable_works_on_controllable(self) -> None:
        mock_hass = _make_hass_mock()
        light = self._make_light(mock_hass)

        await light.set_unavailable()

        mock_hass.services.servents.update_state.assert_awaited_once_with(
            servent_id="app-lamp",
            available=False,
        )
        assert light.is_unavailable() is True

    async def test_report_restores_availability(self) -> None:
        mock_hass = _make_hass_mock()
        light = self._make_light(mock_hass)
        await light.set_unavailable()
        assert light.is_unavailable() is True
        mock_hass.services.servents.update_state.reset_mock()

        # report() routes through the base set_to, which sends available=True.
        await light.report(state=True, brightness=128)

        assert light.is_unavailable() is False
        kwargs = mock_hass.services.servents.update_state.await_args.kwargs
        assert kwargs["available"] is True


# ---------------------------------------------------------------------------
# Attribute-only updates and merge semantics
# ---------------------------------------------------------------------------


class TestAttributeUpdates:
    """Test set_attributes() for attribute-only updates and merge_attributes flag."""

    async def test_set_attributes_sends_attributes_without_state(self) -> None:
        """Test that set_attributes() sends attributes without a state key."""
        mock_hass = _make_hass_mock()
        sensor = _make_sensor(mock_hass, "test_sensor")

        # Call set_attributes
        await sensor.set_attributes({"forecast": [1, 2, 3], "confidence": 0.9})

        # Verify the service call payload omits 'state' and 'available'
        mock_hass.services.servents.update_state.assert_awaited_once_with(
            servent_id="test_sensor",
            attributes={"forecast": [1, 2, 3], "confidence": 0.9},
        )

    async def test_set_to_with_merge_attributes_true(self) -> None:
        """Test that set_to() with merge_attributes=True sends both state and attributes."""
        mock_hass = _make_hass_mock()
        sensor = _make_sensor(mock_hass, "test_sensor")

        # Call set_to with merge_attributes=True
        await sensor.set_to(100, attributes={"new_attr": "value"}, merge_attributes=True)

        # Verify payload includes merge flag
        kwargs = mock_hass.services.servents.update_state.await_args.kwargs
        assert kwargs["servent_id"] == "test_sensor"
        assert kwargs["state"] == 100
        assert kwargs["attributes"] == {"new_attr": "value"}
        assert kwargs["available"] is True
        assert kwargs.get("merge_attributes") is True

    async def test_switch_set_attributes(self) -> None:
        """Test that set_attributes works on ServEntSwitch."""
        from domovoy.plugins.servents.entities import ServEntSwitch

        mock_hass = _make_hass_mock()
        config = MagicMock()
        config.servent_id = "test_switch"
        config.name = "Test"
        device_config = MagicMock()
        device_config.device_id = "app"
        switch = ServEntSwitch(mock_hass, "test_switch", config, device_config)

        await switch.set_attributes({"last_toggled": "2026-07-03T10:00:00"})

        kwargs = mock_hass.services.servents.update_state.await_args.kwargs
        assert kwargs["attributes"] == {"last_toggled": "2026-07-03T10:00:00"}
        assert "state" not in kwargs
        assert "available" not in kwargs

    async def test_number_set_attributes_with_merge(self) -> None:
        """Test that set_to with merge_attributes works on ServEntNumber."""
        from domovoy.plugins.servents.entities import ServEntNumber

        mock_hass = _make_hass_mock()
        config = MagicMock()
        config.servent_id = "test_number"
        config.name = "Test"
        device_config = MagicMock()
        device_config.device_id = "app"
        number = ServEntNumber(mock_hass, "test_number", config, device_config)

        await number.set_to(42.5, attributes={"unit": "C"}, merge_attributes=True)

        kwargs = mock_hass.services.servents.update_state.await_args.kwargs
        assert kwargs["state"] == 42.5
        assert kwargs["attributes"] == {"unit": "C"}
        assert kwargs.get("merge_attributes") is True

    async def test_select_set_attributes(self) -> None:
        """Test that set_attributes works on ServEntSelect."""
        from domovoy.plugins.servents.entities import ServEntSelect

        mock_hass = _make_hass_mock()
        config = MagicMock()
        config.servent_id = "test_select"
        config.name = "Test"
        device_config = MagicMock()
        device_config.device_id = "app"
        select = ServEntSelect(mock_hass, "test_select", config, device_config)

        await select.set_attributes({"last_changed_by": "user"})

        kwargs = mock_hass.services.servents.update_state.await_args.kwargs
        assert kwargs["attributes"] == {"last_changed_by": "user"}
        assert "state" not in kwargs
        assert "available" not in kwargs


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
