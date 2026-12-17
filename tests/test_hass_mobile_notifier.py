"""Tests for Actionable mobile notifications helper.

Covers:
- MobileNotifier.send(): correct service call payload shape (golden test).
- MobileNotifier.ask(): resolves on matching action event.
- MobileNotifier.ask(): ignores non-matching action IDs (different prefix, different ask).
- MobileNotifier.ask(): returns None on timeout.
- MobileNotifier.ask(): multiple concurrent asks don't cross-talk.
- MobileNotifier.ask(): cleans up listener on answer and on timeout.
- HassPlugin.notify(): normalises the service name prefix.
- HassPlugin.notify(): raises DomovoyHassNotEnabledError when HA is disabled.
- _to_action_id(): normalisation helper.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.applications.types import Interval
from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.errors import DomovoyHassNotEnabledError
from domovoy.plugins.hass import HassPlugin
from domovoy.plugins.hass.domains import LightEntity
from domovoy.plugins.hass.events import MobileAppNotificationAction
from domovoy.plugins.hass.notify import MobileNotifier, _to_action_id


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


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


class _FakeHassCore:
    """Minimal HassCore stub: records call_service invocations."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def entity_exists_in_cache(self, _entity_id: Any) -> bool:
        return True

    async def call_service(
        self,
        *,
        domain: str,
        service: str,
        service_data: dict[str, Any] | None = None,
        entity_id: Any = None,
        area_id: Any = None,
        floor_id: Any = None,
        device_id: Any = None,
        label_id: Any = None,
        return_response: bool = False,
    ) -> dict[str, Any] | None:
        self.calls.append(
            {
                "domain": domain,
                "service": service,
                "service_data": service_data,
            }
        )
        return None

    async def get_service_definitions(self) -> dict[str, Any]:
        return {}

    def get_registry_areas(self) -> dict[str, Any]:
        return {}

    def get_registry_floors(self) -> dict[str, Any]:
        return {}

    def get_registry_devices(self) -> dict[str, Any]:
        return {}

    def get_registry_labels(self) -> dict[str, Any]:
        return {}


class _FakeCallbacksPlugin:
    """Minimal callbacks plugin stub for mobile notifier tests."""

    def __init__(self) -> None:
        self._registered: dict[str, Any] = {}  # listener_id -> typed-event callback
        self._cancelled: list[str] = []
        self._next_id = 0

    def listen_typed_event(
        self,
        event_type: Any,
        callback: Any,
        *,
        events: Any = None,
        oneshot: bool = False,
    ) -> str:
        lid = f"listener-{self._next_id}"
        self._next_id += 1
        self._registered[lid] = callback
        return lid

    def cancel_callback(self, callback_id: str) -> None:
        self._cancelled.append(callback_id)

    def fire(self, action: str, *, tag: str | None = None, device_id: str | None = None) -> None:
        """Simulate a mobile_app_notification_action event arriving."""
        ev = MobileAppNotificationAction(action=action, tag=tag, device_id=device_id)
        for cb in list(self._registered.values()):
            cb(ev)


def _make_notifier(
    service: str = "notify.mobile_app_phone",
) -> tuple[MobileNotifier, _FakeHassCore, _FakeCallbacksPlugin]:
    wrapper = _make_wrapper()
    hass_core = _FakeHassCore()
    plugin = HassPlugin("hass", wrapper, hass_core)  # type: ignore[arg-type]
    cbs = _FakeCallbacksPlugin()
    # Inject fakes bypassing prepare()
    plugin._HassPlugin__callbacks = cbs  # type: ignore[attr-defined]
    plugin._HassPlugin__hass = hass_core  # type: ignore[attr-defined]
    notifier = MobileNotifier(plugin, cbs, service)  # type: ignore[arg-type]
    return notifier, hass_core, cbs


# ---------------------------------------------------------------------------
# _to_action_id normalisation
# ---------------------------------------------------------------------------


class TestToActionId:
    def test_simple_word(self) -> None:
        assert _to_action_id("Ignore") == "IGNORE"

    def test_two_words(self) -> None:
        assert _to_action_id("Close it") == "CLOSE_IT"

    def test_special_chars(self) -> None:
        assert _to_action_id("Say hello!") == "SAY_HELLO"

    def test_already_upper(self) -> None:
        assert _to_action_id("OPEN_DOOR") == "OPEN_DOOR"

    def test_empty_label_returns_action(self) -> None:
        assert _to_action_id("") == "ACTION"

    def test_consecutive_spaces_collapsed(self) -> None:
        result = _to_action_id("hello   world")
        assert "__" not in result
        assert result == "HELLO_WORLD"


# ---------------------------------------------------------------------------
# send() payload shape (golden test)
# ---------------------------------------------------------------------------


class TestMobileNotifierSend:
    @pytest.mark.asyncio
    async def test_minimal_send(self) -> None:
        notifier, hass_core, _cbs = _make_notifier()
        await notifier.send("Hello")
        assert len(hass_core.calls) == 1
        call = hass_core.calls[0]
        assert call["domain"] == "notify"
        assert call["service"] == "mobile_app_phone"
        assert call["service_data"] == {"message": "Hello"}

    @pytest.mark.asyncio
    async def test_send_with_title_and_tag(self) -> None:
        notifier, hass_core, _cbs = _make_notifier()
        await notifier.send("Doorbell", title="Front door", tag="doorbell")
        call = hass_core.calls[0]
        assert call["service_data"]["message"] == "Doorbell"
        assert call["service_data"]["title"] == "Front door"
        assert call["service_data"]["data"]["tag"] == "doorbell"

    @pytest.mark.asyncio
    async def test_send_with_image(self) -> None:
        notifier, hass_core, _cbs = _make_notifier()
        await notifier.send("Motion detected", image="/api/camera_proxy/camera.door")
        call = hass_core.calls[0]
        assert call["service_data"]["data"]["image"] == "/api/camera_proxy/camera.door"

    @pytest.mark.asyncio
    async def test_send_critical_sets_ios_and_android_fields(self) -> None:
        notifier, hass_core, _cbs = _make_notifier()
        await notifier.send("ALARM", critical=True)
        call = hass_core.calls[0]
        data = call["service_data"]["data"]
        assert data["push"]["sound"]["critical"] == 1  # iOS critical flag
        assert data["ttl"] == 0  # Android TTL-0
        assert data["priority"] == "high"  # Android high priority

    @pytest.mark.asyncio
    async def test_send_extra_kwargs_merged_into_data(self) -> None:
        notifier, hass_core, _cbs = _make_notifier()
        await notifier.send("Test", channel="urgent")
        call = hass_core.calls[0]
        assert call["service_data"]["data"]["channel"] == "urgent"


# ---------------------------------------------------------------------------
# ask() resolves on matching action event
# ---------------------------------------------------------------------------


class TestMobileNotifierAsk:
    @pytest.mark.asyncio
    async def test_ask_resolves_on_matching_action(self) -> None:
        notifier, hass_core, cbs = _make_notifier()

        # Schedule the simulated tap after ask() sets up the listener
        async def _tap_after_notify() -> None:
            await asyncio.sleep(0)  # yield so ask() registers listener and sends notify
            # find the action id from the notification payload
            notify_call = hass_core.calls[0]
            ha_actions = notify_call["service_data"]["data"]["actions"]
            # tap the first action
            cbs.fire(ha_actions[0]["action"])

        task = asyncio.create_task(_tap_after_notify())
        choice = await notifier.ask("Garage open?", actions=["Close it", "Ignore"])
        await task
        assert choice == "Close it"

    @pytest.mark.asyncio
    async def test_ask_resolves_second_action(self) -> None:
        notifier, hass_core, cbs = _make_notifier()

        async def _tap() -> None:
            await asyncio.sleep(0)
            ha_actions = hass_core.calls[0]["service_data"]["data"]["actions"]
            cbs.fire(ha_actions[1]["action"])  # second button: "Ignore"

        task = asyncio.create_task(_tap())
        choice = await notifier.ask("Garage open?", actions=["Close it", "Ignore"])
        await task
        assert choice == "Ignore"

    @pytest.mark.asyncio
    async def test_ask_ignores_unrelated_action_ids(self) -> None:
        """An event whose action id doesn't match this ask's prefix must be ignored."""
        notifier, hass_core, cbs = _make_notifier()

        async def _fire_unrelated_then_match() -> None:
            await asyncio.sleep(0)
            # Fire a completely unrelated action first
            cbs.fire("SOME_OTHER_APP_ACTION")
            await asyncio.sleep(0)
            # Now fire the real action
            ha_actions = hass_core.calls[0]["service_data"]["data"]["actions"]
            cbs.fire(ha_actions[0]["action"])

        task = asyncio.create_task(_fire_unrelated_then_match())
        choice = await notifier.ask("Test", actions=["Proceed"])
        await task
        assert choice == "Proceed"

    @pytest.mark.asyncio
    async def test_ask_returns_none_on_timeout(self) -> None:
        notifier, _hass_core, _cbs = _make_notifier()
        # No event fires — should timeout and return None
        result = await notifier.ask(
            "Will you respond?",
            actions=["Yes", "No"],
            timeout=Interval(milliseconds=30),
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_ask_cancels_listener_on_answer(self) -> None:
        notifier, hass_core, cbs = _make_notifier()

        async def _tap() -> None:
            await asyncio.sleep(0)
            ha_actions = hass_core.calls[0]["service_data"]["data"]["actions"]
            cbs.fire(ha_actions[0]["action"])

        task = asyncio.create_task(_tap())
        await notifier.ask("Test", actions=["OK"])
        await task

        assert len(cbs._cancelled) == 1, "Listener must be cancelled exactly once after answer"

    @pytest.mark.asyncio
    async def test_ask_cancels_listener_on_timeout(self) -> None:
        notifier, _hass_core, cbs = _make_notifier()
        await notifier.ask(
            "Test",
            actions=["Yes"],
            timeout=Interval(milliseconds=30),
        )
        assert len(cbs._cancelled) == 1, "Listener must be cancelled on timeout"

    @pytest.mark.asyncio
    async def test_ask_payload_shape(self) -> None:
        """Golden test: the notify service call must carry an 'actions' list in data."""
        notifier, hass_core, cbs = _make_notifier()

        async def _tap() -> None:
            await asyncio.sleep(0)
            cbs.fire(hass_core.calls[0]["service_data"]["data"]["actions"][0]["action"])

        task = asyncio.create_task(_tap())
        await notifier.ask("Choose", actions=["Close it", "Ignore"], title="Heads up", tag="garage")
        await task

        call = hass_core.calls[0]
        assert call["domain"] == "notify"
        sd = call["service_data"]
        assert sd["message"] == "Choose"
        assert sd["title"] == "Heads up"
        data = sd["data"]
        assert data["tag"] == "garage"
        actions = data["actions"]
        assert len(actions) == 2
        # Each action has 'action' (internal id) and 'title' (the human label)
        for i, label in enumerate(["Close it", "Ignore"]):
            assert actions[i]["title"] == label
            assert "DOMOVOY_" in actions[i]["action"]
        # The internal action IDs must be distinct
        ids = [a["action"] for a in actions]
        assert len(set(ids)) == 2

    @pytest.mark.asyncio
    async def test_ask_raises_value_error_on_empty_actions(self) -> None:
        notifier, _hass_core, _cbs = _make_notifier()
        with pytest.raises(ValueError, match="at least one action"):
            await notifier.ask("Test", actions=[])

    @pytest.mark.asyncio
    async def test_concurrent_asks_dont_cross_talk(self) -> None:
        """Two concurrent ask() calls must not satisfy each other's futures."""
        notifier_a, hass_a, cbs = _make_notifier()
        # Second notifier shares the same fake callbacks plugin
        wrapper = _make_wrapper()
        hass_core_b = _FakeHassCore()
        plugin_b = HassPlugin("hass", wrapper, hass_core_b)  # type: ignore[arg-type]
        plugin_b._HassPlugin__callbacks = cbs  # type: ignore[attr-defined]
        plugin_b._HassPlugin__hass = hass_core_b  # type: ignore[attr-defined]
        notifier_b = MobileNotifier(plugin_b, cbs, "notify.mobile_app_phone")  # type: ignore[arg-type]

        results: list[str | None] = []

        async def ask_a() -> None:
            r = await notifier_a.ask("Question A", actions=["Yes A", "No A"])
            results.append(r)

        async def ask_b() -> None:
            r = await notifier_b.ask("Question B", actions=["Yes B", "No B"])
            results.append(r)

        async def _fire_both() -> None:
            await asyncio.sleep(0)
            # Fire action for ask A
            actions_a = hass_a.calls[0]["service_data"]["data"]["actions"]
            # Fire action for ask B
            actions_b = hass_core_b.calls[0]["service_data"]["data"]["actions"]
            cbs.fire(actions_a[0]["action"])  # "Yes A" for ask A
            cbs.fire(actions_b[1]["action"])  # "No B" for ask B

        task_a = asyncio.create_task(ask_a())
        task_b = asyncio.create_task(ask_b())
        fire_task = asyncio.create_task(_fire_both())

        await asyncio.gather(task_a, task_b, fire_task)

        assert "Yes A" in results
        assert "No B" in results
        # Neither cross-talk: ask_a should not have "No B", ask_b should not have "Yes A"
        assert results.count(None) == 0

    @pytest.mark.asyncio
    async def test_ask_without_timeout_no_timeout_error(self) -> None:
        """ask() without a timeout parameter must resolve without raising TimeoutError."""
        notifier, hass_core, cbs = _make_notifier()

        async def _tap() -> None:
            await asyncio.sleep(0)
            cbs.fire(hass_core.calls[0]["service_data"]["data"]["actions"][0]["action"])

        task = asyncio.create_task(_tap())
        choice = await notifier.ask("Test", actions=["OK"])
        await task
        assert choice == "OK"


# ---------------------------------------------------------------------------
# HassPlugin.notify() integration
# ---------------------------------------------------------------------------


class TestHassPluginNotify:
    def test_notify_raises_when_hass_disabled(self, mock_app_wrapper: AppWrapper) -> None:
        plugin = HassPlugin("hass", mock_app_wrapper, None)  # type: ignore[arg-type]
        plugin._HassPlugin__callbacks = MagicMock()  # type: ignore[attr-defined]
        with pytest.raises(DomovoyHassNotEnabledError):
            plugin.notify("mobile_app_phone")

    def test_notify_adds_notify_prefix(self, mock_app_wrapper: AppWrapper) -> None:
        hass_core = _FakeHassCore()
        plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
        plugin._HassPlugin__callbacks = _FakeCallbacksPlugin()  # type: ignore[attr-defined]
        plugin._HassPlugin__hass = hass_core  # type: ignore[attr-defined]

        notifier = plugin.notify("mobile_app_carlos_phone")
        assert notifier._service_name == "notify.mobile_app_carlos_phone"

    def test_notify_keeps_full_service_name(self, mock_app_wrapper: AppWrapper) -> None:
        hass_core = _FakeHassCore()
        plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
        plugin._HassPlugin__callbacks = _FakeCallbacksPlugin()  # type: ignore[attr-defined]
        plugin._HassPlugin__hass = hass_core  # type: ignore[attr-defined]

        notifier = plugin.notify("notify.mobile_app_carlos_phone")
        assert notifier._service_name == "notify.mobile_app_carlos_phone"

    def test_notify_returns_mobile_notifier(self, mock_app_wrapper: AppWrapper) -> None:
        hass_core = _FakeHassCore()
        plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
        plugin._HassPlugin__callbacks = _FakeCallbacksPlugin()  # type: ignore[attr-defined]
        plugin._HassPlugin__hass = hass_core  # type: ignore[attr-defined]

        notifier = plugin.notify("mobile_app_phone")
        assert isinstance(notifier, MobileNotifier)
