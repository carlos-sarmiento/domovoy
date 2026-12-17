"""Tests for on_change callbacks for servent input entities."""

# The on_change API delivers (new, old) typed values POSITIONALLY to user
# callbacks, and switch callbacks are typed as bool. Boolean positional
# parameters are therefore inherent to the API surface under test.
# ruff: noqa: FBT001, FBT002

from __future__ import annotations

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.services.callback_register import CallbackRegister
from domovoy.core.services.event_listener import EventListener
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.plugins.callbacks import CallbacksPlugin
from domovoy.plugins.servents import ServentsPlugin
from domovoy.plugins.servents.entities import ServEntNumber, ServEntSelect, ServEntSwitch

# ---------------------------------------------------------------------------
# Helpers — mocked callbacks plugin (unit-level tests)
# ---------------------------------------------------------------------------


def _make_servents_plugin() -> tuple[ServentsPlugin, MagicMock, MagicMock, MagicMock]:
    """Create a ServentsPlugin with mocked dependencies for testing."""
    wrapper = MagicMock()
    wrapper.get_app_name_for_logs.return_value = "test_app"
    wrapper.logger = MagicMock()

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


async def _invoke_as_listen_state_would(wrapper_callback: Any, *, old: Any, new: Any) -> None:
    """Invoke a captured on_change wrapper the way listen_state dispatches it.

    ``CallbacksPlugin.listen_state`` introspects the callback signature and
    passes ONLY the parameters whose names match ("entity_id", "attribute",
    "old", "new"). The servents typed wrapper declares exactly (old, new), so
    it receives just those two, as keyword arguments.
    """
    await wrapper_callback(old=old, new=new)


class TestSwitchOnChangeCallback:
    """Tests for on_change callbacks on switch entities."""

    async def test_switch_on_change_receives_typed_bool_values(self) -> None:
        """Switch on_change callback receives typed bool values, not raw HA strings."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        # Mock entity creation
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["switch.test_automation_enabled"]

        # Capture the callback passed to listen_state
        captured_callback: Any = None

        def capture_listen_state(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            nonlocal captured_callback
            captured_callback = callback
            return ["switch_callback_123"]

        mock_callbacks.listen_state.side_effect = capture_listen_state

        # Create the switch with on_change callback
        received_values = []

        async def on_changed(new: bool, old: bool | None) -> None:
            received_values.append((new, old))

        switch = await plugin.create_switch(
            servent_id="automation_enabled",
            name="Automation Enabled",
            on_change=on_changed,
        )

        # Verify entity was created
        assert isinstance(switch, ServEntSwitch)

        # Verify listen_state was called
        mock_callbacks.listen_state.assert_called_once()

        # Simulate state change from "off" to "on"
        assert captured_callback is not None
        await _invoke_as_listen_state_would(captured_callback, old="off", new="on")

        # Verify callback received typed bool values
        assert len(received_values) == 1
        assert received_values[0] == (True, False)

    async def test_on_change_tolerates_unresolvable_entity(self) -> None:
        """Registering on_change when the entity is not yet
        resolvable (disabled in HA / wait_for_creation=False) must NOT crash
        app init — it logs a warning and skips the listener."""
        from domovoy.plugins.servents import ExtraConfig

        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        # The entity never appears in the state cache.
        mock_hass.get_entity_id_by_attribute.return_value = []

        async def on_changed(new: bool, old: bool | None) -> None:
            return None

        # Must not raise despite the unresolvable entity.
        switch = await plugin.create_switch(
            servent_id="disabled_switch",
            name="Disabled Switch",
            on_change=on_changed,
            creation_config=ExtraConfig(wait_for_creation=False),
        )

        assert isinstance(switch, ServEntSwitch)
        mock_callbacks.listen_state.assert_not_called()
        cast("Any", plugin)._wrapper.logger.warning.assert_called()  # noqa: SLF001

    async def test_switch_on_change_old_value_none_when_unknown(self) -> None:
        """Switch on_change passes None for old value when state is unknown."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["switch.test_new"]

        captured_callback: Any = None

        def capture_listen_state(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            nonlocal captured_callback
            captured_callback = callback
            return ["switch_cb_new"]

        mock_callbacks.listen_state.side_effect = capture_listen_state

        received_values = []

        async def on_changed(new: bool, old: bool | None) -> None:
            received_values.append((new, old))

        await plugin.create_switch(
            servent_id="new_switch",
            name="New Switch",
            on_change=on_changed,
        )

        # Simulate first state change from unknown to on
        await _invoke_as_listen_state_would(captured_callback, old="unknown", new="on")

        assert len(received_values) == 1
        assert received_values[0] == (True, None)

    async def test_switch_on_change_old_value_none_when_missing(self) -> None:
        """Switch on_change passes None for old when there was no previous state at all."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["switch.test_first"]

        captured_callback: Any = None

        def capture_listen_state(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            nonlocal captured_callback
            captured_callback = callback
            return ["switch_cb_first"]

        mock_callbacks.listen_state.side_effect = capture_listen_state

        received_values = []

        async def on_changed(new: bool, old: bool | None) -> None:
            received_values.append((new, old))

        await plugin.create_switch(
            servent_id="first_switch",
            name="First Switch",
            on_change=on_changed,
        )

        # No old_state in the event at all (entity just created)
        await _invoke_as_listen_state_would(captured_callback, old=None, new="on")

        assert received_values == [(True, None)]

    async def test_switch_on_change_callback_id_tracking(self) -> None:
        """Switch entity tracks registered on_change callback IDs."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["switch.test_tracked"]

        def capture_listen_state(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            return ["callback_tracked_123"]

        mock_callbacks.listen_state.side_effect = capture_listen_state

        async def dummy_callback(new: bool, old: bool | None) -> None:
            pass

        switch = await plugin.create_switch(
            servent_id="tracked_switch",
            name="Tracked Switch",
            on_change=dummy_callback,
        )

        # Verify callback ID is tracked
        assert "callback_tracked_123" in switch._change_callback_ids


class TestNumberOnChangeCallback:
    """Tests for on_change callbacks on number entities."""

    async def test_number_on_change_receives_typed_float_values(self) -> None:
        """Number on_change callback receives typed float values."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["number.test_humidity"]

        captured_callback: Any = None

        def capture_listen_state(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            nonlocal captured_callback
            captured_callback = callback
            return ["number_cb_1"]

        mock_callbacks.listen_state.side_effect = capture_listen_state

        received_values = []

        async def on_humidity_changed(new: float | None, old: float | None) -> None:
            received_values.append((new, old))

        number = await plugin.create_number(
            servent_id="target_humidity",
            name="Target Humidity",
            mode="slider",
            min_value=30,
            max_value=80,
            on_change=on_humidity_changed,
        )

        # Verify entity was created
        assert isinstance(number, ServEntNumber)

        # Simulate state change from "50" to "65"
        await _invoke_as_listen_state_would(captured_callback, old="50", new="65")

        assert len(received_values) == 1
        assert received_values[0] == (65, 50)

    async def test_number_on_change_parses_string_states(self) -> None:
        """Number on_change parses string states to float."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["number.test_temp"]

        captured_callback: Any = None

        def capture_listen_state(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            nonlocal captured_callback
            captured_callback = callback
            return ["number_temp_cb"]

        mock_callbacks.listen_state.side_effect = capture_listen_state

        received_values = []

        async def on_temp_changed(new: float | None, old: float | None) -> None:
            received_values.append((new, old))

        await plugin.create_number(
            servent_id="temperature",
            name="Temperature",
            mode="box",
            on_change=on_temp_changed,
        )

        # Simulate state change with string numbers
        await _invoke_as_listen_state_would(captured_callback, old="20.5", new="22.3")

        assert len(received_values) == 1
        new_val, old_val = received_values[0]
        assert isinstance(new_val, (int, float))
        assert isinstance(old_val, (int, float))
        assert new_val == 22.3
        assert old_val == 20.5


class TestSelectOnChangeCallback:
    """Tests for on_change callbacks on select entities."""

    async def test_select_on_change_receives_typed_str_values(self) -> None:
        """Select on_change callback receives typed str values."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["select.test_mode"]

        captured_callback: Any = None

        def capture_listen_state(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            nonlocal captured_callback
            captured_callback = callback
            return ["select_cb_1"]

        mock_callbacks.listen_state.side_effect = capture_listen_state

        received_values = []

        async def on_mode_changed(new: str | None, old: str | None) -> None:
            received_values.append((new, old))

        select = await plugin.create_select(
            servent_id="climate_mode",
            name="Climate Mode",
            options=["auto", "heat", "cool", "off"],
            on_change=on_mode_changed,
        )

        # Verify entity was created
        assert isinstance(select, ServEntSelect)

        # Simulate state change
        await _invoke_as_listen_state_would(captured_callback, old="heat", new="cool")

        assert len(received_values) == 1
        assert received_values[0] == ("cool", "heat")

    async def test_select_on_change_old_none_on_first_change(self) -> None:
        """Select on_change passes None for old when transitioning from unknown."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["select.test_fresh"]

        captured_callback: Any = None

        def capture_listen_state(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            nonlocal captured_callback
            captured_callback = callback
            return ["select_fresh_cb"]

        mock_callbacks.listen_state.side_effect = capture_listen_state

        received_values = []

        async def on_changed(new: str | None, old: str | None) -> None:
            received_values.append((new, old))

        await plugin.create_select(
            servent_id="fresh_select",
            name="Fresh Select",
            options=["opt1", "opt2"],
            on_change=on_changed,
        )

        # Simulate first state change from unknown
        await _invoke_as_listen_state_would(captured_callback, old="unknown", new="opt1")

        assert len(received_values) == 1
        assert received_values[0] == ("opt1", None)


class TestOnChangeRegistrationAndFlags:
    """Tests for registration mechanics, flags, and manual on_change usage."""

    async def test_on_change_callback_ids_registered_in_plugin(self) -> None:
        """on_change callbacks are registered through the callbacks plugin."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["switch.test_cancel"]

        def capture_listen_state(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            return ["callback_to_cancel_456"]

        mock_callbacks.listen_state.side_effect = capture_listen_state

        async def dummy_callback(new: bool, old: bool | None) -> None:
            pass

        switch = await plugin.create_switch(
            servent_id="cancel_test",
            name="Cancel Test",
            on_change=dummy_callback,
        )

        # Verify listen_state was called (which registers the callback with the framework)
        mock_callbacks.listen_state.assert_called_once()

        # Verify callback ID is tracked on the entity
        assert "callback_to_cancel_456" in switch._change_callback_ids

    async def test_multiple_on_change_registrations_on_single_entity(self) -> None:
        """Multiple on_change callbacks can be registered on the same entity."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["switch.test_multi"]

        captured_callbacks = []

        def capture_listen_state(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            captured_callbacks.append(callback)
            return [f"callback_{len(captured_callbacks)}"]

        mock_callbacks.listen_state.side_effect = capture_listen_state

        async def callback1(new: bool, old: bool | None) -> None:
            pass

        async def callback2(new: bool, old: bool | None) -> None:
            pass

        switch = await plugin.create_switch(
            servent_id="multi_switch",
            name="Multi Switch",
            on_change=callback1,
        )

        # Register second callback directly on the entity
        switch.on_change(callback2)

        # Verify both callbacks are tracked
        assert len(switch._change_callback_ids) == 2
        assert "callback_1" in switch._change_callback_ids
        assert "callback_2" in switch._change_callback_ids

    async def test_entity_on_change_method_exists(self) -> None:
        """Entity wrappers expose on_change method for manual registration."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["switch.test_method"]

        def capture_listen_state(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            return ["method_cb"]

        mock_callbacks.listen_state.side_effect = capture_listen_state

        switch = await plugin.create_switch(
            servent_id="method_test",
            name="Method Test",
        )

        # Verify on_change method exists
        assert hasattr(switch, "on_change")
        assert callable(switch.on_change)

        # Register callback using the method
        async def manual_callback(new: bool, old: bool | None) -> None:
            pass

        callback_id = switch.on_change(manual_callback)
        assert callback_id == "method_cb"

    async def test_sync_on_change_callback_works(self) -> None:
        """Sync callbacks (non-async) work with on_change."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["switch.test_sync"]

        captured_callback: Any = None

        def capture_listen_state(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            nonlocal captured_callback
            captured_callback = callback
            return ["sync_cb"]

        mock_callbacks.listen_state.side_effect = capture_listen_state

        received_values = []

        def sync_callback(new: bool, old: bool | None) -> None:
            received_values.append((new, old))

        await plugin.create_switch(
            servent_id="sync_test",
            name="Sync Test",
            on_change=sync_callback,
        )

        # Invoke the callback
        await _invoke_as_listen_state_would(captured_callback, old="off", new="on")

        assert len(received_values) == 1
        assert received_values[0] == (True, False)

    async def test_on_change_with_immediate_flag(self) -> None:
        """on_change respects immediate flag for initial state."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["switch.test_immediate"]

        mock_callbacks.listen_state.return_value = ["immediate_cb"]

        async def callback(new: bool, old: bool | None) -> None:
            pass

        switch = await plugin.create_switch(
            servent_id="immediate_test",
            name="Immediate Test",
        )

        # Use on_change method with immediate=True
        switch.on_change(callback, immediate=True)

        mock_callbacks.listen_state.assert_called_once()
        call_kwargs = mock_callbacks.listen_state.call_args[1]
        assert call_kwargs["immediate"] is True

    async def test_on_change_with_oneshot_flag(self) -> None:
        """on_change respects oneshot flag."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["switch.test_oneshot"]

        mock_callbacks.listen_state.return_value = ["oneshot_cb"]

        async def callback(new: bool, old: bool | None) -> None:
            pass

        switch = await plugin.create_switch(
            servent_id="oneshot_test",
            name="Oneshot Test",
        )

        # Use on_change method with oneshot=True
        switch.on_change(callback, oneshot=True)

        mock_callbacks.listen_state.assert_called_once()
        call_kwargs = mock_callbacks.listen_state.call_args[1]
        assert call_kwargs["oneshot"] is True

    async def test_cancel_on_change_callbacks_cancels_and_clears(self) -> None:
        """cancel_on_change_callbacks() cancels every tracked id and clears the list."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["switch.test_early_cancel"]

        ids = iter([["cb_a"], ["cb_b"]])
        mock_callbacks.listen_state.side_effect = lambda *_args, **_kwargs: next(ids)

        async def callback(new: bool, old: bool | None) -> None:
            pass

        switch = await plugin.create_switch(
            servent_id="early_cancel",
            name="Early Cancel",
            on_change=callback,
        )
        switch.on_change(callback)
        assert switch._change_callback_ids == ["cb_a", "cb_b"]

        switch.cancel_on_change_callbacks()

        cancelled = [c.args[0] for c in mock_callbacks.cancel_callback.call_args_list]
        assert cancelled == ["cb_a", "cb_b"]
        assert switch._change_callback_ids == []


# ---------------------------------------------------------------------------
# Lifecycle tests — REAL CallbackRegister / EventListener / CallbacksPlugin
# ---------------------------------------------------------------------------


class _FakeConfig:
    timezone = "UTC"

    def get_timezone(self):
        import pytz  # noqa: PLC0415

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


def _make_real_stack() -> tuple[ServentsPlugin, AppWrapper, CallbackRegister, EventListener, MagicMock]:
    """Build a ServentsPlugin wired to a REAL callbacks plugin and register.

    Only the hass plugin and meta plugin are mocked; the callback registration,
    dispatch, and cancellation paths are all real. This mirrors the plumbing
    the engine uses: registrations land in AppWrapper.event_callbacks and are
    cancelled via CallbackRegister.cancel_all_callbacks() on app termination.
    """
    resources = DomovoyServiceResources(
        start_dependent_apps_callback=AsyncMock(),
        stop_dependent_apps_callback=AsyncMock(),
        get_all_apps_by_name=AsyncMock(return_value={}),
    )
    event_listener = EventListener(resources)
    register = CallbackRegister(resources, event_listener)
    register.start()
    event_listener.start()

    wrapper = AppWrapper(
        config=MagicMock(),
        app_name="lifecycle_app",
        filepath="/test/lifecycle_apps.py",
        module_name="lifecycle_apps",
        class_name="LifecycleApp",
        status=AppStatus.RUNNING,
        logging_config_name="test",
        app_name_for_logs="LifecycleApp.lifecycle_app",
    )

    callbacks_plugin = CallbacksPlugin("callbacks", wrapper, register)
    callbacks_plugin._CallbacksPlugin__hass = None  # type: ignore[attr-defined]

    servents_plugin = ServentsPlugin("servents", wrapper)
    mock_hass = MagicMock()
    mock_meta = MagicMock()
    mock_meta.get_app_name.return_value = "lifecycle_app"
    mock_meta.get_module_name.return_value = "lifecycle_apps"
    mock_meta.get_class_name.return_value = "LifecycleApp"

    plugin_for_test = cast("Any", servents_plugin)
    plugin_for_test._ServentsPlugin__hass = mock_hass
    plugin_for_test._ServentsPlugin__callbacks = callbacks_plugin
    plugin_for_test._ServentsPlugin__meta = mock_meta
    servents_plugin.post_prepare()

    return servents_plugin, wrapper, register, event_listener, mock_hass


class TestOnChangeLifecycleWithRealFramework:
    """End-to-end proof that on_change listeners fire through the real event
    pipeline and are automatically deregistered on app termination.
    """

    async def test_on_change_fires_via_real_event_pipeline_and_stops_after_termination(self) -> None:
        """The engine's cancel_all_callbacks() (called on app termination) must
        deregister on_change listeners so they no longer fire.
        """
        patchers = _patch_config()
        for p in patchers:
            p.start()
        try:
            servents, wrapper, register, event_listener, mock_hass = _make_real_stack()

            entity_id_str = "switch.lifecycle_app_test_switch"
            mock_hass.services.servents.create_entity = AsyncMock()
            mock_hass.get_entity_id_by_attribute.return_value = [entity_id_str]

            received: list[tuple[Any, Any]] = []

            async def on_changed(new: bool, old: bool | None) -> None:
                received.append((new, old))

            switch = await servents.create_switch(
                servent_id="test_switch",
                name="Test Switch",
                on_change=on_changed,
            )

            # The listener must be registered in the app wrapper's event
            # callbacks — this is the registry the engine clears on termination.
            assert len(wrapper.event_callbacks) == 1
            assert switch._change_callback_ids
            assert all(cid in wrapper.event_callbacks for cid in switch._change_callback_ids)

            event_data = {
                "entity_id": entity_id_str,
                "new_state": {"state": "on"},
                "old_state": {"state": "off"},
            }

            # Publish through the REAL event listener, exactly as HassCore does
            # for per-entity state_changed events.
            await event_listener.publish_event(f"state_changed={entity_id_str}", event_data)
            await asyncio.sleep(0.05)

            assert received == [(True, False)], "on_change must fire with typed values via the real pipeline"

            # --- Simulate app termination exactly as the engine does ---
            # AppEngine.__terminate_app_unlocked calls cancel_all_callbacks
            # before finalize; this is the automatic cleanup path.
            register.cancel_all_callbacks(wrapper)
            wrapper.status = AppStatus.TERMINATED

            assert wrapper.event_callbacks == {}, "termination must clear all event callback registrations"

            # Publish again — the listener must NOT fire anymore.
            await event_listener.publish_event(f"state_changed={entity_id_str}", event_data)
            await asyncio.sleep(0.05)

            assert received == [(True, False)], "on_change must not fire after app termination"

        finally:
            for p in patchers:
                p.stop()

    async def test_old_value_none_on_first_change_via_real_pipeline(self) -> None:
        """A state change with no old_state delivers old=None through the real pipeline."""
        patchers = _patch_config()
        for p in patchers:
            p.start()
        try:
            servents, _wrapper, _register, event_listener, mock_hass = _make_real_stack()

            entity_id_str = "switch.lifecycle_app_fresh_switch"
            mock_hass.services.servents.create_entity = AsyncMock()
            mock_hass.get_entity_id_by_attribute.return_value = [entity_id_str]

            received: list[tuple[Any, Any]] = []

            async def on_changed(new: bool, old: bool | None) -> None:
                received.append((new, old))

            await servents.create_switch(
                servent_id="fresh_switch",
                name="Fresh Switch",
                on_change=on_changed,
            )

            await event_listener.publish_event(
                f"state_changed={entity_id_str}",
                {
                    "entity_id": entity_id_str,
                    "new_state": {"state": "on"},
                    "old_state": None,
                },
            )
            await asyncio.sleep(0.05)

            assert received == [(True, None)]

        finally:
            for p in patchers:
                p.stop()

    async def test_early_cancel_stops_listener_via_real_pipeline(self) -> None:
        """cancel_on_change_callbacks() deregisters the real listener before termination."""
        patchers = _patch_config()
        for p in patchers:
            p.start()
        try:
            servents, wrapper, _register, event_listener, mock_hass = _make_real_stack()

            entity_id_str = "switch.lifecycle_app_cancel_switch"
            mock_hass.services.servents.create_entity = AsyncMock()
            mock_hass.get_entity_id_by_attribute.return_value = [entity_id_str]

            received: list[tuple[Any, Any]] = []

            async def on_changed(new: bool, old: bool | None) -> None:
                received.append((new, old))

            switch = await servents.create_switch(
                servent_id="cancel_switch",
                name="Cancel Switch",
                on_change=on_changed,
            )
            assert len(wrapper.event_callbacks) == 1

            switch.cancel_on_change_callbacks()

            assert wrapper.event_callbacks == {}
            assert switch._change_callback_ids == []

            await event_listener.publish_event(
                f"state_changed={entity_id_str}",
                {
                    "entity_id": entity_id_str,
                    "new_state": {"state": "on"},
                    "old_state": {"state": "off"},
                },
            )
            await asyncio.sleep(0.05)

            assert received == []

        finally:
            for p in patchers:
                p.stop()
