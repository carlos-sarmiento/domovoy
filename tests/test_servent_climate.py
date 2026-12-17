"""Tests for controllable climate/thermostat servent (command/ack protocol).

Climate extends the command/ack protocol unchanged. These tests cover:

- config validation combos (single vs range target temperature mutual exclusion,
  hvac-mode validation, min/max ordering, temperature unit),
- command parsing incl. partial intent + unknown-key tolerance,
- report() state/attribute split (hvac_mode -> state, everything else -> attributes),
- ack timeout + out-of-band report,
- on_command exception leaves entity state untouched,
- inventory tracking + availability inheritance from the shared base.
"""

from __future__ import annotations

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.core.app_infra import AppStatus
from domovoy.plugins.servents import ServentsPlugin
from domovoy.plugins.servents.controllable import (
    SERVENT_ENTITY_COMMAND_EVENT,
    ClimateCommand,
    ClimateConfig,
    ControllableEntityType,
)
from domovoy.plugins.servents.entities import ServEntClimate
from domovoy.plugins.servents.exceptions import ServentInvalidConfigurationError


def _make_servents_plugin() -> tuple[ServentsPlugin, MagicMock, MagicMock, MagicMock]:
    """Create a ServentsPlugin with mocked dependencies for testing."""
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

    plugin_for_test = cast("Any", plugin)
    plugin_for_test._ServentsPlugin__hass = mock_hass
    plugin_for_test._ServentsPlugin__callbacks = mock_callbacks
    plugin_for_test._ServentsPlugin__meta = mock_meta

    plugin.post_prepare()

    return plugin, mock_hass, mock_callbacks, mock_meta


def _setup_creation_mocks(mock_hass: MagicMock) -> None:
    mock_hass.services.servents.create_entity = AsyncMock()
    mock_hass.services.servents.update_state = AsyncMock()
    mock_hass.get_entity_id_by_attribute.return_value = ["climate.test_entity"]


async def _create_climate_with_captured_listener(
    *,
    optimistic: bool = False,
    ack_timeout: float = 30.0,
    on_command: Any = None,
    **create_kwargs: Any,
) -> tuple[ServEntClimate, Any, MagicMock, MagicMock]:
    """Create a climate entity and capture the registered command listener."""
    plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
    _setup_creation_mocks(mock_hass)

    captured: dict[str, Any] = {}

    def capture_listen_event(event: str, callback: Any, **kwargs: Any) -> str:
        captured["callback"] = callback
        return "cb_captured"

    mock_callbacks.listen_event.side_effect = capture_listen_event

    if on_command is None:

        async def _default_on_command(command: ClimateCommand) -> None: ...

        on_command = _default_on_command

    climate = await plugin.create_climate(
        servent_id="thermostat",
        name="Office Heater",
        on_command=on_command,
        optimistic=optimistic,
        ack_timeout=ack_timeout,
        **create_kwargs,
    )
    wrapper_logger = cast("MagicMock", cast("Any", plugin)._wrapper.logger)
    return climate, captured["callback"], mock_hass, wrapper_logger


# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------


class TestClimateConfigValidation:
    def test_single_target_default_is_valid(self) -> None:
        cfg = ClimateConfig(servent_id="x", name="X")
        assert cfg.supports_target_temperature is True
        assert cfg.supports_target_temperature_range is False

    def test_range_target_is_valid(self) -> None:
        cfg = ClimateConfig(
            servent_id="x",
            name="X",
            supports_target_temperature=False,
            supports_target_temperature_range=True,
        )
        assert cfg.supports_target_temperature_range is True

    def test_both_target_modes_raises(self) -> None:
        with pytest.raises(ValueError, match="cannot support both"):
            ClimateConfig(
                servent_id="x",
                name="X",
                supports_target_temperature=True,
                supports_target_temperature_range=True,
            )

    def test_neither_target_mode_raises(self) -> None:
        with pytest.raises(ValueError, match="must support either"):
            ClimateConfig(
                servent_id="x",
                name="X",
                supports_target_temperature=False,
                supports_target_temperature_range=False,
            )

    def test_unknown_hvac_mode_raises(self) -> None:
        with pytest.raises(ValueError, match="Unknown hvac_modes"):
            ClimateConfig(servent_id="x", name="X", hvac_modes=["heat", "nonsense"])

    def test_off_is_always_included_in_hvac_modes(self) -> None:
        cfg = ClimateConfig(servent_id="x", name="X", hvac_modes=["heat", "cool"])
        assert cfg.hvac_modes is not None
        assert cfg.hvac_modes[0] == "off"
        assert set(cfg.hvac_modes) == {"off", "heat", "cool"}

    def test_off_not_duplicated(self) -> None:
        cfg = ClimateConfig(servent_id="x", name="X", hvac_modes=["off", "heat"])
        assert cfg.hvac_modes == ["off", "heat"]

    def test_min_ge_max_raises(self) -> None:
        with pytest.raises(ValueError, match="must be strictly less than"):
            ClimateConfig(servent_id="x", name="X", min_temp=25, max_temp=15)

    def test_min_equal_max_raises(self) -> None:
        with pytest.raises(ValueError, match="must be strictly less than"):
            ClimateConfig(servent_id="x", name="X", min_temp=20, max_temp=20)

    def test_valid_min_max(self) -> None:
        cfg = ClimateConfig(servent_id="x", name="X", min_temp=15, max_temp=25, temp_step=0.5)
        assert cfg.min_temp == 15
        assert cfg.max_temp == 25

    def test_bad_temperature_unit_raises(self) -> None:
        # temperature_unit is a Literal["C", "F"]; serde/beartype rejects any
        # other value at construction time.
        with pytest.raises(Exception):  # noqa: B017, PT011
            ClimateConfig(servent_id="x", name="X", temperature_unit="K")  # type: ignore[arg-type]

    def test_create_climate_wraps_config_error_as_domovoy_type(self) -> None:
        async def run() -> None:
            plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
            _setup_creation_mocks(mock_hass)
            mock_callbacks.listen_event.return_value = "cb"
            with pytest.raises(ServentInvalidConfigurationError):
                await plugin.create_climate(
                    servent_id="t",
                    name="T",
                    on_command=lambda _c: None,
                    supports_target_temperature=True,
                    supports_target_temperature_range=True,
                )

        asyncio.run(run())


# ---------------------------------------------------------------------------
# Wire shape / feature-flag mirroring
# ---------------------------------------------------------------------------


class TestClimateConfigWireShape:
    def test_wire_shape_mirrors_feature_flags(self) -> None:
        from serde import to_dict

        from domovoy.core.utils import strip_none_and_enums_from_containers

        cfg = ClimateConfig(
            servent_id="c",
            name="C",
            hvac_modes=["heat", "cool"],
            min_temp=10,
            max_temp=30,
            temp_step=0.5,
            fan_modes=["low", "high"],
            preset_modes=["eco"],
            swing_modes=["on", "off"],
            temperature_unit="F",
        )
        d = strip_none_and_enums_from_containers(to_dict(cfg))
        assert d["entity_type"] == "climate"
        assert d["hvac_modes"] == ["off", "heat", "cool"]
        assert d["supports_target_temperature"] is True
        assert d["supports_target_temperature_range"] is False
        assert d["min_temp"] == 10
        assert d["max_temp"] == 30
        assert d["temp_step"] == 0.5
        assert d["fan_modes"] == ["low", "high"]
        assert d["preset_modes"] == ["eco"]
        assert d["swing_modes"] == ["on", "off"]
        assert d["temperature_unit"] == "F"

    def test_wire_shape_range_mode(self) -> None:
        from serde import to_dict

        from domovoy.core.utils import strip_none_and_enums_from_containers

        cfg = ClimateConfig(
            servent_id="c",
            name="C",
            supports_target_temperature=False,
            supports_target_temperature_range=True,
        )
        d = strip_none_and_enums_from_containers(to_dict(cfg))
        assert d["supports_target_temperature"] is False
        assert d["supports_target_temperature_range"] is True
        # unset optional pickers are stripped
        assert "fan_modes" not in d
        assert "swing_modes" not in d


# ---------------------------------------------------------------------------
# Command dataclass parsing
# ---------------------------------------------------------------------------


class TestClimateCommand:
    def test_partial_intent_hvac_mode_only(self) -> None:
        cmd = ClimateCommand.from_event_data({"hvac_mode": "heat"})
        assert cmd.hvac_mode == "heat"
        assert cmd.target_temperature is None
        assert not cmd.is_empty()

    def test_partial_intent_target_temperature_only(self) -> None:
        cmd = ClimateCommand.from_event_data({"target_temperature": 21.5})
        assert cmd.target_temperature == 21.5
        assert cmd.hvac_mode is None

    def test_range_setpoints(self) -> None:
        cmd = ClimateCommand.from_event_data(
            {"target_temp_low": 18.0, "target_temp_high": 24.0},
        )
        assert cmd.target_temp_low == 18.0
        assert cmd.target_temp_high == 24.0

    def test_all_fields(self) -> None:
        cmd = ClimateCommand.from_event_data(
            {
                "hvac_mode": "heat_cool",
                "target_temp_low": 18.0,
                "target_temp_high": 24.0,
                "fan_mode": "auto",
                "preset_mode": "eco",
                "swing_mode": "vertical",
            },
        )
        assert cmd.hvac_mode == "heat_cool"
        assert cmd.fan_mode == "auto"
        assert cmd.preset_mode == "eco"
        assert cmd.swing_mode == "vertical"

    def test_unknown_keys_ignored(self) -> None:
        cmd = ClimateCommand.from_event_data(
            {"hvac_mode": "cool", "aux_heat": True, "humidity": 40},
        )
        assert cmd.hvac_mode == "cool"

    def test_empty_command(self) -> None:
        assert ClimateCommand().is_empty()
        assert ClimateCommand.from_event_data({}).is_empty()

    def test_command_is_frozen(self) -> None:
        cmd = ClimateCommand(hvac_mode="heat")
        with pytest.raises(Exception):  # noqa: B017, PT011
            cmd.hvac_mode = "cool"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Entity creation + listener wiring
# ---------------------------------------------------------------------------


class TestClimateCreation:
    async def test_create_climate_sends_payload_and_registers_listener(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        _setup_creation_mocks(mock_hass)
        mock_callbacks.listen_event.return_value = "cb_climate_1"

        async def on_command(command: ClimateCommand) -> None: ...

        climate = await plugin.create_climate(
            servent_id="office_heat",
            name="Office Heater",
            on_command=on_command,
            hvac_modes=["heat"],
            min_temp=15,
            max_temp=25,
            temp_step=0.5,
        )

        assert isinstance(climate, ServEntClimate)
        assert climate.entity_config.servent_id == "test_app-office_heat"
        assert climate.type == ControllableEntityType.CLIMATE
        assert climate.listener_id == "cb_climate_1"

        payload = mock_hass.services.servents.create_entity.call_args.kwargs["entities"][0]
        assert payload["entity_type"] == "climate"
        assert payload["hvac_modes"] == ["off", "heat"]
        assert payload["supports_target_temperature"] is True
        assert payload["min_temp"] == 15
        assert payload["max_temp"] == 25
        assert "device_definition" in payload

        event_name = mock_callbacks.listen_event.call_args.args[0]
        assert event_name == SERVENT_ENTITY_COMMAND_EVENT

    async def test_climate_tracked_in_inventory(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        _setup_creation_mocks(mock_hass)
        mock_callbacks.listen_event.return_value = "cb"

        climate = await plugin.create_climate(
            servent_id="hvac",
            name="HVAC",
            on_command=lambda _c: None,
        )

        owned = plugin.get_owned_entities()
        assert climate in owned
        listed = plugin.list_entities()
        assert any(e["servent_id"] == "test_app-hvac" and e["entity_type"] == "climate" for e in listed)


# ---------------------------------------------------------------------------
# Command dispatch
# ---------------------------------------------------------------------------


class TestClimateCommandDispatch:
    async def test_command_dispatched_to_async_callback(self) -> None:
        received: list[ClimateCommand] = []

        async def on_command(command: ClimateCommand) -> None:
            received.append(command)

        _, listener, _, _ = await _create_climate_with_captured_listener(on_command=on_command)

        await listener(
            data={
                "servent_id": "test_app-thermostat",
                "entity_type": "climate",
                "command": {"hvac_mode": "heat", "target_temperature": 22.0},
            },
        )

        assert received == [ClimateCommand(hvac_mode="heat", target_temperature=22.0)]

    async def test_command_dispatched_to_sync_callback(self) -> None:
        received: list[ClimateCommand] = []

        def on_command(command: ClimateCommand) -> None:
            received.append(command)

        _, listener, _, _ = await _create_climate_with_captured_listener(on_command=on_command)

        await listener(data={"servent_id": "test_app-thermostat", "command": {"target_temperature": 19.0}})

        assert received == [ClimateCommand(target_temperature=19.0)]

    async def test_command_for_other_servent_id_ignored(self) -> None:
        received: list[ClimateCommand] = []

        async def on_command(command: ClimateCommand) -> None:
            received.append(command)

        _, listener, _, _ = await _create_climate_with_captured_listener(on_command=on_command)

        await listener(data={"servent_id": "test_app-other", "command": {"hvac_mode": "cool"}})

        assert received == []

    async def test_empty_command_warns_and_ignores(self) -> None:
        received: list[ClimateCommand] = []

        async def on_command(command: ClimateCommand) -> None:
            received.append(command)

        _, listener, _, logger = await _create_climate_with_captured_listener(on_command=on_command)

        await listener(data={"servent_id": "test_app-thermostat", "command": {}})

        assert received == []
        assert logger.warning.called


# ---------------------------------------------------------------------------
# report(): state vs attribute split
# ---------------------------------------------------------------------------


class TestClimateReport:
    async def test_report_hvac_mode_is_state(self) -> None:
        climate, _, mock_hass, _ = await _create_climate_with_captured_listener()

        await climate.report(hvac_mode="heat", target_temperature=22.0)

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["servent_id"] == "test_app-thermostat"
        assert call_kwargs["state"] == {"hvac_mode": "heat", "target_temperature": 22.0}

    async def test_report_omits_none_fields(self) -> None:
        climate, _, mock_hass, _ = await _create_climate_with_captured_listener()

        await climate.report(hvac_mode="cool")

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["state"] == {"hvac_mode": "cool"}

    async def test_report_measured_state_out_of_band(self) -> None:
        """Reporting current_temperature/current_humidity without hvac_mode works."""
        climate, _, mock_hass, _ = await _create_climate_with_captured_listener()

        await climate.report(current_temperature=19.5, current_humidity=44.0)

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        # No hvac_mode -> state dict carries only the measured attributes.
        assert call_kwargs["state"] == {"current_temperature": 19.5, "current_humidity": 44.0}

    async def test_report_range_setpoints_and_action(self) -> None:
        climate, _, mock_hass, _ = await _create_climate_with_captured_listener(
            supports_target_temperature=False,
            supports_target_temperature_range=True,
        )

        await climate.report(
            hvac_mode="heat_cool",
            target_temp_low=18.0,
            target_temp_high=24.0,
            hvac_action="heating",
            fan_mode="auto",
            preset_mode="eco",
            swing_mode="vertical",
        )

        state = mock_hass.services.servents.update_state.call_args.kwargs["state"]
        assert state == {
            "hvac_mode": "heat_cool",
            "target_temp_low": 18.0,
            "target_temp_high": 24.0,
            "hvac_action": "heating",
            "fan_mode": "auto",
            "preset_mode": "eco",
            "swing_mode": "vertical",
        }

    async def test_report_custom_attributes_passthrough(self) -> None:
        climate, _, mock_hass, _ = await _create_climate_with_captured_listener()

        await climate.report(hvac_mode="heat", attributes={"custom": "x"})

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["attributes"] == {"custom": "x"}

    async def test_set_to_raises_not_implemented(self) -> None:
        climate, _, _, _ = await _create_climate_with_captured_listener()

        with pytest.raises(NotImplementedError):
            await climate.set_to("heat")


# ---------------------------------------------------------------------------
# Ack timeout
# ---------------------------------------------------------------------------


class TestClimateAckTimeout:
    async def test_no_ack_warns_after_timeout(self) -> None:
        async def on_command(command: ClimateCommand) -> None: ...

        _, listener, _, logger = await _create_climate_with_captured_listener(
            on_command=on_command,
            ack_timeout=0.02,
        )

        await listener(data={"servent_id": "test_app-thermostat", "command": {"hvac_mode": "heat"}})

        logger.warning.reset_mock()
        await asyncio.sleep(0.05)

        assert logger.warning.called
        assert "report()" in logger.warning.call_args.args[0]

    async def test_report_cancels_ack_timer(self) -> None:
        holder: list[ServEntClimate] = []

        async def on_command(command: ClimateCommand) -> None:
            await holder[0].report(hvac_mode=command.hvac_mode)

        climate, listener, _, logger = await _create_climate_with_captured_listener(
            on_command=on_command,
            ack_timeout=0.02,
        )
        holder.append(climate)

        await listener(data={"servent_id": "test_app-thermostat", "command": {"hvac_mode": "heat"}})

        logger.warning.reset_mock()
        await asyncio.sleep(0.05)

        assert not logger.warning.called

    async def test_optimistic_has_no_ack_timer(self) -> None:
        async def on_command(command: ClimateCommand) -> None: ...

        climate, listener, _, logger = await _create_climate_with_captured_listener(
            on_command=on_command,
            optimistic=True,
            ack_timeout=0.02,
        )

        await listener(data={"servent_id": "test_app-thermostat", "command": {"hvac_mode": "heat"}})

        logger.warning.reset_mock()
        await asyncio.sleep(0.05)

        assert not logger.warning.called
        assert climate._pending_ack_handle is None  # noqa: SLF001


# ---------------------------------------------------------------------------
# Failure isolation
# ---------------------------------------------------------------------------


class TestClimateCommandFailure:
    async def test_exception_in_on_command_leaves_state_untouched(self) -> None:
        async def on_command(command: ClimateCommand) -> None:
            raise RuntimeError("device unreachable")

        climate, listener, mock_hass, _ = await _create_climate_with_captured_listener(
            on_command=on_command,
            ack_timeout=0.02,
        )

        with pytest.raises(RuntimeError):
            await listener(data={"servent_id": "test_app-thermostat", "command": {"hvac_mode": "heat"}})

        assert not mock_hass.services.servents.update_state.called
        assert climate._pending_ack_handle is None  # noqa: SLF001


# ---------------------------------------------------------------------------
# State accessors + availability inheritance
# ---------------------------------------------------------------------------


class TestClimateState:
    async def test_get_state_returns_hvac_mode(self) -> None:
        climate, _, mock_hass, _ = await _create_climate_with_captured_listener()

        full_state = MagicMock()
        full_state.state = "heat"
        mock_hass.get_full_state.return_value = full_state

        assert climate.get_state() == "heat"
        assert climate.get_hvac_mode() == "heat"

        full_state.state = "unknown"
        assert climate.get_state() is None

    async def test_get_current_and_target_temperature(self) -> None:
        climate, _, mock_hass, _ = await _create_climate_with_captured_listener()

        full_state = MagicMock()
        full_state.state = "heat"
        full_state.attributes = {"current_temperature": 19.5, "target_temperature": "22.0"}
        mock_hass.get_full_state.return_value = full_state

        assert climate.get_current_temperature() == 19.5
        # string attribute coerced to float
        assert climate.get_target_temperature() == 22.0

    async def test_availability_helpers_inherited(self) -> None:
        climate, _, mock_hass, _ = await _create_climate_with_captured_listener()

        await climate.set_unavailable()
        assert climate.is_unavailable() is True
        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["available"] is False

        await climate.set_available()
        assert climate.is_unavailable() is False

    async def test_report_restores_availability(self) -> None:
        climate, _, mock_hass, _ = await _create_climate_with_captured_listener()

        await climate.set_unavailable()
        assert climate.is_unavailable() is True

        await climate.report(hvac_mode="heat")
        # base set_to sends available=True and clears the unavailable flag
        assert climate.is_unavailable() is False
        assert mock_hass.services.servents.update_state.call_args.kwargs["available"] is True
