"""Tests for typed wrappers for well-known HA events.

Covers:
- Each typed event parses a realistic payload dict into its dataclass.
- Malformed payloads log a warning and are dropped without raising.
- listen_typed_event registers through the normal callbacks plugin
  (event callbacks land in wrapper.event_callbacks, so cleanup on
  termination is inherited).
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.services.callback_register import CallbackRegister
from domovoy.core.services.event_listener import EventListener
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.plugins.callbacks import CallbacksPlugin
from domovoy.plugins.hass.events import (
    AutomationTriggered,
    CallService,
    MobileAppNotificationAction,
    ScriptStarted,
    TimerFinished,
    ZhaEvent,
    parse_event_or_none,
)

# ---------------------------------------------------------------------------
# Helpers (mirrors tests/test_listeners.py plumbing)
# ---------------------------------------------------------------------------


class _FakeConfig:
    timezone = "UTC"

    def get_timezone(self):
        import pytz

        return pytz.timezone(self.timezone)

    def get_astral_location(self):
        return None


def _patch_config():
    cfg = _FakeConfig()
    return [
        patch("domovoy.plugins.callbacks.get_main_config", return_value=cfg),
        patch("domovoy.core.utils.get_main_config", return_value=cfg),
        patch("domovoy.core.services.callback_register.get_main_config", return_value=cfg),
        patch("domovoy.core.app_infra.get_main_config", return_value=cfg),
    ]


def _make_register() -> tuple[CallbackRegister, EventListener]:
    event_listener = EventListener(
        DomovoyServiceResources(
            start_dependent_apps_callback=AsyncMock(),
            stop_dependent_apps_callback=AsyncMock(),
            get_all_apps_by_name=AsyncMock(return_value={}),
        ),
    )
    resources = DomovoyServiceResources(
        start_dependent_apps_callback=AsyncMock(),
        stop_dependent_apps_callback=AsyncMock(),
        get_all_apps_by_name=AsyncMock(return_value={}),
    )
    with patch("domovoy.core.services.callback_register.get_main_config", return_value=_FakeConfig()):
        register = CallbackRegister(resources, event_listener)
    register.start()
    event_listener.start()
    return register, event_listener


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


def _make_plugin(
    wrapper: AppWrapper | None = None,
) -> tuple[CallbacksPlugin, AppWrapper, CallbackRegister, EventListener]:
    register, event_listener = _make_register()
    w = wrapper or _make_wrapper()
    plugin = CallbacksPlugin("callbacks", w, register)
    plugin._CallbacksPlugin__hass = None  # type: ignore[attr-defined]
    return plugin, w, register, event_listener


# ---------------------------------------------------------------------------
# Payload parsing: realistic payloads for each typed event
# ---------------------------------------------------------------------------


class TestEventPayloadParsing:
    def test_automation_triggered(self) -> None:
        ev = AutomationTriggered.from_event_data(
            {
                "entity_id": "automation.wake_up",
                "name": "Wake Up",
                "source": "state of binary_sensor.bed_occupancy",
            },
        )
        assert ev.entity_id == "automation.wake_up"
        assert ev.name == "Wake Up"
        assert ev.source == "state of binary_sensor.bed_occupancy"
        assert AutomationTriggered.event_name == "automation_triggered"

    def test_automation_triggered_without_source(self) -> None:
        ev = AutomationTriggered.from_event_data(
            {"entity_id": "automation.x", "name": "X"},
        )
        assert ev.source is None

    def test_script_started(self) -> None:
        ev = ScriptStarted.from_event_data(
            {"entity_id": "script.goodnight", "name": "Goodnight"},
        )
        assert ev.entity_id == "script.goodnight"
        assert ev.name == "Goodnight"
        assert ScriptStarted.event_name == "script_started"

    def test_timer_finished(self) -> None:
        ev = TimerFinished.from_event_data(
            {"entity_id": "timer.laundry", "finished_at": "2026-07-02T10:00:00+00:00"},
        )
        assert ev.entity_id == "timer.laundry"
        assert ev.finished_at == "2026-07-02T10:00:00+00:00"
        assert TimerFinished.event_name == "timer.finished"

    def test_call_service(self) -> None:
        ev = CallService.from_event_data(
            {
                "domain": "light",
                "service": "turn_on",
                "service_data": {"entity_id": ["light.kitchen"], "brightness": 255},
            },
        )
        assert ev.domain == "light"
        assert ev.service == "turn_on"
        assert ev.service_data["brightness"] == 255
        assert CallService.event_name == "call_service"

    def test_call_service_without_service_data(self) -> None:
        ev = CallService.from_event_data({"domain": "homeassistant", "service": "restart"})
        assert ev.service_data == {}

    def test_zha_event(self) -> None:
        ev = ZhaEvent.from_event_data(
            {
                "device_ieee": "00:11:22:33:44:55:66:77",
                "unique_id": "00:11:22:33:44:55:66:77:1:0x0006",
                "device_id": "abc123def456",
                "endpoint_id": 1,
                "cluster_id": 6,
                "command": "single",
                "args": [0, 1],
                "params": {"press_type": "single"},
            },
        )
        assert ev.command == "single"
        assert ev.device_ieee == "00:11:22:33:44:55:66:77"
        assert ev.endpoint_id == 1
        assert ev.cluster_id == 6
        assert ev.args == [0, 1]
        assert ev.params == {"press_type": "single"}
        assert ZhaEvent.event_name == "zha_event"

    def test_mobile_app_notification_action(self) -> None:
        ev = MobileAppNotificationAction.from_event_data(
            {"action": "OPEN_DOOR", "tag": "door-notification", "device_id": "phone-abc"},
        )
        assert ev.action == "OPEN_DOOR"
        assert ev.tag == "door-notification"
        assert ev.device_id == "phone-abc"
        assert MobileAppNotificationAction.event_name == "mobile_app_notification_action"

    def test_mobile_app_notification_action_minimal(self) -> None:
        """iOS/Android differ in extra fields; only `action` is guaranteed."""
        ev = MobileAppNotificationAction.from_event_data({"action": "SNOOZE"})
        assert ev.action == "SNOOZE"
        assert ev.tag is None
        assert ev.device_id is None

    def test_unknown_keys_are_ignored(self) -> None:
        """HA adds fields across versions; unknown keys must not break parsing."""
        ev = ScriptStarted.from_event_data(
            {"entity_id": "script.x", "name": "X", "brand_new_ha_field": 42},
        )
        assert ev.entity_id == "script.x"

    def test_events_are_frozen(self) -> None:
        ev = ScriptStarted.from_event_data({"entity_id": "script.x", "name": "X"})
        with pytest.raises(AttributeError):
            ev.name = "Y"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# parse_event_or_none: malformed payloads never raise
# ---------------------------------------------------------------------------


class TestParseEventOrNone:
    def test_valid_payload_parses(self) -> None:
        ev = parse_event_or_none(ScriptStarted, {"entity_id": "script.x", "name": "X"})
        assert isinstance(ev, ScriptStarted)

    def test_missing_required_field_returns_none(self) -> None:
        assert parse_event_or_none(AutomationTriggered, {"name": "no entity_id"}) is None

    def test_wrong_type_returns_none(self) -> None:
        assert parse_event_or_none(ZhaEvent, {"command": "single", "endpoint_id": "not-an-int"}) is None

    def test_empty_payload_returns_none(self) -> None:
        assert parse_event_or_none(CallService, {}) is None

    def test_non_dict_payload_returns_none(self) -> None:
        assert parse_event_or_none(CallService, "not a dict") is None  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# listen_typed_event: registration + delivery through the callbacks plugin
# ---------------------------------------------------------------------------


class TestListenTypedEvent:
    @pytest.mark.asyncio
    async def test_typed_callback_receives_parsed_event(self) -> None:
        patchers = _patch_config()
        for p in patchers:
            p.start()
        try:
            plugin, _wrapper, _register, event_listener = _make_plugin()

            received: list[AutomationTriggered] = []

            async def cb(ev: AutomationTriggered) -> None:
                received.append(ev)

            plugin.listen_typed_event(AutomationTriggered, cb)
            await event_listener.publish_event(
                "automation_triggered",
                {"entity_id": "automation.wake_up", "name": "Wake Up", "source": "time"},
            )
            await asyncio.sleep(0.05)

            assert len(received) == 1
            assert isinstance(received[0], AutomationTriggered)
            assert received[0].entity_id == "automation.wake_up"
            assert received[0].name == "Wake Up"
        finally:
            for p in patchers:
                p.stop()

    @pytest.mark.asyncio
    async def test_sync_callback_supported(self) -> None:
        patchers = _patch_config()
        for p in patchers:
            p.start()
        try:
            plugin, _wrapper, _register, event_listener = _make_plugin()

            received: list[ScriptStarted] = []

            def cb(ev: ScriptStarted) -> None:
                received.append(ev)

            plugin.listen_typed_event(ScriptStarted, cb)
            await event_listener.publish_event(
                "script_started",
                {"entity_id": "script.goodnight", "name": "Goodnight"},
            )
            await asyncio.sleep(0.05)

            assert len(received) == 1
            assert received[0].entity_id == "script.goodnight"
        finally:
            for p in patchers:
                p.stop()

    @pytest.mark.asyncio
    async def test_malformed_payload_logs_warning_and_drops(self) -> None:
        patchers = _patch_config()
        for p in patchers:
            p.start()
        try:
            plugin, wrapper, _register, event_listener = _make_plugin()
            wrapper.logger = MagicMock()

            received: list[AutomationTriggered] = []

            async def cb(ev: AutomationTriggered) -> None:
                received.append(ev)

            plugin.listen_typed_event(AutomationTriggered, cb)
            # Missing required entity_id/name -> parse failure.
            await event_listener.publish_event("automation_triggered", {"unexpected": "shape"})
            await asyncio.sleep(0.05)

            assert received == []
            assert wrapper.logger.warning.called
            warning_call = wrapper.logger.warning.call_args
            assert "could not be parsed" in warning_call.args[0]
        finally:
            for p in patchers:
                p.stop()

    @pytest.mark.asyncio
    async def test_registers_through_normal_event_callbacks(self) -> None:
        """The listener must land in wrapper.event_callbacks so app
        termination/hot-reload cleanup is inherited from listen_event."""
        patchers = _patch_config()
        for p in patchers:
            p.start()
        try:
            plugin, wrapper, _register, _event_listener = _make_plugin()

            async def cb(ev: TimerFinished) -> None:
                pass

            callback_id = plugin.listen_typed_event(TimerFinished, cb)

            assert callback_id.startswith("event-")
            assert callback_id in wrapper.event_callbacks
            registration = wrapper.event_callbacks[callback_id]
            assert registration.events == ["timer.finished"]
        finally:
            for p in patchers:
                p.stop()

    @pytest.mark.asyncio
    async def test_events_override(self) -> None:
        """The events= override subscribes to a custom bus event name."""
        patchers = _patch_config()
        for p in patchers:
            p.start()
        try:
            plugin, wrapper, _register, event_listener = _make_plugin()

            received: list[ZhaEvent] = []

            async def cb(ev: ZhaEvent) -> None:
                received.append(ev)

            callback_id = plugin.listen_typed_event(ZhaEvent, cb, events="my_custom_zha_bridge_event")
            assert wrapper.event_callbacks[callback_id].events == ["my_custom_zha_bridge_event"]

            await event_listener.publish_event(
                "my_custom_zha_bridge_event",
                {"command": "double", "endpoint_id": 2},
            )
            await asyncio.sleep(0.05)

            assert len(received) == 1
            assert received[0].command == "double"
        finally:
            for p in patchers:
                p.stop()

    @pytest.mark.asyncio
    async def test_oneshot_cancels_after_first_event(self) -> None:
        patchers = _patch_config()
        for p in patchers:
            p.start()
        try:
            plugin, wrapper, _register, event_listener = _make_plugin()

            received: list[ScriptStarted] = []

            async def cb(ev: ScriptStarted) -> None:
                received.append(ev)

            callback_id = plugin.listen_typed_event(ScriptStarted, cb, oneshot=True)

            payload = {"entity_id": "script.x", "name": "X"}
            await event_listener.publish_event("script_started", payload)
            await asyncio.sleep(0.05)
            await event_listener.publish_event("script_started", payload)
            await asyncio.sleep(0.05)

            assert len(received) == 1
            assert callback_id not in wrapper.event_callbacks
        finally:
            for p in patchers:
                p.stop()

    @pytest.mark.asyncio
    async def test_cancel_callback_removes_listener(self) -> None:
        patchers = _patch_config()
        for p in patchers:
            p.start()
        try:
            plugin, wrapper, _register, event_listener = _make_plugin()

            received: list[CallService] = []

            async def cb(ev: CallService) -> None:
                received.append(ev)

            callback_id = plugin.listen_typed_event(CallService, cb)
            plugin.cancel_callback(callback_id)
            assert callback_id not in wrapper.event_callbacks

            await event_listener.publish_event("call_service", {"domain": "light", "service": "turn_on"})
            await asyncio.sleep(0.05)
            assert received == []
        finally:
            for p in patchers:
                p.stop()
