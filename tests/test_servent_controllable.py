"""Tests for controllable light/cover/fan servents (command/ack protocol)."""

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
    CoverCommand,
    CoverConfig,
    FanCommand,
    FanConfig,
    LightCommand,
    LightConfig,
)
from domovoy.plugins.servents.entities import (
    ServEntCover,
    ServEntFan,
    ServEntLight,
)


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
    # Entity appears immediately in the state cache.
    mock_hass.get_entity_id_by_attribute.return_value = ["light.test_entity"]


class TestCommandDataclasses:
    def test_from_event_data_ignores_unknown_keys(self) -> None:
        cmd = LightCommand.from_event_data({"state": True, "brightness": 128, "color_temp": 300})
        assert cmd.state is True
        assert cmd.brightness == 128

    def test_from_event_data_partial_intent(self) -> None:
        cmd = LightCommand.from_event_data({"brightness": 64})
        assert cmd.state is None
        assert cmd.brightness == 64
        assert not cmd.is_empty()

    def test_is_empty(self) -> None:
        assert LightCommand().is_empty()
        assert CoverCommand.from_event_data({}).is_empty()
        assert not FanCommand(preset_mode="low").is_empty()

    def test_cover_command_fields(self) -> None:
        cmd = CoverCommand.from_event_data({"action": "open", "position": 75})
        assert cmd.action == "open"
        assert cmd.position == 75

    def test_fan_command_fields(self) -> None:
        cmd = FanCommand.from_event_data({"state": True, "percentage": 50, "preset_mode": "auto"})
        assert cmd.state is True
        assert cmd.percentage == 50
        assert cmd.preset_mode == "auto"

    def test_commands_are_frozen(self) -> None:
        cmd = LightCommand(state=True)
        with pytest.raises(Exception):
            cmd.state = False  # type: ignore[misc]


class TestEntityConfigs:
    def test_light_config_wire_shape(self) -> None:
        from serde import to_dict

        from domovoy.core.utils import strip_none_and_enums_from_containers

        config = LightConfig(servent_id="x", name="X", supports_brightness=True)
        d = strip_none_and_enums_from_containers(to_dict(config))
        assert d == {
            "entity_type": "light",
            "servent_id": "x",
            "name": "X",
            "fixed_attributes": {},
            "disabled_by_default": False,
            "restore_state": True,
            "supports_brightness": True,
            "optimistic": False,
        }

    def test_cover_config_wire_shape(self) -> None:
        from serde import to_dict

        from domovoy.core.utils import strip_none_and_enums_from_containers

        config = CoverConfig(servent_id="c", name="C", device_class="blind", supports_position=True)
        d = strip_none_and_enums_from_containers(to_dict(config))
        assert d["entity_type"] == "cover"
        assert d["device_class"] == "blind"
        assert d["supports_position"] is True
        assert d["supports_stop"] is False

    def test_fan_config_wire_shape(self) -> None:
        from serde import to_dict

        from domovoy.core.utils import strip_none_and_enums_from_containers

        config = FanConfig(servent_id="f", name="F", supports_percentage=True, preset_modes=["low", "high"])
        d = strip_none_and_enums_from_containers(to_dict(config))
        assert d["entity_type"] == "fan"
        assert d["supports_percentage"] is True
        assert d["preset_modes"] == ["low", "high"]


class TestEntityCreation:
    async def test_create_light_sends_payload_and_registers_listener(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        _setup_creation_mocks(mock_hass)
        mock_callbacks.listen_event.return_value = "cb_light_1"

        async def on_command(command: LightCommand) -> None: ...

        light = await plugin.create_light(
            servent_id="ceiling",
            name="Ceiling Light",
            on_command=on_command,
            supports_brightness=True,
        )

        assert isinstance(light, ServEntLight)
        assert light.entity_config.servent_id == "test_app-ceiling"
        assert light.type == ControllableEntityType.LIGHT
        assert light.listener_id == "cb_light_1"

        # create_entity payload golden check
        call_kwargs = mock_hass.services.servents.create_entity.call_args.kwargs
        entity_payload = call_kwargs["entities"][0]
        assert entity_payload["entity_type"] == "light"
        assert entity_payload["supports_brightness"] is True
        assert entity_payload["optimistic"] is False
        assert entity_payload["servent_id"] == "test_app-ceiling"
        assert "device_definition" in entity_payload

        # listener registered on the shared command event
        event_name = mock_callbacks.listen_event.call_args.args[0]
        assert event_name == SERVENT_ENTITY_COMMAND_EVENT

    async def test_create_cover_sends_payload(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        _setup_creation_mocks(mock_hass)
        mock_callbacks.listen_event.return_value = "cb_cover_1"

        cover = await plugin.create_cover(
            servent_id="blinds",
            name="Bedroom Blinds",
            on_command=lambda _command: None,
            supports_position=True,
            supports_stop=True,
            device_class="blind",
        )

        assert isinstance(cover, ServEntCover)
        entity_payload = mock_hass.services.servents.create_entity.call_args.kwargs["entities"][0]
        assert entity_payload["entity_type"] == "cover"
        assert entity_payload["supports_position"] is True
        assert entity_payload["supports_stop"] is True
        assert entity_payload["device_class"] == "blind"

    async def test_create_fan_sends_payload(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        _setup_creation_mocks(mock_hass)
        mock_callbacks.listen_event.return_value = "cb_fan_1"

        fan = await plugin.create_fan(
            servent_id="ceiling_fan",
            name="Ceiling Fan",
            on_command=lambda _command: None,
            supports_percentage=True,
            preset_modes=["low", "medium", "high"],
        )

        assert isinstance(fan, ServEntFan)
        entity_payload = mock_hass.services.servents.create_entity.call_args.kwargs["entities"][0]
        assert entity_payload["entity_type"] == "fan"
        assert entity_payload["supports_percentage"] is True
        assert entity_payload["preset_modes"] == ["low", "medium", "high"]


async def _create_light_with_captured_listener(
    *,
    optimistic: bool = False,
    ack_timeout: float = 30.0,
    on_command: Any = None,
) -> tuple[ServEntLight, Any, MagicMock, MagicMock]:
    """Create a light and capture the registered command listener."""
    plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
    _setup_creation_mocks(mock_hass)

    captured: dict[str, Any] = {}

    def capture_listen_event(event: str, callback: Any, **kwargs: Any) -> str:
        captured["callback"] = callback
        return "cb_captured"

    mock_callbacks.listen_event.side_effect = capture_listen_event

    if on_command is None:

        async def _default_on_command(command: LightCommand) -> None: ...

        on_command = _default_on_command

    light = await plugin.create_light(
        servent_id="lamp",
        name="Lamp",
        on_command=on_command,
        supports_brightness=True,
        optimistic=optimistic,
        ack_timeout=ack_timeout,
    )
    wrapper_logger = cast("MagicMock", cast("Any", plugin)._wrapper.logger)
    return light, captured["callback"], mock_hass, wrapper_logger


class TestCommandDispatch:
    async def test_command_dispatched_to_async_callback(self) -> None:
        received: list[LightCommand] = []

        async def on_command(command: LightCommand) -> None:
            received.append(command)

        _, listener, _, _ = await _create_light_with_captured_listener(on_command=on_command)

        await listener(
            data={
                "servent_id": "test_app-lamp",
                "entity_type": "light",
                "command": {"state": True, "brightness": 200},
            },
        )

        assert received == [LightCommand(state=True, brightness=200)]

    async def test_command_dispatched_to_sync_callback(self) -> None:
        received: list[LightCommand] = []

        def on_command(command: LightCommand) -> None:
            received.append(command)

        _, listener, _, _ = await _create_light_with_captured_listener(on_command=on_command)

        await listener(data={"servent_id": "test_app-lamp", "command": {"state": False}})

        assert received == [LightCommand(state=False)]

    async def test_command_for_other_servent_id_is_ignored(self) -> None:
        received: list[LightCommand] = []

        async def on_command(command: LightCommand) -> None:
            received.append(command)

        _, listener, _, _ = await _create_light_with_captured_listener(on_command=on_command)

        await listener(data={"servent_id": "test_app-other", "command": {"state": True}})

        assert received == []

    async def test_missing_command_payload_warns_and_ignores(self) -> None:
        received: list[LightCommand] = []

        async def on_command(command: LightCommand) -> None:
            received.append(command)

        _, listener, _, logger = await _create_light_with_captured_listener(on_command=on_command)

        await listener(data={"servent_id": "test_app-lamp"})

        assert received == []
        assert logger.warning.called

    async def test_empty_command_warns_and_ignores(self) -> None:
        received: list[LightCommand] = []

        async def on_command(command: LightCommand) -> None:
            received.append(command)

        _, listener, _, logger = await _create_light_with_captured_listener(on_command=on_command)

        await listener(data={"servent_id": "test_app-lamp", "command": {}})

        assert received == []
        assert logger.warning.called

    async def test_unknown_command_fields_are_ignored(self) -> None:
        received: list[LightCommand] = []

        async def on_command(command: LightCommand) -> None:
            received.append(command)

        _, listener, _, _ = await _create_light_with_captured_listener(on_command=on_command)

        await listener(
            data={
                "servent_id": "test_app-lamp",
                "command": {"state": True, "rgb_color": [255, 0, 0]},
            },
        )

        assert received == [LightCommand(state=True)]


class TestReport:
    async def test_light_report_sends_partial_native_state(self) -> None:
        light, _, mock_hass, _ = await _create_light_with_captured_listener()

        await light.report(state=True, brightness=128)

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["servent_id"] == "test_app-lamp"
        assert call_kwargs["state"] == {"state": True, "brightness": 128}

    async def test_light_report_omits_none_fields(self) -> None:
        light, _, mock_hass, _ = await _create_light_with_captured_listener()

        await light.report(brightness=42)

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["state"] == {"brightness": 42}

    async def test_cover_report_fields(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        _setup_creation_mocks(mock_hass)
        mock_callbacks.listen_event.return_value = "cb"

        cover = await plugin.create_cover(
            servent_id="blinds",
            name="Blinds",
            on_command=lambda _command: None,
            supports_position=True,
        )

        await cover.report(state="opening", position=50)

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["state"] == {"state": "opening", "position": 50}

    async def test_fan_report_fields(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        _setup_creation_mocks(mock_hass)
        mock_callbacks.listen_event.return_value = "cb"

        fan = await plugin.create_fan(
            servent_id="fan",
            name="Fan",
            on_command=lambda _command: None,
            supports_percentage=True,
            preset_modes=["auto"],
        )

        await fan.report(state=True, percentage=66, preset_mode="auto")

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["state"] == {"state": True, "percentage": 66, "preset_mode": "auto"}

    async def test_set_to_raises_not_implemented(self) -> None:
        light, _, _, _ = await _create_light_with_captured_listener()

        with pytest.raises(NotImplementedError):
            await light.set_to(True)


class TestAckTimeout:
    async def test_no_ack_warns_after_timeout(self) -> None:
        async def on_command(command: LightCommand) -> None: ...

        _, listener, _, logger = await _create_light_with_captured_listener(
            on_command=on_command,
            ack_timeout=0.02,
        )

        await listener(data={"servent_id": "test_app-lamp", "command": {"state": True}})

        logger.warning.reset_mock()
        await asyncio.sleep(0.05)

        assert logger.warning.called
        warning_args = logger.warning.call_args
        assert "report()" in warning_args.args[0]

    async def test_report_cancels_ack_timer(self) -> None:
        light_holder: list[ServEntLight] = []

        async def on_command(command: LightCommand) -> None:
            await light_holder[0].report(state=command.state)

        light, listener, _, logger = await _create_light_with_captured_listener(
            on_command=on_command,
            ack_timeout=0.02,
        )
        light_holder.append(light)

        await listener(data={"servent_id": "test_app-lamp", "command": {"state": True}})

        logger.warning.reset_mock()
        await asyncio.sleep(0.05)

        assert not logger.warning.called

    async def test_optimistic_entity_has_no_ack_timer(self) -> None:
        async def on_command(command: LightCommand) -> None: ...

        light, listener, _, logger = await _create_light_with_captured_listener(
            on_command=on_command,
            optimistic=True,
            ack_timeout=0.02,
        )

        await listener(data={"servent_id": "test_app-lamp", "command": {"state": True}})

        logger.warning.reset_mock()
        await asyncio.sleep(0.05)

        assert not logger.warning.called
        assert light._pending_ack_handle is None

    async def test_zero_timeout_disables_ack_timer(self) -> None:
        async def on_command(command: LightCommand) -> None: ...

        light, listener, _, logger = await _create_light_with_captured_listener(
            on_command=on_command,
            ack_timeout=0,
        )

        await listener(data={"servent_id": "test_app-lamp", "command": {"state": True}})

        assert light._pending_ack_handle is None

    async def test_out_of_band_report_needs_no_command(self) -> None:
        """report() works for physical-state updates without a preceding command."""
        light, _, mock_hass, _ = await _create_light_with_captured_listener()

        await light.report(state=False)

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["state"] == {"state": False}


class TestCommandFailure:
    async def test_exception_in_on_command_leaves_state_untouched(self) -> None:
        async def on_command(command: LightCommand) -> None:
            raise RuntimeError("device unreachable")

        light, listener, mock_hass, _ = await _create_light_with_captured_listener(
            on_command=on_command,
            ack_timeout=0.02,
        )

        with pytest.raises(RuntimeError):
            await listener(data={"servent_id": "test_app-lamp", "command": {"state": True}})

        # No state echo was sent, and the ack timer was cancelled (no
        # redundant no-ack warning after the failure was already logged).
        assert not mock_hass.services.servents.update_state.called
        assert light._pending_ack_handle is None


class TestGetState:
    async def test_light_get_state_parses_on_off(self) -> None:
        light, _, mock_hass, _ = await _create_light_with_captured_listener()

        full_state = MagicMock()
        full_state.state = "on"
        mock_hass.get_full_state.return_value = full_state

        assert light.get_state() is True
        assert light.is_on()

        full_state.state = "off"
        assert light.get_state() is False
        assert light.is_off()

    async def test_cover_get_state_parses_cover_states(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        _setup_creation_mocks(mock_hass)
        mock_callbacks.listen_event.return_value = "cb"

        cover = await plugin.create_cover(
            servent_id="blinds",
            name="Blinds",
            on_command=lambda _command: None,
        )

        full_state = MagicMock()
        mock_hass.get_full_state.return_value = full_state

        for value in ("open", "opening", "closing", "closed"):
            full_state.state = value
            assert cover.get_state() == value

        full_state.state = "unknown"
        assert cover.get_state() is None


class TestAckTimerCleanup:
    """The no-ack timer must be cancelled on termination /
    hot reload so it cannot fire (and retain the wrapper) after the app is gone."""

    async def test_cleanup_cancels_pending_ack_timer(self) -> None:
        light, listener, _, _ = await _create_light_with_captured_listener(ack_timeout=30.0)

        # Dispatch a command; on_command does not report(), so the no-ack timer
        # stays armed.
        await listener(data={"servent_id": "test_app-lamp", "command": {"state": True}})
        assert light._pending_ack_handle is not None  # noqa: SLF001

        # cleanup() (invoked by the engine on termination) cancels it.
        light.cleanup()
        assert light._pending_ack_handle is None  # noqa: SLF001

    async def test_cleanup_is_safe_with_no_pending_timer(self) -> None:
        light, _, _, _ = await _create_light_with_captured_listener(ack_timeout=30.0)
        # No command dispatched → no timer. cleanup() must be a no-op, not raise.
        light.cleanup()
        assert light._pending_ack_handle is None  # noqa: SLF001
