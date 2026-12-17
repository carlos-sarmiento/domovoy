"""Tests for controllable siren servent (command/ack protocol).

Siren is a binary on/off device with optional tone/volume/duration turn-on
parameters, riding the shared command/ack protocol. These tests
cover:

- config wire shape (available_tones, supports_volume_set, supports_duration),
- command parsing incl. partial intent + unknown-key tolerance,
- report() bool state mapping,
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
    SirenCommand,
    SirenConfig,
)
from domovoy.plugins.servents.entities import ServEntSiren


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
    mock_hass.get_entity_id_by_attribute.return_value = ["siren.test_entity"]


async def _create_siren_with_captured_listener(
    *,
    optimistic: bool = False,
    ack_timeout: float = 30.0,
    on_command: Any = None,
    **create_kwargs: Any,
) -> tuple[ServEntSiren, Any, MagicMock, MagicMock]:
    """Create a siren entity and capture the registered command listener."""
    plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
    _setup_creation_mocks(mock_hass)

    captured: dict[str, Any] = {}

    def capture_listen_event(event: str, callback: Any, **kwargs: Any) -> str:
        captured["callback"] = callback
        return "cb_captured"

    mock_callbacks.listen_event.side_effect = capture_listen_event

    if on_command is None:

        async def _default_on_command(command: SirenCommand) -> None: ...

        on_command = _default_on_command

    siren = await plugin.create_siren(
        servent_id="alarm",
        name="Garage Alarm",
        on_command=on_command,
        optimistic=optimistic,
        ack_timeout=ack_timeout,
        **create_kwargs,
    )
    wrapper_logger = cast("MagicMock", cast("Any", plugin)._wrapper.logger)
    return siren, captured["callback"], mock_hass, wrapper_logger


# ---------------------------------------------------------------------------
# Config wire shape
# ---------------------------------------------------------------------------


class TestSirenConfigWireShape:
    def test_defaults(self) -> None:
        cfg = SirenConfig(servent_id="x", name="X")
        assert cfg.available_tones is None
        assert cfg.supports_volume_set is False
        assert cfg.supports_duration is False
        assert cfg.optimistic is False
        assert cfg.entity_type == ControllableEntityType.SIREN

    def test_wire_shape_mirrors_feature_flags(self) -> None:
        from serde import to_dict

        from domovoy.core.utils import strip_none_and_enums_from_containers

        cfg = SirenConfig(
            servent_id="s",
            name="S",
            available_tones=["fire", "warning"],
            supports_volume_set=True,
            supports_duration=True,
            optimistic=True,
        )
        d = strip_none_and_enums_from_containers(to_dict(cfg))
        assert d["entity_type"] == "siren"
        assert d["available_tones"] == ["fire", "warning"]
        assert d["supports_volume_set"] is True
        assert d["supports_duration"] is True
        assert d["optimistic"] is True

    def test_wire_shape_strips_unset_tones(self) -> None:
        from serde import to_dict

        from domovoy.core.utils import strip_none_and_enums_from_containers

        cfg = SirenConfig(servent_id="s", name="S")
        d = strip_none_and_enums_from_containers(to_dict(cfg))
        assert "available_tones" not in d
        assert d["supports_volume_set"] is False


# ---------------------------------------------------------------------------
# Command dataclass parsing
# ---------------------------------------------------------------------------


class TestSirenCommand:
    def test_partial_intent_state_only(self) -> None:
        cmd = SirenCommand.from_event_data({"state": True})
        assert cmd.state is True
        assert cmd.tone is None
        assert not cmd.is_empty()

    def test_turn_off(self) -> None:
        cmd = SirenCommand.from_event_data({"state": False})
        assert cmd.state is False
        assert not cmd.is_empty()

    def test_turn_on_with_all_parameters(self) -> None:
        cmd = SirenCommand.from_event_data(
            {"state": True, "tone": "fire", "volume_level": 80, "duration": 30},
        )
        assert cmd.state is True
        assert cmd.tone == "fire"
        assert cmd.volume_level == 80
        assert cmd.duration == 30

    def test_unknown_keys_ignored(self) -> None:
        cmd = SirenCommand.from_event_data({"state": True, "flash": True, "color": "red"})
        assert cmd.state is True

    def test_empty_command(self) -> None:
        assert SirenCommand().is_empty()
        assert SirenCommand.from_event_data({}).is_empty()

    def test_command_is_frozen(self) -> None:
        cmd = SirenCommand(state=True)
        with pytest.raises(Exception):  # noqa: B017, PT011
            cmd.state = False  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Entity creation + listener wiring
# ---------------------------------------------------------------------------


class TestSirenCreation:
    async def test_create_siren_sends_payload_and_registers_listener(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        _setup_creation_mocks(mock_hass)
        mock_callbacks.listen_event.return_value = "cb_siren_1"

        async def on_command(command: SirenCommand) -> None: ...

        siren = await plugin.create_siren(
            servent_id="garage_alarm",
            name="Garage Alarm",
            on_command=on_command,
            available_tones=["fire", "warning"],
            supports_volume_set=True,
            supports_duration=True,
        )

        assert isinstance(siren, ServEntSiren)
        assert siren.entity_config.servent_id == "test_app-garage_alarm"
        assert siren.type == ControllableEntityType.SIREN
        assert siren.listener_id == "cb_siren_1"

        payload = mock_hass.services.servents.create_entity.call_args.kwargs["entities"][0]
        assert payload["entity_type"] == "siren"
        assert payload["available_tones"] == ["fire", "warning"]
        assert payload["supports_volume_set"] is True
        assert payload["supports_duration"] is True
        assert "device_definition" in payload

        event_name = mock_callbacks.listen_event.call_args.args[0]
        assert event_name == SERVENT_ENTITY_COMMAND_EVENT

    async def test_siren_tracked_in_inventory(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        _setup_creation_mocks(mock_hass)
        mock_callbacks.listen_event.return_value = "cb"

        siren = await plugin.create_siren(
            servent_id="alarm",
            name="Alarm",
            on_command=lambda _c: None,
        )

        owned = plugin.get_owned_entities()
        assert siren in owned
        listed = plugin.list_entities()
        assert any(e["servent_id"] == "test_app-alarm" and e["entity_type"] == "siren" for e in listed)


# ---------------------------------------------------------------------------
# Command dispatch
# ---------------------------------------------------------------------------


class TestSirenCommandDispatch:
    async def test_command_dispatched_to_async_callback(self) -> None:
        received: list[SirenCommand] = []

        async def on_command(command: SirenCommand) -> None:
            received.append(command)

        _, listener, _, _ = await _create_siren_with_captured_listener(on_command=on_command)

        await listener(
            data={
                "servent_id": "test_app-alarm",
                "entity_type": "siren",
                "command": {"state": True, "tone": "fire", "duration": 60},
            },
        )

        assert received == [SirenCommand(state=True, tone="fire", duration=60)]

    async def test_command_dispatched_to_sync_callback(self) -> None:
        received: list[SirenCommand] = []

        def on_command(command: SirenCommand) -> None:
            received.append(command)

        _, listener, _, _ = await _create_siren_with_captured_listener(on_command=on_command)

        await listener(data={"servent_id": "test_app-alarm", "command": {"state": False}})

        assert received == [SirenCommand(state=False)]

    async def test_command_for_other_servent_id_ignored(self) -> None:
        received: list[SirenCommand] = []

        async def on_command(command: SirenCommand) -> None:
            received.append(command)

        _, listener, _, _ = await _create_siren_with_captured_listener(on_command=on_command)

        await listener(data={"servent_id": "test_app-other", "command": {"state": True}})

        assert received == []

    async def test_empty_command_warns_and_ignores(self) -> None:
        received: list[SirenCommand] = []

        async def on_command(command: SirenCommand) -> None:
            received.append(command)

        _, listener, _, logger = await _create_siren_with_captured_listener(on_command=on_command)

        await listener(data={"servent_id": "test_app-alarm", "command": {}})

        assert received == []
        assert logger.warning.called


# ---------------------------------------------------------------------------
# report(): bool state mapping
# ---------------------------------------------------------------------------


class TestSirenReport:
    async def test_report_on(self) -> None:
        siren, _, mock_hass, _ = await _create_siren_with_captured_listener()

        await siren.report(state=True)

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["servent_id"] == "test_app-alarm"
        assert call_kwargs["state"] == {"state": True}

    async def test_report_off(self) -> None:
        siren, _, mock_hass, _ = await _create_siren_with_captured_listener()

        await siren.report(state=False)

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        # False is a real value and must NOT be treated as "absent"
        assert call_kwargs["state"] == {"state": False}

    async def test_report_omits_none_state(self) -> None:
        siren, _, mock_hass, _ = await _create_siren_with_captured_listener()

        await siren.report(attributes={"last_trigger": "motion"})

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["state"] == {}
        assert call_kwargs["attributes"] == {"last_trigger": "motion"}

    async def test_report_custom_attributes_passthrough(self) -> None:
        siren, _, mock_hass, _ = await _create_siren_with_captured_listener()

        await siren.report(state=True, attributes={"custom": "x"})

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["attributes"] == {"custom": "x"}

    async def test_set_to_raises_not_implemented(self) -> None:
        siren, _, _, _ = await _create_siren_with_captured_listener()

        with pytest.raises(NotImplementedError):
            await siren.set_to(True)  # noqa: FBT003


# ---------------------------------------------------------------------------
# Ack timeout
# ---------------------------------------------------------------------------


class TestSirenAckTimeout:
    async def test_no_ack_warns_after_timeout(self) -> None:
        async def on_command(command: SirenCommand) -> None: ...

        _, listener, _, logger = await _create_siren_with_captured_listener(
            on_command=on_command,
            ack_timeout=0.02,
        )

        await listener(data={"servent_id": "test_app-alarm", "command": {"state": True}})

        logger.warning.reset_mock()
        await asyncio.sleep(0.05)

        assert logger.warning.called
        assert "report()" in logger.warning.call_args.args[0]

    async def test_report_cancels_ack_timer(self) -> None:
        holder: list[ServEntSiren] = []

        async def on_command(command: SirenCommand) -> None:
            await holder[0].report(state=command.state)

        siren, listener, _, logger = await _create_siren_with_captured_listener(
            on_command=on_command,
            ack_timeout=0.02,
        )
        holder.append(siren)

        await listener(data={"servent_id": "test_app-alarm", "command": {"state": True}})

        logger.warning.reset_mock()
        await asyncio.sleep(0.05)

        assert not logger.warning.called

    async def test_optimistic_has_no_ack_timer(self) -> None:
        async def on_command(command: SirenCommand) -> None: ...

        siren, listener, _, logger = await _create_siren_with_captured_listener(
            on_command=on_command,
            optimistic=True,
            ack_timeout=0.02,
        )

        await listener(data={"servent_id": "test_app-alarm", "command": {"state": True}})

        logger.warning.reset_mock()
        await asyncio.sleep(0.05)

        assert not logger.warning.called
        assert siren._pending_ack_handle is None  # noqa: SLF001


# ---------------------------------------------------------------------------
# Failure isolation
# ---------------------------------------------------------------------------


class TestSirenCommandFailure:
    async def test_exception_in_on_command_leaves_state_untouched(self) -> None:
        async def on_command(command: SirenCommand) -> None:
            raise RuntimeError("siren hardware fault")

        siren, listener, mock_hass, _ = await _create_siren_with_captured_listener(
            on_command=on_command,
            ack_timeout=0.02,
        )

        with pytest.raises(RuntimeError):
            await listener(data={"servent_id": "test_app-alarm", "command": {"state": True}})

        assert not mock_hass.services.servents.update_state.called
        assert siren._pending_ack_handle is None  # noqa: SLF001


# ---------------------------------------------------------------------------
# State accessors + availability inheritance
# ---------------------------------------------------------------------------


class TestSirenState:
    async def test_get_state_returns_bool(self) -> None:
        siren, _, mock_hass, _ = await _create_siren_with_captured_listener()

        full_state = MagicMock()
        full_state.state = "on"
        mock_hass.get_full_state.return_value = full_state

        assert siren.get_state() is True
        assert siren.is_on() is True
        assert siren.is_off() is False

        full_state.state = "off"
        assert siren.get_state() is False
        assert siren.is_on() is False
        assert siren.is_off() is True

        full_state.state = "unknown"
        assert siren.get_state() is None

    async def test_availability_helpers_inherited(self) -> None:
        siren, _, mock_hass, _ = await _create_siren_with_captured_listener()

        await siren.set_unavailable()
        assert siren.is_unavailable() is True
        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["available"] is False

        await siren.set_available()
        assert siren.is_unavailable() is False

    async def test_report_restores_availability(self) -> None:
        siren, _, mock_hass, _ = await _create_siren_with_captured_listener()

        await siren.set_unavailable()
        assert siren.is_unavailable() is True

        await siren.report(state=False)
        assert siren.is_unavailable() is False
        assert mock_hass.services.servents.update_state.call_args.kwargs["available"] is True
