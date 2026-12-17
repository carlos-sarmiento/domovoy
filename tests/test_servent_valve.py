"""Tests for controllable valve servent (command/ack protocol).

Valve mirrors the cover contract (open/close/stop/position) on the shared
command/ack protocol. These tests cover:

- config wire shape (supports_position, supports_stop, optimistic),
- command parsing incl. partial intent + unknown-key tolerance,
- report() state/position mapping,
- ack timeout + report cancels it + optimistic disables it,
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
    ControllableEntityType,
    ValveCommand,
    ValveConfig,
)
from domovoy.plugins.servents.entities import ServEntValve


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
    mock_hass.get_entity_id_by_attribute.return_value = ["valve.test_entity"]


async def _create_valve_with_captured_listener(
    *,
    optimistic: bool = False,
    ack_timeout: float = 30.0,
    on_command: Any = None,
    **create_kwargs: Any,
) -> tuple[ServEntValve, Any, MagicMock, MagicMock]:
    """Create a valve entity and capture the registered command listener."""
    plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
    _setup_creation_mocks(mock_hass)

    captured: dict[str, Any] = {}

    def capture_listen_event(event: str, callback: Any, **kwargs: Any) -> str:
        captured["callback"] = callback
        return "cb_captured"

    mock_callbacks.listen_event.side_effect = capture_listen_event

    if on_command is None:

        async def _default_on_command(command: ValveCommand) -> None: ...

        on_command = _default_on_command

    valve = await plugin.create_valve(
        servent_id="irrigation",
        name="Irrigation Master",
        on_command=on_command,
        optimistic=optimistic,
        ack_timeout=ack_timeout,
        **create_kwargs,
    )
    wrapper_logger = cast("MagicMock", cast("Any", plugin)._wrapper.logger)
    return valve, captured["callback"], mock_hass, wrapper_logger


# ---------------------------------------------------------------------------
# Config wire shape
# ---------------------------------------------------------------------------


class TestValveConfigWireShape:
    def test_defaults(self) -> None:
        cfg = ValveConfig(servent_id="x", name="X")
        assert cfg.supports_position is False
        assert cfg.supports_stop is False
        assert cfg.optimistic is False
        assert cfg.entity_type == ControllableEntityType.VALVE

    def test_wire_shape_mirrors_feature_flags(self) -> None:
        from serde import to_dict

        from domovoy.core.utils import strip_none_and_enums_from_containers

        cfg = ValveConfig(
            servent_id="v",
            name="V",
            device_class="water",
            supports_position=True,
            supports_stop=True,
            optimistic=True,
        )
        d = strip_none_and_enums_from_containers(to_dict(cfg))
        assert d["entity_type"] == "valve"
        assert d["device_class"] == "water"
        assert d["supports_position"] is True
        assert d["supports_stop"] is True
        assert d["optimistic"] is True

    def test_wire_shape_strips_unset_device_class(self) -> None:
        from serde import to_dict

        from domovoy.core.utils import strip_none_and_enums_from_containers

        cfg = ValveConfig(servent_id="v", name="V")
        d = strip_none_and_enums_from_containers(to_dict(cfg))
        assert "device_class" not in d


# ---------------------------------------------------------------------------
# Command dataclass parsing
# ---------------------------------------------------------------------------


class TestValveCommand:
    def test_partial_intent_open(self) -> None:
        cmd = ValveCommand.from_event_data({"action": "open"})
        assert cmd.action == "open"
        assert cmd.position is None
        assert not cmd.is_empty()

    def test_partial_intent_position_only(self) -> None:
        cmd = ValveCommand.from_event_data({"position": 50})
        assert cmd.position == 50
        assert cmd.action is None

    def test_close_and_stop(self) -> None:
        assert ValveCommand.from_event_data({"action": "close"}).action == "close"
        assert ValveCommand.from_event_data({"action": "stop"}).action == "stop"

    def test_unknown_keys_ignored(self) -> None:
        cmd = ValveCommand.from_event_data({"action": "open", "flow_rate": 3.5})
        assert cmd.action == "open"

    def test_empty_command(self) -> None:
        assert ValveCommand().is_empty()
        assert ValveCommand.from_event_data({}).is_empty()

    def test_command_is_frozen(self) -> None:
        cmd = ValveCommand(action="open")
        with pytest.raises(Exception):  # noqa: B017, PT011
            cmd.action = "close"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Entity creation + listener wiring
# ---------------------------------------------------------------------------


class TestValveCreation:
    async def test_create_valve_sends_payload_and_registers_listener(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        _setup_creation_mocks(mock_hass)
        mock_callbacks.listen_event.return_value = "cb_valve_1"

        async def on_command(command: ValveCommand) -> None: ...

        valve = await plugin.create_valve(
            servent_id="irrigation_master",
            name="Irrigation Master",
            on_command=on_command,
            device_class="water",
            supports_position=True,
            supports_stop=True,
        )

        assert isinstance(valve, ServEntValve)
        assert valve.entity_config.servent_id == "test_app-irrigation_master"
        assert valve.type == ControllableEntityType.VALVE
        assert valve.listener_id == "cb_valve_1"

        payload = mock_hass.services.servents.create_entity.call_args.kwargs["entities"][0]
        assert payload["entity_type"] == "valve"
        assert payload["device_class"] == "water"
        assert payload["supports_position"] is True
        assert payload["supports_stop"] is True
        assert "device_definition" in payload

        event_name = mock_callbacks.listen_event.call_args.args[0]
        assert event_name == SERVENT_ENTITY_COMMAND_EVENT

    async def test_valve_tracked_in_inventory(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        _setup_creation_mocks(mock_hass)
        mock_callbacks.listen_event.return_value = "cb"

        valve = await plugin.create_valve(
            servent_id="drip",
            name="Drip",
            on_command=lambda _c: None,
        )

        owned = plugin.get_owned_entities()
        assert valve in owned
        listed = plugin.list_entities()
        assert any(e["servent_id"] == "test_app-drip" and e["entity_type"] == "valve" for e in listed)


# ---------------------------------------------------------------------------
# Command dispatch
# ---------------------------------------------------------------------------


class TestValveCommandDispatch:
    async def test_command_dispatched_to_async_callback(self) -> None:
        received: list[ValveCommand] = []

        async def on_command(command: ValveCommand) -> None:
            received.append(command)

        _, listener, _, _ = await _create_valve_with_captured_listener(on_command=on_command)

        await listener(
            data={
                "servent_id": "test_app-irrigation",
                "entity_type": "valve",
                "command": {"action": "open"},
            },
        )

        assert received == [ValveCommand(action="open")]

    async def test_position_command_dispatched(self) -> None:
        received: list[ValveCommand] = []

        def on_command(command: ValveCommand) -> None:
            received.append(command)

        _, listener, _, _ = await _create_valve_with_captured_listener(on_command=on_command)

        await listener(data={"servent_id": "test_app-irrigation", "command": {"position": 25}})

        assert received == [ValveCommand(position=25)]

    async def test_command_for_other_servent_id_ignored(self) -> None:
        received: list[ValveCommand] = []

        async def on_command(command: ValveCommand) -> None:
            received.append(command)

        _, listener, _, _ = await _create_valve_with_captured_listener(on_command=on_command)

        await listener(data={"servent_id": "test_app-other", "command": {"action": "open"}})

        assert received == []

    async def test_empty_command_warns_and_ignores(self) -> None:
        received: list[ValveCommand] = []

        async def on_command(command: ValveCommand) -> None:
            received.append(command)

        _, listener, _, logger = await _create_valve_with_captured_listener(on_command=on_command)

        await listener(data={"servent_id": "test_app-irrigation", "command": {}})

        assert received == []
        assert logger.warning.called


# ---------------------------------------------------------------------------
# report(): state/position mapping
# ---------------------------------------------------------------------------


class TestValveReport:
    async def test_report_state_and_position(self) -> None:
        valve, _, mock_hass, _ = await _create_valve_with_captured_listener()

        await valve.report(state="open", position=100)

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["servent_id"] == "test_app-irrigation"
        assert call_kwargs["state"] == {"state": "open", "position": 100}

    async def test_report_omits_none_fields(self) -> None:
        valve, _, mock_hass, _ = await _create_valve_with_captured_listener()

        await valve.report(state="closing")

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["state"] == {"state": "closing"}

    async def test_report_position_only(self) -> None:
        valve, _, mock_hass, _ = await _create_valve_with_captured_listener()

        await valve.report(position=50)

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["state"] == {"position": 50}

    async def test_report_custom_attributes_passthrough(self) -> None:
        valve, _, mock_hass, _ = await _create_valve_with_captured_listener()

        await valve.report(state="open", attributes={"flow": 2.5})

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["attributes"] == {"flow": 2.5}

    async def test_set_to_raises_not_implemented(self) -> None:
        valve, _, _, _ = await _create_valve_with_captured_listener()

        with pytest.raises(NotImplementedError):
            await valve.set_to("open")


# ---------------------------------------------------------------------------
# Ack timeout
# ---------------------------------------------------------------------------


class TestValveAckTimeout:
    async def test_no_ack_warns_after_timeout(self) -> None:
        async def on_command(command: ValveCommand) -> None: ...

        _, listener, _, logger = await _create_valve_with_captured_listener(
            on_command=on_command,
            ack_timeout=0.02,
        )

        await listener(data={"servent_id": "test_app-irrigation", "command": {"action": "open"}})

        logger.warning.reset_mock()
        await asyncio.sleep(0.05)

        assert logger.warning.called
        assert "report()" in logger.warning.call_args.args[0]

    async def test_report_cancels_ack_timer(self) -> None:
        holder: list[ServEntValve] = []

        async def on_command(command: ValveCommand) -> None:
            await holder[0].report(state="open")

        valve, listener, _, logger = await _create_valve_with_captured_listener(
            on_command=on_command,
            ack_timeout=0.02,
        )
        holder.append(valve)

        await listener(data={"servent_id": "test_app-irrigation", "command": {"action": "open"}})

        logger.warning.reset_mock()
        await asyncio.sleep(0.05)

        assert not logger.warning.called

    async def test_optimistic_has_no_ack_timer(self) -> None:
        async def on_command(command: ValveCommand) -> None: ...

        valve, listener, _, logger = await _create_valve_with_captured_listener(
            on_command=on_command,
            optimistic=True,
            ack_timeout=0.02,
        )

        await listener(data={"servent_id": "test_app-irrigation", "command": {"action": "open"}})

        logger.warning.reset_mock()
        await asyncio.sleep(0.05)

        assert not logger.warning.called
        assert valve._pending_ack_handle is None  # noqa: SLF001


# ---------------------------------------------------------------------------
# Failure isolation
# ---------------------------------------------------------------------------


class TestValveCommandFailure:
    async def test_exception_in_on_command_leaves_state_untouched(self) -> None:
        async def on_command(command: ValveCommand) -> None:
            raise RuntimeError("valve controller offline")

        valve, listener, mock_hass, _ = await _create_valve_with_captured_listener(
            on_command=on_command,
            ack_timeout=0.02,
        )

        with pytest.raises(RuntimeError):
            await listener(data={"servent_id": "test_app-irrigation", "command": {"action": "close"}})

        assert not mock_hass.services.servents.update_state.called
        assert valve._pending_ack_handle is None  # noqa: SLF001


# ---------------------------------------------------------------------------
# State accessors + availability inheritance
# ---------------------------------------------------------------------------


class TestValveState:
    async def test_get_state_returns_valve_state(self) -> None:
        valve, _, mock_hass, _ = await _create_valve_with_captured_listener()

        full_state = MagicMock()
        mock_hass.get_full_state.return_value = full_state

        for value in ("opening", "open", "closing", "closed"):
            full_state.state = value
            assert valve.get_state() == value

        full_state.state = "unknown"
        assert valve.get_state() is None

    async def test_availability_helpers_inherited(self) -> None:
        valve, _, mock_hass, _ = await _create_valve_with_captured_listener()

        await valve.set_unavailable()
        assert valve.is_unavailable() is True
        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["available"] is False

        await valve.set_available()
        assert valve.is_unavailable() is False

    async def test_report_restores_availability(self) -> None:
        valve, _, mock_hass, _ = await _create_valve_with_captured_listener()

        await valve.set_unavailable()
        assert valve.is_unavailable() is True

        await valve.report(state="closed")
        assert valve.is_unavailable() is False
        assert mock_hass.services.servents.update_state.call_args.kwargs["available"] is True
