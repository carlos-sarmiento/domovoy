"""Tests for controllable lock servent (command/ack protocol).

Lock extends the command/ack protocol unchanged. These tests cover:

- config wire shape (supports_open, code_format, optimistic),
- command parsing incl. partial intent + unknown-key tolerance + code payload,
- report() state mapping (lock state string -> dict payload),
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
    LockCommand,
    LockConfig,
)
from domovoy.plugins.servents.entities import ServEntLock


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
    mock_hass.get_entity_id_by_attribute.return_value = ["lock.test_entity"]


async def _create_lock_with_captured_listener(
    *,
    optimistic: bool = False,
    ack_timeout: float = 30.0,
    on_command: Any = None,
    **create_kwargs: Any,
) -> tuple[ServEntLock, Any, MagicMock, MagicMock]:
    """Create a lock entity and capture the registered command listener."""
    plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
    _setup_creation_mocks(mock_hass)

    captured: dict[str, Any] = {}

    def capture_listen_event(event: str, callback: Any, **kwargs: Any) -> str:
        captured["callback"] = callback
        return "cb_captured"

    mock_callbacks.listen_event.side_effect = capture_listen_event

    if on_command is None:

        async def _default_on_command(command: LockCommand) -> None: ...

        on_command = _default_on_command

    lock = await plugin.create_lock(
        servent_id="gate",
        name="Driveway Gate",
        on_command=on_command,
        optimistic=optimistic,
        ack_timeout=ack_timeout,
        **create_kwargs,
    )
    wrapper_logger = cast("MagicMock", cast("Any", plugin)._wrapper.logger)
    return lock, captured["callback"], mock_hass, wrapper_logger


# ---------------------------------------------------------------------------
# Config wire shape
# ---------------------------------------------------------------------------


class TestLockConfigWireShape:
    def test_defaults(self) -> None:
        cfg = LockConfig(servent_id="x", name="X")
        assert cfg.supports_open is False
        assert cfg.code_format is None
        assert cfg.optimistic is False
        assert cfg.entity_type == ControllableEntityType.LOCK

    def test_wire_shape_mirrors_feature_flags(self) -> None:
        from serde import to_dict

        from domovoy.core.utils import strip_none_and_enums_from_containers

        cfg = LockConfig(
            servent_id="g",
            name="G",
            supports_open=True,
            code_format=r"^\d{4}$",
            optimistic=True,
        )
        d = strip_none_and_enums_from_containers(to_dict(cfg))
        assert d["entity_type"] == "lock"
        assert d["supports_open"] is True
        assert d["code_format"] == r"^\d{4}$"
        assert d["optimistic"] is True

    def test_wire_shape_strips_unset_code_format(self) -> None:
        from serde import to_dict

        from domovoy.core.utils import strip_none_and_enums_from_containers

        cfg = LockConfig(servent_id="g", name="G")
        d = strip_none_and_enums_from_containers(to_dict(cfg))
        assert "code_format" not in d
        assert d["supports_open"] is False


# ---------------------------------------------------------------------------
# Command dataclass parsing
# ---------------------------------------------------------------------------


class TestLockCommand:
    def test_partial_intent_lock_action(self) -> None:
        cmd = LockCommand.from_event_data({"action": "lock"})
        assert cmd.action == "lock"
        assert cmd.code is None
        assert not cmd.is_empty()

    def test_unlock_with_code(self) -> None:
        cmd = LockCommand.from_event_data({"action": "unlock", "code": "1234"})
        assert cmd.action == "unlock"
        assert cmd.code == "1234"

    def test_open_action(self) -> None:
        cmd = LockCommand.from_event_data({"action": "open"})
        assert cmd.action == "open"

    def test_unknown_keys_ignored(self) -> None:
        cmd = LockCommand.from_event_data({"action": "lock", "user_id": "abc", "extra": 1})
        assert cmd.action == "lock"

    def test_empty_command(self) -> None:
        assert LockCommand().is_empty()
        assert LockCommand.from_event_data({}).is_empty()

    def test_command_is_frozen(self) -> None:
        cmd = LockCommand(action="lock")
        with pytest.raises(Exception):  # noqa: B017, PT011
            cmd.action = "unlock"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Entity creation + listener wiring
# ---------------------------------------------------------------------------


class TestLockCreation:
    async def test_create_lock_sends_payload_and_registers_listener(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        _setup_creation_mocks(mock_hass)
        mock_callbacks.listen_event.return_value = "cb_lock_1"

        async def on_command(command: LockCommand) -> None: ...

        lock = await plugin.create_lock(
            servent_id="driveway_gate",
            name="Driveway Gate",
            on_command=on_command,
            supports_open=True,
            code_format=r"^\d{4}$",
        )

        assert isinstance(lock, ServEntLock)
        assert lock.entity_config.servent_id == "test_app-driveway_gate"
        assert lock.type == ControllableEntityType.LOCK
        assert lock.listener_id == "cb_lock_1"

        payload = mock_hass.services.servents.create_entity.call_args.kwargs["entities"][0]
        assert payload["entity_type"] == "lock"
        assert payload["supports_open"] is True
        assert payload["code_format"] == r"^\d{4}$"
        assert "device_definition" in payload

        event_name = mock_callbacks.listen_event.call_args.args[0]
        assert event_name == SERVENT_ENTITY_COMMAND_EVENT

    async def test_lock_tracked_in_inventory(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        _setup_creation_mocks(mock_hass)
        mock_callbacks.listen_event.return_value = "cb"

        lock = await plugin.create_lock(
            servent_id="gate",
            name="Gate",
            on_command=lambda _c: None,
        )

        owned = plugin.get_owned_entities()
        assert lock in owned
        listed = plugin.list_entities()
        assert any(e["servent_id"] == "test_app-gate" and e["entity_type"] == "lock" for e in listed)


# ---------------------------------------------------------------------------
# Command dispatch
# ---------------------------------------------------------------------------


class TestLockCommandDispatch:
    async def test_command_dispatched_to_async_callback(self) -> None:
        received: list[LockCommand] = []

        async def on_command(command: LockCommand) -> None:
            received.append(command)

        _, listener, _, _ = await _create_lock_with_captured_listener(on_command=on_command)

        await listener(
            data={
                "servent_id": "test_app-gate",
                "entity_type": "lock",
                "command": {"action": "unlock", "code": "1234"},
            },
        )

        assert received == [LockCommand(action="unlock", code="1234")]

    async def test_command_dispatched_to_sync_callback(self) -> None:
        received: list[LockCommand] = []

        def on_command(command: LockCommand) -> None:
            received.append(command)

        _, listener, _, _ = await _create_lock_with_captured_listener(on_command=on_command)

        await listener(data={"servent_id": "test_app-gate", "command": {"action": "lock"}})

        assert received == [LockCommand(action="lock")]

    async def test_command_for_other_servent_id_ignored(self) -> None:
        received: list[LockCommand] = []

        async def on_command(command: LockCommand) -> None:
            received.append(command)

        _, listener, _, _ = await _create_lock_with_captured_listener(on_command=on_command)

        await listener(data={"servent_id": "test_app-other", "command": {"action": "lock"}})

        assert received == []

    async def test_empty_command_warns_and_ignores(self) -> None:
        received: list[LockCommand] = []

        async def on_command(command: LockCommand) -> None:
            received.append(command)

        _, listener, _, logger = await _create_lock_with_captured_listener(on_command=on_command)

        await listener(data={"servent_id": "test_app-gate", "command": {}})

        assert received == []
        assert logger.warning.called


# ---------------------------------------------------------------------------
# report(): state mapping
# ---------------------------------------------------------------------------


class TestLockReport:
    async def test_report_state(self) -> None:
        lock, _, mock_hass, _ = await _create_lock_with_captured_listener()

        await lock.report(state="locked")

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["servent_id"] == "test_app-gate"
        assert call_kwargs["state"] == {"state": "locked"}

    async def test_report_transitional_states(self) -> None:
        lock, _, mock_hass, _ = await _create_lock_with_captured_listener()

        await lock.report(state="unlocking")
        assert mock_hass.services.servents.update_state.call_args.kwargs["state"] == {"state": "unlocking"}

        await lock.report(state="jammed")
        assert mock_hass.services.servents.update_state.call_args.kwargs["state"] == {"state": "jammed"}

    async def test_report_omits_none_state(self) -> None:
        lock, _, mock_hass, _ = await _create_lock_with_captured_listener()

        await lock.report(attributes={"battery": 90})

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["state"] == {}
        assert call_kwargs["attributes"] == {"battery": 90}

    async def test_report_custom_attributes_passthrough(self) -> None:
        lock, _, mock_hass, _ = await _create_lock_with_captured_listener()

        await lock.report(state="locked", attributes={"custom": "x"})

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["attributes"] == {"custom": "x"}

    async def test_set_to_raises_not_implemented(self) -> None:
        lock, _, _, _ = await _create_lock_with_captured_listener()

        with pytest.raises(NotImplementedError):
            await lock.set_to("locked")


# ---------------------------------------------------------------------------
# Ack timeout
# ---------------------------------------------------------------------------


class TestLockAckTimeout:
    async def test_no_ack_warns_after_timeout(self) -> None:
        async def on_command(command: LockCommand) -> None: ...

        _, listener, _, logger = await _create_lock_with_captured_listener(
            on_command=on_command,
            ack_timeout=0.02,
        )

        await listener(data={"servent_id": "test_app-gate", "command": {"action": "lock"}})

        logger.warning.reset_mock()
        await asyncio.sleep(0.05)

        assert logger.warning.called
        assert "report()" in logger.warning.call_args.args[0]

    async def test_report_cancels_ack_timer(self) -> None:
        holder: list[ServEntLock] = []

        async def on_command(command: LockCommand) -> None:
            await holder[0].report(state="locked")

        lock, listener, _, logger = await _create_lock_with_captured_listener(
            on_command=on_command,
            ack_timeout=0.02,
        )
        holder.append(lock)

        await listener(data={"servent_id": "test_app-gate", "command": {"action": "lock"}})

        logger.warning.reset_mock()
        await asyncio.sleep(0.05)

        assert not logger.warning.called

    async def test_optimistic_has_no_ack_timer(self) -> None:
        async def on_command(command: LockCommand) -> None: ...

        lock, listener, _, logger = await _create_lock_with_captured_listener(
            on_command=on_command,
            optimistic=True,
            ack_timeout=0.02,
        )

        await listener(data={"servent_id": "test_app-gate", "command": {"action": "lock"}})

        logger.warning.reset_mock()
        await asyncio.sleep(0.05)

        assert not logger.warning.called
        assert lock._pending_ack_handle is None  # noqa: SLF001


# ---------------------------------------------------------------------------
# Failure isolation
# ---------------------------------------------------------------------------


class TestLockCommandFailure:
    async def test_exception_in_on_command_leaves_state_untouched(self) -> None:
        async def on_command(command: LockCommand) -> None:
            raise RuntimeError("relay unreachable")

        lock, listener, mock_hass, _ = await _create_lock_with_captured_listener(
            on_command=on_command,
            ack_timeout=0.02,
        )

        with pytest.raises(RuntimeError):
            await listener(data={"servent_id": "test_app-gate", "command": {"action": "unlock"}})

        assert not mock_hass.services.servents.update_state.called
        assert lock._pending_ack_handle is None  # noqa: SLF001


# ---------------------------------------------------------------------------
# State accessors + availability inheritance
# ---------------------------------------------------------------------------


class TestLockState:
    async def test_get_state_returns_lock_state(self) -> None:
        lock, _, mock_hass, _ = await _create_lock_with_captured_listener()

        full_state = MagicMock()
        full_state.state = "locked"
        mock_hass.get_full_state.return_value = full_state

        assert lock.get_state() == "locked"
        assert lock.is_locked() is True
        assert lock.is_unlocked() is False

        full_state.state = "unlocked"
        assert lock.get_state() == "unlocked"
        assert lock.is_locked() is False
        assert lock.is_unlocked() is True

        full_state.state = "unknown"
        assert lock.get_state() is None

    async def test_get_state_transitional_values(self) -> None:
        lock, _, mock_hass, _ = await _create_lock_with_captured_listener()

        full_state = MagicMock()
        mock_hass.get_full_state.return_value = full_state

        for value in ("locking", "unlocking", "jammed", "opening", "open"):
            full_state.state = value
            assert lock.get_state() == value

    async def test_availability_helpers_inherited(self) -> None:
        lock, _, mock_hass, _ = await _create_lock_with_captured_listener()

        await lock.set_unavailable()
        assert lock.is_unavailable() is True
        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["available"] is False

        await lock.set_available()
        assert lock.is_unavailable() is False

    async def test_report_restores_availability(self) -> None:
        lock, _, mock_hass, _ = await _create_lock_with_captured_listener()

        await lock.set_unavailable()
        assert lock.is_unavailable() is True

        await lock.report(state="locked")
        assert lock.is_unavailable() is False
        assert mock_hass.services.servents.update_state.call_args.kwargs["available"] is True
