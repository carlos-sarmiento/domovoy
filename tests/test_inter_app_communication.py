"""Tests for Inter-app communication (local event bus + app handles).

Covers:
- fire/listen roundtrip (single and multiple listeners)
- data payload delivered correctly
- local events are invisible to HA-bus bare-name listen_event listeners
- app handle resolves live app when RUNNING
- app handle returns None for unknown / non-RUNNING apps
- stale-after-reload: resolve-per-call returns new instance after reload
- cross-app method call with exception propagation
- listen_app_event cleanup via cancel_callback
- emit() with no data defaults to {}
- emit() with reserved prefix raises ValueError
- listen_app_event() with reserved prefix raises ValueError
- oneshot listener fires exactly once
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.services.callback_register import CallbackRegister
from domovoy.core.services.event_listener import EventListener
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.plugins.apps import AppsPlugin, _LOCAL_EVENT_PREFIX, _local_event_name
from domovoy.plugins.callbacks import CallbacksPlugin


# ---------------------------------------------------------------------------
# Shared test infrastructure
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


async def _make_register() -> tuple[CallbackRegister, EventListener]:
    """Build a CallbackRegister + EventListener pair with a running scheduler."""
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


def _make_wrapper(
    app_name: str = "test_app",
    *,
    status: AppStatus = AppStatus.RUNNING,
) -> AppWrapper:
    return AppWrapper(
        config=MagicMock(),
        app_name=app_name,
        filepath="/test/path.py",
        module_name="test_module",
        class_name="TestApp",
        status=status,
        logging_config_name="test",
        app_name_for_logs=f"TestApp.{app_name}",
    )


async def _make_plugins(
    app_name: str = "publisher",
    *,
    status: AppStatus = AppStatus.RUNNING,
) -> tuple[AppsPlugin, CallbacksPlugin, AppWrapper, CallbackRegister, EventListener]:
    register, event_listener = await _make_register()
    wrapper = _make_wrapper(app_name, status=status)
    apps_plugin = AppsPlugin("apps", wrapper, register)
    callbacks_plugin = CallbacksPlugin("callbacks", wrapper, register)
    callbacks_plugin._CallbacksPlugin__hass = None  # type: ignore[attr-defined]
    return apps_plugin, callbacks_plugin, wrapper, register, event_listener


# ---------------------------------------------------------------------------
# Namespace helpers
# ---------------------------------------------------------------------------


class TestLocalEventNamespace:
    def test_prefix_constant(self) -> None:
        assert _LOCAL_EVENT_PREFIX == "domovoy.local:"

    def test_local_event_name_adds_prefix(self) -> None:
        assert _local_event_name("occupancy_changed") == "domovoy.local:occupancy_changed"

    def test_local_event_name_is_reversible(self) -> None:
        event = "my_custom_event"
        namespaced = _local_event_name(event)
        assert namespaced.startswith(_LOCAL_EVENT_PREFIX)
        recovered = namespaced[len(_LOCAL_EVENT_PREFIX) :]
        assert recovered == event


# ---------------------------------------------------------------------------
# emit() validation
# ---------------------------------------------------------------------------


class TestEmitValidation:
    @pytest.mark.asyncio
    async def test_emit_raises_on_reserved_prefix(self) -> None:
        patches = _patch_config()
        for p in patches:
            p.start()
        try:
            apps_plugin, _, _, _, _ = await _make_plugins()
            with pytest.raises(ValueError, match=r"domovoy\.local:"):
                await apps_plugin.emit("domovoy.local:sneaky", {"x": 1})
        finally:
            for p in patches:
                p.stop()


# ---------------------------------------------------------------------------
# listen_app_event() validation
# ---------------------------------------------------------------------------


class TestListenAppEventValidation:
    @pytest.mark.asyncio
    async def test_listen_raises_on_reserved_prefix(self) -> None:
        patches = _patch_config()
        for p in patches:
            p.start()
        try:
            _, callbacks_plugin, _, _, _ = await _make_plugins()
            with pytest.raises(ValueError, match=r"domovoy\.local:"):
                callbacks_plugin.listen_app_event("domovoy.local:sneaky", lambda: None)
        finally:
            for p in patches:
                p.stop()


# ---------------------------------------------------------------------------
# Fire / listen roundtrip
# ---------------------------------------------------------------------------


class TestFireListenRoundtrip:
    @pytest.mark.asyncio
    async def test_single_listener_receives_event(self) -> None:
        patches = _patch_config()
        for p in patches:
            p.start()
        try:
            register, _ = await _make_register()

            pub_wrapper = _make_wrapper("publisher")
            apps_pub = AppsPlugin("apps", pub_wrapper, register)

            sub_wrapper = _make_wrapper("subscriber")
            cb_sub = CallbacksPlugin("callbacks", sub_wrapper, register)
            cb_sub._CallbacksPlugin__hass = None  # type: ignore[attr-defined]

            received: list[dict] = []

            async def on_event(*, data: dict) -> None:
                received.append(data)

            cb_sub.listen_app_event("occupancy_changed", on_event)
            await apps_pub.emit("occupancy_changed", {"room": "kitchen", "occupied": True})

            # Give the event loop ticks to deliver
            await asyncio.sleep(0)
            await asyncio.sleep(0)

            assert len(received) == 1
            assert received[0] == {"room": "kitchen", "occupied": True}
        finally:
            for p in patches:
                p.stop()

    @pytest.mark.asyncio
    async def test_multiple_listeners_all_receive_event(self) -> None:
        patches = _patch_config()
        for p in patches:
            p.start()
        try:
            register, _ = await _make_register()

            pub_wrapper = _make_wrapper("publisher")
            apps_pub = AppsPlugin("apps", pub_wrapper, register)

            sub1_wrapper = _make_wrapper("sub1")
            cb1 = CallbacksPlugin("callbacks", sub1_wrapper, register)
            cb1._CallbacksPlugin__hass = None  # type: ignore[attr-defined]

            sub2_wrapper = _make_wrapper("sub2")
            cb2 = CallbacksPlugin("callbacks", sub2_wrapper, register)
            cb2._CallbacksPlugin__hass = None  # type: ignore[attr-defined]

            calls1: list[dict] = []
            calls2: list[dict] = []

            cb1.listen_app_event("sensor_update", lambda *, data: calls1.append(data))
            cb2.listen_app_event("sensor_update", lambda *, data: calls2.append(data))

            await apps_pub.emit("sensor_update", {"value": 42})
            await asyncio.sleep(0)
            await asyncio.sleep(0)

            assert calls1 == [{"value": 42}]
            assert calls2 == [{"value": 42}]
        finally:
            for p in patches:
                p.stop()

    @pytest.mark.asyncio
    async def test_emit_with_no_data_defaults_to_empty_dict(self) -> None:
        patches = _patch_config()
        for p in patches:
            p.start()
        try:
            register, _ = await _make_register()

            pub_wrapper = _make_wrapper("publisher")
            apps_pub = AppsPlugin("apps", pub_wrapper, register)

            sub_wrapper = _make_wrapper("subscriber")
            cb_sub = CallbacksPlugin("callbacks", sub_wrapper, register)
            cb_sub._CallbacksPlugin__hass = None  # type: ignore[attr-defined]

            received: list[dict] = []
            cb_sub.listen_app_event("ping", lambda *, data: received.append(data))

            # emit with no data kwarg
            await apps_pub.emit("ping")
            await asyncio.sleep(0)
            await asyncio.sleep(0)

            assert received == [{}]
        finally:
            for p in patches:
                p.stop()

    @pytest.mark.asyncio
    async def test_different_events_do_not_cross_talk(self) -> None:
        patches = _patch_config()
        for p in patches:
            p.start()
        try:
            register, _ = await _make_register()
            pub_wrapper = _make_wrapper("publisher")
            apps_pub = AppsPlugin("apps", pub_wrapper, register)
            sub_wrapper = _make_wrapper("subscriber")
            cb_sub = CallbacksPlugin("callbacks", sub_wrapper, register)
            cb_sub._CallbacksPlugin__hass = None  # type: ignore[attr-defined]

            events_a: list[dict] = []
            events_b: list[dict] = []

            cb_sub.listen_app_event("event_a", lambda *, data: events_a.append(data))
            cb_sub.listen_app_event("event_b", lambda *, data: events_b.append(data))

            await apps_pub.emit("event_a", {"src": "a"})
            await asyncio.sleep(0)
            await asyncio.sleep(0)

            assert events_a == [{"src": "a"}]
            assert events_b == []
        finally:
            for p in patches:
                p.stop()


# ---------------------------------------------------------------------------
# Local bus is invisible to bare HA-bus listen_event listeners
# ---------------------------------------------------------------------------


class TestLocalEventsInvisibleToHaBus:
    @pytest.mark.asyncio
    async def test_ha_bare_name_listener_does_not_receive_local_event(self) -> None:
        """A listener subscribed to the bare event name on the HA bus sees no local events.

        This is the core isolation guarantee: local events travel on
        ``domovoy.local:<event>``; a listener registered for the bare ``<event>``
        name never fires.
        """
        patches = _patch_config()
        for p in patches:
            p.start()
        try:
            register, _ = await _make_register()
            pub_wrapper = _make_wrapper("publisher")
            apps_pub = AppsPlugin("apps", pub_wrapper, register)

            ha_listener_wrapper = _make_wrapper("ha_listener")
            cb_ha = CallbacksPlugin("callbacks", ha_listener_wrapper, register)
            cb_ha._CallbacksPlugin__hass = None  # type: ignore[attr-defined]

            ha_received: list[dict] = []
            # Subscribe only to the bare name (typical HA pattern)
            cb_ha.listen_event("my_custom_event", lambda *, data: ha_received.append(data))

            await apps_pub.emit("my_custom_event", {"key": "value"})
            await asyncio.sleep(0)
            await asyncio.sleep(0)

            assert ha_received == []
        finally:
            for p in patches:
                p.stop()

    @pytest.mark.asyncio
    async def test_local_listener_fires_while_ha_listener_silent(self) -> None:
        """Local listener fires; HA bare-name listener stays silent for the same event."""
        patches = _patch_config()
        for p in patches:
            p.start()
        try:
            register, _ = await _make_register()
            pub_wrapper = _make_wrapper("publisher")
            apps_pub = AppsPlugin("apps", pub_wrapper, register)

            ha_wrapper = _make_wrapper("ha_listener")
            cb_ha = CallbacksPlugin("callbacks", ha_wrapper, register)
            cb_ha._CallbacksPlugin__hass = None  # type: ignore[attr-defined]

            local_wrapper = _make_wrapper("local_listener")
            cb_local = CallbacksPlugin("callbacks", local_wrapper, register)
            cb_local._CallbacksPlugin__hass = None  # type: ignore[attr-defined]

            ha_received: list[dict] = []
            local_received: list[dict] = []

            # HA bare-name listener (should NOT fire)
            cb_ha.listen_event("occupancy_changed", lambda *, data: ha_received.append(data))
            # Local-bus listener (SHOULD fire)
            cb_local.listen_app_event("occupancy_changed", lambda *, data: local_received.append(data))

            await apps_pub.emit("occupancy_changed", {"val": 1})
            await asyncio.sleep(0)
            await asyncio.sleep(0)

            assert local_received == [{"val": 1}]
            assert ha_received == []
        finally:
            for p in patches:
                p.stop()


# ---------------------------------------------------------------------------
# listen_app_event goes through normal callback registry
# ---------------------------------------------------------------------------


class TestListenAppEventInCallbackRegistry:
    @pytest.mark.asyncio
    async def test_listen_app_event_registers_in_event_callbacks(self) -> None:
        patches = _patch_config()
        for p in patches:
            p.start()
        try:
            register, _ = await _make_register()
            wrapper = _make_wrapper("subscriber")
            cb = CallbacksPlugin("callbacks", wrapper, register)
            cb._CallbacksPlugin__hass = None  # type: ignore[attr-defined]

            assert len(wrapper.event_callbacks) == 0

            cb_id = cb.listen_app_event("some_event", lambda: None)

            # Should appear in wrapper.event_callbacks (normal machinery)
            assert cb_id in wrapper.event_callbacks

            # The registered events list should contain the namespaced name
            reg = wrapper.event_callbacks[cb_id]
            assert _local_event_name("some_event") in reg.events
        finally:
            for p in patches:
                p.stop()

    @pytest.mark.asyncio
    async def test_cancel_app_event_listener_works(self) -> None:
        patches = _patch_config()
        for p in patches:
            p.start()
        try:
            register, _ = await _make_register()
            wrapper = _make_wrapper("subscriber")
            cb = CallbacksPlugin("callbacks", wrapper, register)
            cb._CallbacksPlugin__hass = None  # type: ignore[attr-defined]

            cb_id = cb.listen_app_event("some_event", lambda: None)
            assert cb_id in wrapper.event_callbacks

            cb.cancel_callback(cb_id)
            assert cb_id not in wrapper.event_callbacks
        finally:
            for p in patches:
                p.stop()


# ---------------------------------------------------------------------------
# App handle: get()
# ---------------------------------------------------------------------------


class TestAppsGet:
    @pytest.mark.asyncio
    async def test_get_returns_none_when_no_engine(self) -> None:
        """get() before engine is set returns None gracefully."""
        patches = _patch_config()
        for p in patches:
            p.start()
        try:
            apps_plugin, _, _, _, _ = await _make_plugins()
            with patch(
                "domovoy.core.engine.active_engine.get_active_engine",
                side_effect=Exception("no engine"),
            ):
                result = apps_plugin.get("some_app")
            assert result is None
        finally:
            for p in patches:
                p.stop()

    @pytest.mark.asyncio
    async def test_get_returns_none_for_unknown_app(self) -> None:
        patches = _patch_config()
        for p in patches:
            p.start()
        try:
            apps_plugin, _, _, _, _ = await _make_plugins()
            mock_engine = MagicMock()
            mock_engine.get_running_apps_by_name.return_value = {}
            with patch(
                "domovoy.core.engine.active_engine.get_active_engine",
                return_value=mock_engine,
            ):
                result = apps_plugin.get("nonexistent_app")
            assert result is None
        finally:
            for p in patches:
                p.stop()

    @pytest.mark.asyncio
    async def test_get_returns_live_instance_when_running(self) -> None:
        patches = _patch_config()
        for p in patches:
            p.start()
        try:
            apps_plugin, _, _, _, _ = await _make_plugins()
            fake_app_instance = MagicMock()
            mock_engine = MagicMock()
            mock_engine.get_running_apps_by_name.return_value = {"alerts_manager": fake_app_instance}

            with patch(
                "domovoy.core.engine.active_engine.get_active_engine",
                return_value=mock_engine,
            ):
                result = apps_plugin.get("alerts_manager")

            assert result is fake_app_instance
        finally:
            for p in patches:
                p.stop()

    @pytest.mark.asyncio
    async def test_get_returns_none_when_app_not_in_running_dict(self) -> None:
        """Non-RUNNING apps (FAILED, TERMINATED) are not in get_running_apps_by_name."""
        patches = _patch_config()
        for p in patches:
            p.start()
        try:
            apps_plugin, _, _, _, _ = await _make_plugins()
            mock_engine = MagicMock()
            # running dict has "other_app" but not "target_app"
            mock_engine.get_running_apps_by_name.return_value = {"other_app": MagicMock()}

            with patch(
                "domovoy.core.engine.active_engine.get_active_engine",
                return_value=mock_engine,
            ):
                result = apps_plugin.get("target_app")

            assert result is None
        finally:
            for p in patches:
                p.stop()

    @pytest.mark.asyncio
    async def test_get_resolve_per_call_sees_new_instance_after_reload(self) -> None:
        """Resolve-per-call: after a reload, get() returns the new instance."""
        patches = _patch_config()
        for p in patches:
            p.start()
        try:
            apps_plugin, _, _, _, _ = await _make_plugins()

            instance_v1 = MagicMock(name="instance_v1")
            instance_v2 = MagicMock(name="instance_v2")

            mock_engine = MagicMock()
            mock_engine.get_running_apps_by_name.side_effect = [
                {"target": instance_v1},
                {"target": instance_v2},
            ]

            with patch(
                "domovoy.core.engine.active_engine.get_active_engine",
                return_value=mock_engine,
            ):
                first = apps_plugin.get("target")
                second = apps_plugin.get("target")

            assert first is instance_v1
            assert second is instance_v2
            # They differ — confirm resolve-per-call works
            assert first is not second
        finally:
            for p in patches:
                p.stop()

    @pytest.mark.asyncio
    async def test_get_returns_none_after_app_enters_failed_state(self) -> None:
        """An app that transitions to FAILED is absent from the running dict."""
        patches = _patch_config()
        for p in patches:
            p.start()
        try:
            apps_plugin, _, _, _, _ = await _make_plugins()

            live_instance = MagicMock()
            mock_engine = MagicMock()
            # First call: running; second call: failed (not in dict)
            mock_engine.get_running_apps_by_name.side_effect = [
                {"target": live_instance},
                {},
            ]

            with patch(
                "domovoy.core.engine.active_engine.get_active_engine",
                return_value=mock_engine,
            ):
                before_fail = apps_plugin.get("target")
                after_fail = apps_plugin.get("target")

            assert before_fail is live_instance
            assert after_fail is None
        finally:
            for p in patches:
                p.stop()


# ---------------------------------------------------------------------------
# Cross-app call: exception propagation
# ---------------------------------------------------------------------------


class TestCrossAppExceptionPropagation:
    @pytest.mark.asyncio
    async def test_exception_in_callee_propagates_to_caller(self) -> None:
        """When the caller calls a method on a handle and it raises, the exception
        propagates to the caller (not swallowed by the framework)."""
        patches = _patch_config()
        for p in patches:
            p.start()
        try:
            apps_plugin, _, _, _, _ = await _make_plugins("caller")

            class BoomApp:
                async def boom(self) -> None:
                    msg = "callee exploded"
                    raise RuntimeError(msg)

            boom_instance = BoomApp()
            mock_engine = MagicMock()
            mock_engine.get_running_apps_by_name.return_value = {"boom_app": boom_instance}

            with patch(
                "domovoy.core.engine.active_engine.get_active_engine",
                return_value=mock_engine,
            ):
                handle = apps_plugin.get("boom_app")

            assert handle is not None
            with pytest.raises(RuntimeError, match="callee exploded"):
                await handle.boom()  # type: ignore[union-attr]
        finally:
            for p in patches:
                p.stop()

    @pytest.mark.asyncio
    async def test_sync_method_exception_also_propagates(self) -> None:
        patches = _patch_config()
        for p in patches:
            p.start()
        try:
            apps_plugin, _, _, _, _ = await _make_plugins("caller")

            class BoomApp:
                def sync_boom(self) -> None:
                    msg = "sync callee exploded"
                    raise ValueError(msg)

            boom_instance = BoomApp()
            mock_engine = MagicMock()
            mock_engine.get_running_apps_by_name.return_value = {"boom_app": boom_instance}

            with patch(
                "domovoy.core.engine.active_engine.get_active_engine",
                return_value=mock_engine,
            ):
                handle = apps_plugin.get("boom_app")

            assert handle is not None
            with pytest.raises(ValueError, match="sync callee exploded"):
                handle.sync_boom()  # type: ignore[union-attr]
        finally:
            for p in patches:
                p.stop()


# ---------------------------------------------------------------------------
# Oneshot: fires once then clears
# ---------------------------------------------------------------------------


class TestOneShotAppEvent:
    @pytest.mark.asyncio
    async def test_oneshot_fires_once_only(self) -> None:
        patches = _patch_config()
        for p in patches:
            p.start()
        try:
            register, _ = await _make_register()
            pub_wrapper = _make_wrapper("publisher")
            apps_pub = AppsPlugin("apps", pub_wrapper, register)

            sub_wrapper = _make_wrapper("subscriber")
            cb_sub = CallbacksPlugin("callbacks", sub_wrapper, register)
            cb_sub._CallbacksPlugin__hass = None  # type: ignore[attr-defined]

            call_count = [0]

            def on_once() -> None:
                call_count[0] += 1

            cb_sub.listen_app_event("trigger", on_once, oneshot=True)

            await apps_pub.emit("trigger", {})
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            await apps_pub.emit("trigger", {})
            await asyncio.sleep(0)
            await asyncio.sleep(0)

            assert call_count[0] == 1
        finally:
            for p in patches:
                p.stop()
