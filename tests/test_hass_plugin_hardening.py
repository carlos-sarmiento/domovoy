"""Regression tests for HASS plugin surface hardening.

Covers:
- wait_for_state_to_be cancels listener on timeout; no double set_result
- call_service retry uses substring match; retry raises don't escape
- .services raises DomovoyHassNotEnabledError when HA is disabled
- stub generator escapes all Python keywords (not just "import"/"in")
- listen_trigger works for plain functions; oneshot invokes before unsubscribe
- service_data_entity_id handles list inputs without str() mangling
- update_stubs offloads file I/O to asyncio.to_thread
- servent creation timeout raises when RUNNING; warns and continues during startup
- listen_button_press retains the listener id on the returned button
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.applications.types import Interval
from domovoy.core.errors import DomovoyHassNotEnabledError
from domovoy.plugins.hass import HassPlugin
from domovoy.plugins.hass.domains import LightEntity
from domovoy.plugins.hass.exceptions import HassApiCommandError
from domovoy.plugins.hass.types import EntityID, HassData
from domovoy.plugins.hass.typing.entities import HassSyntheticDomain


# ---------------------------------------------------------------------------
# Shared fakes
# ---------------------------------------------------------------------------


class FakeHassCore:
    """Minimal HassCore stub for plugin tests."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def entity_exists_in_cache(self, _entity_id: EntityID) -> bool:
        return True

    def get_entity_id_by_attribute(self, _attr: str, _val: str) -> list[EntityID]:
        return []

    def get_state(self, entity_id: EntityID):
        from domovoy.plugins.hass.core import EntityState
        import datetime

        # Return a minimal state so get_full_state doesn't raise HassUnknownEntityError
        return EntityState(
            entity_id=entity_id,
            state="on",
            attributes={},
            last_changed=datetime.datetime.now(datetime.timezone.utc),
            last_updated=datetime.datetime.now(datetime.timezone.utc),
            raw_data={},
        )

    async def call_service(
        self,
        *,
        domain: str,
        service: str,
        service_data: HassData | None = None,
        entity_id: EntityID | list[EntityID] | None = None,
        area_id: str | list[str] | None = None,
        floor_id: str | list[str] | None = None,
        device_id: str | list[str] | None = None,
        label_id: str | list[str] | None = None,
        return_response: bool = False,
    ) -> HassData | None:
        self.calls.append(
            {
                "domain": domain,
                "service": service,
                "service_data": service_data,
                "entity_id": entity_id,
                "area_id": area_id,
                "floor_id": floor_id,
                "device_id": device_id,
                "label_id": label_id,
                "return_response": return_response,
            }
        )
        return None

    async def get_service_definitions(self) -> HassData:
        return {}

    async def subscribe_trigger(self, callback: Any, trigger: Any) -> int:
        return 1

    async def unsubscribe_trigger(self, subscription_id: int) -> None:
        pass


# ---------------------------------------------------------------------------
# .services raises DomovoyHassNotEnabledError when HA disabled
# ---------------------------------------------------------------------------


def test_services_attribute_error_when_hass_disabled(mock_app_wrapper):
    """Accessing .services without HA configured must raise DomovoyHassNotEnabledError."""
    plugin = HassPlugin("hass", mock_app_wrapper, None)  # type: ignore[arg-type]

    with pytest.raises(DomovoyHassNotEnabledError):
        _ = plugin.services


def test_services_accessible_when_hass_enabled(mock_app_wrapper):
    """Accessing .services with HA configured must succeed."""
    plugin = HassPlugin("hass", mock_app_wrapper, FakeHassCore())  # type: ignore[arg-type]
    assert plugin.services is not None


# ---------------------------------------------------------------------------
# call_service retry uses substring match; retry exceptions don't escape
# ---------------------------------------------------------------------------


class FakeHassCoreRetryFails(FakeHassCore):
    """Both the initial call and the retry raise."""

    async def call_service(
        self,
        *,
        domain,
        service,
        service_data=None,
        entity_id=None,
        area_id=None,
        floor_id=None,
        device_id=None,
        label_id=None,
        return_response=False,
    ):
        self.calls.append({"return_response": return_response})
        raise HassApiCommandError(
            command_id=1,
            code=-1,
            message="Service call requires responses but caller did not ask for responses",
            full_response={},
            original_command={},
        )


async def test_call_service_retry_swallows_on_no_throw(mock_app_wrapper):
    """When throw_on_error=False, the retry's own failure must not propagate."""
    hass_core = FakeHassCoreRetryFails()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    result = await plugin.call_service("light.turn_on", throw_on_error=False)
    assert result is None
    assert len(hass_core.calls) == 2  # initial + retry
    assert hass_core.calls[1]["return_response"] is True


async def test_call_service_substring_match_retries(mock_app_wrapper):
    """Substring 'caller did not ask for responses' triggers retry even if HA rewording changes."""
    calls: list[bool] = []

    class FakeHassCoreSubstring(FakeHassCore):
        async def call_service(  # type: ignore[override]
            self,
            *,
            domain,
            service,
            service_data=None,
            entity_id=None,
            area_id=None,
            floor_id=None,
            device_id=None,
            label_id=None,
            return_response=False,
        ) -> HassData | None:
            calls.append(return_response)
            if not return_response:
                raise HassApiCommandError(
                    command_id=1,
                    code=-1,
                    message="HA says: caller did not ask for responses (updated wording)",
                    full_response={},
                    original_command={},
                )
            return {"response": "ok"}

    plugin = HassPlugin("hass", mock_app_wrapper, FakeHassCoreSubstring())  # type: ignore[arg-type]
    result = await plugin.call_service("light.turn_on")
    assert result == {"response": "ok"}
    assert calls == [False, True]


# ---------------------------------------------------------------------------
# listen_trigger works for plain functions; unsubscribes after invoke
# ---------------------------------------------------------------------------


async def test_listen_trigger_plain_function_no_attribute_error(mock_app_wrapper):
    """Plain (non-method) callback must not raise AttributeError on __self__."""
    captured_cb: list[Any] = []

    class FakeHassCoreTrigger(FakeHassCore):
        async def subscribe_trigger(self, callback: Any, trigger: Any) -> int:
            captured_cb.append(callback)
            return 1

    hass_core = FakeHassCoreTrigger()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]

    # Inject a fake CallbacksPlugin to satisfy prepare()
    fake_cbs = MagicMock()
    mock_app_wrapper.plugins[type(None)] = fake_cbs  # not used path

    invocations: list[Any] = []

    async def plain_callback(trigger_vars: HassData) -> None:
        invocations.append(trigger_vars)

    # Building and registering must not raise due to __self__ access
    sub_id = await plugin.listen_trigger({"platform": "state"}, plain_callback)
    assert sub_id == "1"

    # Simulate trigger firing — also must not raise AttributeError
    if captured_cb:
        await captured_cb[0](1, {"var": "val"})


async def test_listen_trigger_oneshot_invokes_before_unsubscribe(mock_app_wrapper):
    """With oneshot=True the callback must run before unsubscribe is called."""
    order: list[str] = []
    captured_cb: list[Any] = []

    class FakeHassCoreOrder(FakeHassCore):
        async def subscribe_trigger(self, callback: Any, trigger: Any) -> int:
            captured_cb.append(callback)
            return 42

        async def unsubscribe_trigger(self, subscription_id: int) -> None:
            order.append("unsubscribed")

    hass_core = FakeHassCoreOrder()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]

    async def plain_cb(trigger_vars: HassData) -> None:
        order.append("invoked")

    await plugin.listen_trigger({"platform": "state"}, plain_cb, oneshot=True)
    assert captured_cb
    await captured_cb[0](42, {"var": "val"})
    assert order == ["invoked", "unsubscribed"]


# ---------------------------------------------------------------------------
# service_data_entity_id handles list inputs
# ---------------------------------------------------------------------------


async def test_service_data_entity_id_list_not_mangled(mock_app_wrapper):
    """A list of EntityIDs must be passed through as a list, not str()'d into garbage."""
    hass_core = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]

    e1 = LightEntity("light.kitchen")
    e2 = LightEntity("light.living")

    await plugin.call_service("light.turn_on", service_data_entity_id=[e1, e2])  # type: ignore[arg-type]

    assert len(hass_core.calls) == 1
    # service_data_entity_id is passed via service_data["entity_id"] in the call
    passed_eid = hass_core.calls[0]["service_data"].get("entity_id") or hass_core.calls[0]["entity_id"]
    assert isinstance(passed_eid, list), f"Expected list, got {type(passed_eid)}: {passed_eid!r}"
    assert len(passed_eid) == 2


async def test_service_data_entity_id_single_string_handled(mock_app_wrapper):
    """A single string entity-id must be coerced to an EntityID."""
    hass_core = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]

    await plugin.call_service("light.turn_on", service_data_entity_id="light.kitchen")  # type: ignore[arg-type]

    assert len(hass_core.calls) == 1
    # service_data_entity_id is passed via service_data["entity_id"] in the call
    passed_eid = hass_core.calls[0]["service_data"].get("entity_id") or hass_core.calls[0]["entity_id"]
    assert isinstance(passed_eid, EntityID), f"Expected EntityID, got {type(passed_eid)}: {passed_eid!r}"


# ---------------------------------------------------------------------------
# Stub generator escapes ALL Python keywords
# ---------------------------------------------------------------------------


def test_stub_generator_escapes_all_keywords():
    """__clean_function_name must escape every Python keyword, not just 'import'."""
    from unittest.mock import patch as mpatch
    from domovoy.plugins.hass.typing.services import generate_stub_file_for_synthetic_services

    kw_samples = ["import", "from", "for", "class", "in", "return", "pass"]
    services = {kw: {} for kw in kw_samples}
    domains = {"test_domain": services}

    # Patch get_main_config to avoid "config not set" error
    fake_config = MagicMock()
    fake_config.get_timezone.return_value = None

    import datetime

    fake_dt = MagicMock()
    fake_dt.isoformat.return_value = "2026-01-01T00:00:00"

    with (
        mpatch("domovoy.plugins.hass.typing.services.get_main_config", return_value=fake_config),
        mpatch("domovoy.plugins.hass.typing.services.datetime.datetime") as mock_dt,
    ):
        mock_dt.now.return_value = fake_dt

        with tempfile.NamedTemporaryFile(mode="w", suffix=".pyi", delete=False) as f:
            dest = f.name

        try:
            generate_stub_file_for_synthetic_services(domains, dest)
            with open(dest) as f:
                stub = f.read()

            for kw in kw_samples:
                safe_name = f"{kw}_test_domain"
                assert safe_name in stub, f"Expected '{safe_name}' in stub for keyword '{kw}'"
                assert f"def {kw}(" not in stub, f"Bare keyword '{kw}' still emitted as def name"
        finally:
            os.unlink(dest)


def test_stub_generator_escapes_keyword_in_args():
    """Argument names that are Python keywords must be suffixed with _."""
    from unittest.mock import patch as mpatch
    from domovoy.plugins.hass.typing.services import generate_stub_file_for_synthetic_services

    services = {
        "my_service": {
            "fields": {
                "in": {"selector": {"text": {}}},
                "from": {"selector": {"text": {}}},
                "class": {"selector": {"text": {}}},
            }
        }
    }
    domains = {"test_domain": services}

    fake_config = MagicMock()
    fake_config.get_timezone.return_value = None
    fake_dt = MagicMock()
    fake_dt.isoformat.return_value = "2026-01-01T00:00:00"

    with (
        mpatch("domovoy.plugins.hass.typing.services.get_main_config", return_value=fake_config),
        mpatch("domovoy.plugins.hass.typing.services.datetime.datetime") as mock_dt,
    ):
        mock_dt.now.return_value = fake_dt

        with tempfile.NamedTemporaryFile(mode="w", suffix=".pyi", delete=False) as f:
            dest = f.name

        try:
            generate_stub_file_for_synthetic_services(domains, dest)
            with open(dest) as f:
                stub = f.read()

            for kw in ("in", "from", "class"):
                # The arg should appear with trailing underscore
                assert f"{kw}_: " in stub or f"{kw}_ :" in stub, (
                    f"Expected '{kw}_' (underscore-suffixed) in stub, got:\n{stub}"
                )
        finally:
            os.unlink(dest)


# ---------------------------------------------------------------------------
# wait_for_state_to_be listener is cancelled on timeout
# ---------------------------------------------------------------------------


async def test_wait_for_state_to_be_cancels_listener_on_timeout(mock_app_wrapper):
    """On timeout, the registered state listener must be cancelled to avoid leaking it."""
    from domovoy.applications.types import Interval

    cancelled_ids: list[str] = []
    registered_ids: list[str] = []

    class FakeCallbacksPlugin:
        def listen_state_extended(self, entity_id, callback, *, immediate=False):
            registered_ids.append("listener-abc")
            return "listener-abc"

        def cancel_callback(self, cid: str) -> None:
            cancelled_ids.append(cid)

    hass_core = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    # Inject callbacks plugin directly (bypass prepare() which needs real wrapper)
    plugin._HassPlugin__callbacks = FakeCallbacksPlugin()  # type: ignore[attr-defined]

    with pytest.raises(TimeoutError):
        await plugin.wait_for_state_to_be(
            LightEntity("light.kitchen"),
            "on",
            timeout=Interval(seconds=0, milliseconds=50),
        )

    assert registered_ids == ["listener-abc"], "Listener was never registered"
    assert "listener-abc" in cancelled_ids, "Listener was not cancelled after timeout"


async def test_wait_for_state_to_be_no_double_set_result(mock_app_wrapper):
    """Two concurrent callback invocations must not both call future.set_result."""
    # Use state "on" with no duration so get_full_state is NOT called; the
    # second check is just the future.done() guard after the sleep path.
    registered_callbacks: list[Any] = []

    class FakeCallbacksConc:
        def listen_state_extended(self, entity_id, callback, *, immediate=False):
            registered_callbacks.append(callback)
            return "listener-id"

        def cancel_callback(self, cid: str) -> None:
            pass

    hass_core = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    plugin._HassPlugin__callbacks = FakeCallbacksConc()  # type: ignore[attr-defined]
    plugin._HassPlugin__hass = hass_core  # type: ignore[attr-defined]

    task = asyncio.create_task(plugin.wait_for_state_to_be(LightEntity("light.kitchen"), "on"))
    await asyncio.sleep(0)

    assert registered_callbacks, "Callback was not registered"
    cb = registered_callbacks[0]
    e = LightEntity("light.kitchen")

    # First invocation resolves future; second sees future.done()=True and skips.
    # Must not raise InvalidStateError.
    await cb(e, "state", "off", "on")
    await cb(e, "state", "off", "on")

    await asyncio.wait_for(task, timeout=1)


# ---------------------------------------------------------------------------
# Servent creation timeout during startup warns and continues.
# Raising here proved wrong in production: entities disabled in Home Assistant
# never appear in the state cache, and failing the app for that took down
# 9 live apps. Only the RUNNING (interactive) path raises.
# ---------------------------------------------------------------------------


async def test_servent_creation_timeout_non_running_does_not_raise(mock_app_wrapper):
    """In non-RUNNING state, a creation timeout must warn and return, not raise."""
    from domovoy.core.app_infra import AppStatus

    mock_app_wrapper.status = AppStatus.INITIALIZING  # type: ignore[attr-defined]

    from domovoy.plugins.servents import ServentsPlugin
    from servents.data_model.entity_configs import SensorConfig, DeviceConfig

    plugin = ServentsPlugin("servents", mock_app_wrapper)  # type: ignore[arg-type]

    fake_hass = MagicMock()
    fake_hass.get_entity_id_by_attribute.return_value = []
    fake_hass.services.servents.create_entity = AsyncMock()

    plugin._ServentsPlugin__hass = fake_hass  # type: ignore[attr-defined]
    plugin._ServentsPlugin__callbacks = MagicMock()  # type: ignore[attr-defined]
    plugin._ServentsPlugin__meta = MagicMock()  # type: ignore[attr-defined]
    plugin._ServentsPlugin__meta.get_app_name.return_value = "test_app"  # type: ignore[attr-defined]

    entity_config = SensorConfig(servent_id="my_sensor", name="My Sensor")
    entity_config.servent_id = "test_app-my_sensor"
    entity_config.app_name = "test_app"

    device_config = DeviceConfig(
        device_id="test_app",
        name="test_app",
        model="test_app",
        manufacturer="test/TestApp",
        version="Domovoy",
        app_name="test_app",
    )

    # _create_entity polls, never finds the entity, and must complete without
    # raising (the entity may simply be disabled in Home Assistant).
    await plugin._create_entity(entity_config, device_config, wait_for_creation=True)


# ---------------------------------------------------------------------------
# listen_button_press retains listener_id on the returned button
# ---------------------------------------------------------------------------


async def test_listen_button_press_retains_listener_id(mock_app_wrapper):
    """The returned button object must have a listener_id attribute for cancellation."""
    from domovoy.plugins.servents import ServentsPlugin
    from servents.data_model.entity_configs import DeviceConfig
    from domovoy.plugins.servents.entities import ServEntButton

    plugin = ServentsPlugin("servents", mock_app_wrapper)  # type: ignore[arg-type]

    fake_hass = MagicMock()
    fake_hass.get_entity_id_by_attribute.return_value = []
    fake_hass.services.servents.create_entity = AsyncMock()

    fake_callbacks = MagicMock()
    fake_callbacks.listen_event.return_value = "cb-listener-id-42"

    fake_meta = MagicMock()
    fake_meta.get_app_name.return_value = "test_app"

    fake_device = DeviceConfig(
        device_id="test_app",
        name="test_app",
        model="test_app",
        manufacturer="test/TestApp",
        version="Domovoy",
        app_name="test_app",
    )

    plugin._ServentsPlugin__hass = fake_hass  # type: ignore[attr-defined]
    plugin._ServentsPlugin__callbacks = fake_callbacks  # type: ignore[attr-defined]
    plugin._ServentsPlugin__meta = fake_meta  # type: ignore[attr-defined]
    plugin._ServentsPlugin__default_device_for_app = fake_device  # type: ignore[attr-defined]

    fake_button = MagicMock(spec=ServEntButton)
    fake_button.entity_config = MagicMock()
    fake_button.entity_config.servent_id = "test_app.my_event"

    async def fake_create_button(**kwargs):
        return fake_button

    plugin._create_button = fake_create_button  # type: ignore[method-assign]

    async def noop_callback() -> None:
        pass

    button = await plugin.listen_button_press(noop_callback, "Test Button", "my_event")

    assert hasattr(button, "listener_id"), "button.listener_id not set by listen_button_press"
    assert cast("Any", button).listener_id == "cb-listener-id-42"


# ---------------------------------------------------------------------------
# Entity lifecycle and availability tracking
# ---------------------------------------------------------------------------


class FakeHassCoreWithState(FakeHassCore):
    """FakeHassCore variant whose get_state returns a configurable state string."""

    def __init__(self, state: str = "on") -> None:
        super().__init__()
        self.state = state

    def get_state(self, entity_id: EntityID):
        from domovoy.plugins.hass.core import EntityState
        import datetime

        return EntityState(
            entity_id=entity_id,
            state=self.state,
            attributes={},
            last_changed=datetime.datetime.now(datetime.timezone.utc),
            last_updated=datetime.datetime.now(datetime.timezone.utc),
            raw_data={},
        )


class FakeLifecycleCallbacks:
    """Captures listeners and scheduled timers so tests can drive them manually.

    Mirrors the FakeCallbacksPlugin pattern used by the wait_for tests above,
    but also records run_in timers so `unavailable_for` behavior is testable.
    """

    def __init__(self) -> None:
        self.state_callbacks: list[Any] = []
        self.event_callbacks: list[Any] = []
        self.scheduled: dict[str, tuple[Any, tuple[Any, ...]]] = {}
        self.cancelled: list[str] = []
        self._next_timer = 0

    def listen_state_extended(self, entity_id, callback, *args, **kwargs):
        self.state_callbacks.append(callback)
        return "state-listener-1"

    def listen_event_extended(self, events, callback, *args, **kwargs):
        self.event_callbacks.append((events, callback))
        return "event-listener-1"

    def run_in(self, interval, callback, *args, **kwargs):
        self._next_timer += 1
        timer_id = f"timer-{self._next_timer}"
        self.scheduled[timer_id] = (callback, args)
        return timer_id

    def cancel_callback(self, callback_id: str) -> None:
        self.cancelled.append(callback_id)
        self.scheduled.pop(callback_id, None)

    async def fire_timer(self, timer_id: str) -> None:
        callback, args = self.scheduled.pop(timer_id)
        await callback(*args)


def _make_lifecycle_plugin(
    mock_app_wrapper,
    state: str = "on",
) -> tuple[HassPlugin, FakeLifecycleCallbacks]:
    plugin = HassPlugin("hass", mock_app_wrapper, FakeHassCoreWithState(state))  # type: ignore[arg-type]
    fake_cbs = FakeLifecycleCallbacks()
    # Inject callbacks plugin directly (bypass prepare() which needs real wrapper),
    # same seam as the wait_for tests above.
    plugin._HassPlugin__callbacks = fake_cbs  # type: ignore[attr-defined]
    return plugin, fake_cbs


def test_is_available_true_for_normal_state(mock_app_wrapper):
    """is_available must return True when entity state is a normal value."""
    plugin, _ = _make_lifecycle_plugin(mock_app_wrapper, state="on")
    assert plugin.is_available(LightEntity("light.kitchen")) is True


def test_is_available_false_for_unavailable(mock_app_wrapper):
    """is_available must return False when entity state is 'unavailable'."""
    plugin, _ = _make_lifecycle_plugin(mock_app_wrapper, state="unavailable")
    assert plugin.is_available(LightEntity("light.kitchen")) is False


def test_is_available_false_for_unknown(mock_app_wrapper):
    """is_available must return False when entity state is 'unknown'."""
    plugin, _ = _make_lifecycle_plugin(mock_app_wrapper, state="unknown")
    assert plugin.is_available(LightEntity("light.kitchen")) is False


async def test_listen_availability_fires_only_on_transitions(mock_app_wrapper):
    """The callback must fire on available<->unavailable transitions only."""
    plugin, fake_cbs = _make_lifecycle_plugin(mock_app_wrapper)
    entity = LightEntity("light.kitchen")
    events: list[tuple[EntityID, bool]] = []

    async def on_availability(entity_id: EntityID, is_available: bool) -> None:  # noqa: FBT001
        events.append((entity_id, is_available))

    listener_id = plugin.listen_availability(entity, on_availability)
    assert listener_id == "state-listener-1"
    assert len(fake_cbs.state_callbacks) == 1
    state_cb = fake_cbs.state_callbacks[0]

    # on -> off: both available, NOT a transition, must not fire
    await state_cb(entity, "state", "on", "off")
    assert events == []

    # off -> unavailable: transition to unavailable, must fire False
    await state_cb(entity, "state", "off", "unavailable")
    assert events == [(entity, False)]

    # unavailable -> unknown: both unavailable, must not fire
    await state_cb(entity, "state", "unavailable", "unknown")
    assert events == [(entity, False)]

    # unknown -> on: transition back to available, must fire True
    await state_cb(entity, "state", "unknown", "on")
    assert events == [(entity, False), (entity, True)]


async def test_listen_availability_unavailable_for_defers_and_fires(mock_app_wrapper):
    """With unavailable_for, the callback fires only after the window elapses
    while the entity is still unavailable."""
    plugin, fake_cbs = _make_lifecycle_plugin(mock_app_wrapper, state="unavailable")
    entity = LightEntity("light.kitchen")
    events: list[tuple[EntityID, bool]] = []

    async def on_availability(entity_id: EntityID, is_available: bool) -> None:  # noqa: FBT001
        events.append((entity_id, is_available))

    plugin.listen_availability(entity, on_availability, unavailable_for=Interval(minutes=15))
    state_cb = fake_cbs.state_callbacks[0]

    # Becomes unavailable: a timer is scheduled, no immediate callback
    await state_cb(entity, "state", "on", "unavailable")
    assert events == []
    assert len(fake_cbs.scheduled) == 1

    # Window elapses; hass state is still "unavailable" -> callback fires False
    timer_id = next(iter(fake_cbs.scheduled))
    await fake_cbs.fire_timer(timer_id)
    assert events == [(entity, False)]


async def test_listen_availability_unavailable_for_suppresses_on_recovery(mock_app_wrapper):
    """With unavailable_for, recovery within the window cancels the pending
    notification and suppresses the recovery callback: nothing fires."""
    plugin, fake_cbs = _make_lifecycle_plugin(mock_app_wrapper)
    entity = LightEntity("light.kitchen")
    events: list[tuple[EntityID, bool]] = []

    async def on_availability(entity_id: EntityID, is_available: bool) -> None:  # noqa: FBT001
        events.append((entity_id, is_available))

    plugin.listen_availability(entity, on_availability, unavailable_for=Interval(minutes=15))
    state_cb = fake_cbs.state_callbacks[0]

    # Becomes unavailable: timer scheduled
    await state_cb(entity, "state", "on", "unavailable")
    assert len(fake_cbs.scheduled) == 1
    timer_id = next(iter(fake_cbs.scheduled))

    # Recovers within the window: timer cancelled, NO callback at all
    await state_cb(entity, "state", "unavailable", "on")
    assert timer_id in fake_cbs.cancelled
    assert fake_cbs.scheduled == {}
    assert events == []

    # A later real transition still works normally after suppression
    await state_cb(entity, "state", "on", "unavailable")
    assert len(fake_cbs.scheduled) == 1


async def test_listen_entity_added_fires_on_entity_created(mock_app_wrapper):
    """listen_entity_added must route through listen_event_extended and fire on create."""
    plugin, fake_cbs = _make_lifecycle_plugin(mock_app_wrapper)
    added: list[EntityID] = []

    async def on_added(entity_id: EntityID) -> None:
        added.append(entity_id)

    listener_id = plugin.listen_entity_added(on_added)
    assert listener_id == "event-listener-1"
    assert len(fake_cbs.event_callbacks) == 1
    events, event_cb = fake_cbs.event_callbacks[0]
    assert events == "entity_registry_updated"

    await event_cb("entity_registry_updated", {"action": "create", "entity_id": "light.new_entity"})
    assert [str(e) for e in added] == ["light.new_entity"]

    # A remove action must NOT fire the added callback
    await event_cb("entity_registry_updated", {"action": "remove", "entity_id": "light.gone"})
    assert [str(e) for e in added] == ["light.new_entity"]


async def test_listen_entity_added_filters_by_domain_and_pattern(mock_app_wrapper):
    """Domain and pattern filters must exclude non-matching entities."""
    plugin, fake_cbs = _make_lifecycle_plugin(mock_app_wrapper)
    added: list[EntityID] = []

    async def on_added(entity_id: EntityID) -> None:
        added.append(entity_id)

    plugin.listen_entity_added(on_added, domain="light", pattern="light.kitchen_*")
    _, event_cb = fake_cbs.event_callbacks[0]

    # Wrong domain: filtered out
    await event_cb("entity_registry_updated", {"action": "create", "entity_id": "switch.kitchen_wall"})
    # Right domain, wrong pattern: filtered out
    await event_cb("entity_registry_updated", {"action": "create", "entity_id": "light.garage"})
    # Right domain and pattern: fires
    await event_cb("entity_registry_updated", {"action": "create", "entity_id": "light.kitchen_ceiling"})

    assert [str(e) for e in added] == ["light.kitchen_ceiling"]


async def test_listen_entity_removed_fires_on_entity_deleted(mock_app_wrapper):
    """listen_entity_removed must fire on remove and ignore create actions."""
    plugin, fake_cbs = _make_lifecycle_plugin(mock_app_wrapper)
    removed: list[EntityID] = []

    async def on_removed(entity_id: EntityID) -> None:
        removed.append(entity_id)

    listener_id = plugin.listen_entity_removed(on_removed)
    assert listener_id == "event-listener-1"
    _, event_cb = fake_cbs.event_callbacks[0]

    # Create action must NOT fire the removed callback
    await event_cb("entity_registry_updated", {"action": "create", "entity_id": "light.new"})
    assert removed == []

    # Remove action fires
    await event_cb("entity_registry_updated", {"action": "remove", "entity_id": "sensor.old_entity"})
    assert [str(e) for e in removed] == ["sensor.old_entity"]


# ---------------------------------------------------------------------------
# HassSyntheticDomain.__getattr__ underscore-prefix stripping
# ---------------------------------------------------------------------------


def test_digit_prefix_entity_strips_underscore():
    """Access to _3d_printer must resolve to 'light.3d_printer', not 'light._3d_printer'."""
    domain = HassSyntheticDomain(domain="light")
    entity_id = domain._3d_printer  # type: ignore[attr-defined]

    assert str(entity_id) == "light.3d_printer", f"Expected light.3d_printer, got {entity_id}"


def test_genuine_underscore_entity_is_not_stripped():
    """Access to _hidden must resolve to 'sensor._hidden', not 'sensor.hidden'."""
    domain = HassSyntheticDomain(domain="sensor")
    # Use __getattr__ directly to bypass Python name-mangling on the test side
    entity_id = domain.__getattr__("_hidden")

    assert str(entity_id) == "sensor._hidden", f"Expected sensor._hidden, got {entity_id}"


def test_normal_entity_unaffected():
    """Non-underscore names pass through unchanged."""
    domain = HassSyntheticDomain(domain="switch")
    entity_id = domain.__getattr__("living_room")

    assert str(entity_id) == "switch.living_room"


# ---------------------------------------------------------------------------
# Generalized waiting
# ---------------------------------------------------------------------------


async def test_wait_for_attribute_to_be_resolves_on_change(mock_app_wrapper):
    """wait_for_attribute_to_be must resolve when attribute reaches target value."""
    from domovoy.applications.types import Interval
    from domovoy.plugins.hass.domains import LightEntity

    registered_callbacks: list[Any] = []

    class FakeCallbacksAttr:
        def listen_attribute_extended(self, entity_id, attribute, callback, *, immediate=False):
            registered_callbacks.append(callback)
            return "listener-id"

        def cancel_callback(self, cid: str) -> None:
            pass

    hass_core = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    plugin._HassPlugin__callbacks = FakeCallbacksAttr()  # type: ignore[attr-defined]
    plugin._HassPlugin__hass = hass_core  # type: ignore[attr-defined]

    task = asyncio.create_task(plugin.wait_for_attribute_to_be(LightEntity("light.kitchen"), "brightness", 255))
    await asyncio.sleep(0)

    assert registered_callbacks, "Attribute listener was not registered"
    cb = registered_callbacks[0]
    e = LightEntity("light.kitchen")

    # Attribute changes to target value
    await cb(e, "brightness", 100, 255)

    await asyncio.wait_for(task, timeout=1)


async def test_wait_for_attribute_to_be_cancels_listener_on_timeout(mock_app_wrapper):
    """On timeout, wait_for_attribute_to_be must cancel the listener."""
    from domovoy.applications.types import Interval
    from domovoy.plugins.hass.domains import LightEntity

    cancelled_ids: list[str] = []
    registered_ids: list[str] = []

    class FakeCallbacksAttrTimeout:
        def listen_attribute_extended(self, entity_id, attribute, callback, *, immediate=False):
            registered_ids.append("attr-listener")
            return "attr-listener"

        def cancel_callback(self, cid: str) -> None:
            cancelled_ids.append(cid)

    hass_core = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    plugin._HassPlugin__callbacks = FakeCallbacksAttrTimeout()  # type: ignore[attr-defined]

    with pytest.raises(TimeoutError):
        await plugin.wait_for_attribute_to_be(
            LightEntity("light.kitchen"),
            "brightness",
            255,
            timeout=Interval(seconds=0, milliseconds=50),
        )

    assert "attr-listener" in cancelled_ids, "Attribute listener was not cancelled"


async def test_wait_for_predicate_resolves_immediately_when_true(mock_app_wrapper):
    """wait_for must resolve immediately if predicate is already True."""
    from domovoy.plugins.hass.domains import LightEntity

    hass_core = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    plugin._HassPlugin__callbacks = MagicMock()  # type: ignore[attr-defined]
    plugin._HassPlugin__hass = hass_core  # type: ignore[attr-defined]

    # Predicate that is already True
    def predicate():
        return True

    # Should resolve immediately without waiting
    await asyncio.wait_for(plugin.wait_for(predicate), timeout=1)


async def test_wait_for_predicate_re_evaluated_on_state_change(mock_app_wrapper):
    """wait_for must re-evaluate predicate when monitored entities change."""
    from domovoy.plugins.hass.domains import LightEntity

    registered_callbacks: list[Any] = []
    predicate_calls = 0

    class FakeCallbacksPred:
        def listen_state_extended(self, entity_id, callback, *, immediate=False):
            registered_callbacks.append(callback)
            return "listener-id"

        def cancel_callback(self, cid: str) -> None:
            pass

    hass_core = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    plugin._HassPlugin__callbacks = FakeCallbacksPred()  # type: ignore[attr-defined]
    plugin._HassPlugin__hass = hass_core  # type: ignore[attr-defined]

    def predicate():
        nonlocal predicate_calls
        predicate_calls += 1
        # Return False initially, then True after state change
        return predicate_calls > 1

    entities = [LightEntity("light.kitchen")]
    task = asyncio.create_task(plugin.wait_for(predicate, entities=entities))
    await asyncio.sleep(0)

    # Initial call returns False (predicate_calls=1)
    assert predicate_calls == 1

    # Trigger state change, which re-evaluates predicate
    cb = registered_callbacks[0]
    await cb(LightEntity("light.kitchen"), "state", "off", "on")

    # Should now resolve (predicate_calls=2)
    await asyncio.wait_for(task, timeout=1)
    assert predicate_calls == 2


async def test_wait_for_async_predicate(mock_app_wrapper):
    """wait_for must support async predicates."""
    from domovoy.plugins.hass.domains import LightEntity

    hass_core = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    plugin._HassPlugin__callbacks = MagicMock()  # type: ignore[attr-defined]
    plugin._HassPlugin__hass = hass_core  # type: ignore[attr-defined]

    async def async_predicate():
        return True

    # Should resolve immediately with async predicate
    await asyncio.wait_for(plugin.wait_for(async_predicate), timeout=1)


async def test_wait_for_any_returns_on_first_completion(mock_app_wrapper):
    """wait_for_any must return when first waiter completes."""
    from domovoy.applications.types import Interval

    # Track which awaitables complete
    completed = []

    async def quick_waiter():
        completed.append("quick")

    async def slow_waiter():
        await asyncio.sleep(10)
        completed.append("slow")

    # wait_for_any should return as soon as the quick waiter completes
    hass_core = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    plugin._HassPlugin__callbacks = MagicMock()  # type: ignore[attr-defined]

    # Wrap the awaitables (normally they would be wait_for_* calls)
    await asyncio.wait_for(plugin.wait_for_any(quick_waiter(), slow_waiter()), timeout=2)

    # Quick waiter should complete before timeout
    assert "quick" in completed


async def test_wait_for_any_cancels_remaining_on_timeout(mock_app_wrapper):
    """wait_for_any must cancel remaining waiters when it times out."""
    from domovoy.applications.types import Interval

    # Just test that wait_for_any properly handles timeout and cancels tasks
    # The listener cleanup is tested via wait_for_state_to_be timeout tests
    cancelled_count = [0]

    async def slow_waiter1():
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled_count[0] += 1
            raise

    async def slow_waiter2():
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled_count[0] += 1
            raise

    hass_core = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    plugin._HassPlugin__callbacks = MagicMock()  # type: ignore[attr-defined]

    with pytest.raises(TimeoutError):
        await plugin.wait_for_any(slow_waiter1(), slow_waiter2(), timeout=Interval(seconds=0, milliseconds=50))

    # Tasks should be cancelled
    await asyncio.sleep(0.1)  # Let cancellation propagate
    assert cancelled_count[0] >= 1, "Not all waiters were cancelled"


async def test_wait_for_attribute_with_duration(mock_app_wrapper):
    """wait_for_attribute_to_be with duration must wait for value to stabilize."""
    from domovoy.applications.types import Interval
    from domovoy.plugins.hass.domains import LightEntity
    import datetime

    registered_callbacks: list[Any] = []

    class FakeCallbacksAttrDur:
        def listen_attribute_extended(self, entity_id, attribute, callback, *, immediate=False):
            registered_callbacks.append(callback)
            return "listener-id"

        def cancel_callback(self, cid: str) -> None:
            pass

    hass_core = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    plugin._HassPlugin__callbacks = FakeCallbacksAttrDur()  # type: ignore[attr-defined]
    plugin._HassPlugin__hass = hass_core  # type: ignore[attr-defined]

    # Monkeypatch get_full_state to return controlled state
    original_get_full_state = plugin.get_full_state

    def mock_get_full_state(entity_id):
        from domovoy.plugins.hass.core import EntityState

        return EntityState(
            entity_id=entity_id,
            state="on",
            attributes={"brightness": 255},
            last_changed=datetime.datetime.now(datetime.timezone.utc),
            last_updated=datetime.datetime.now(datetime.timezone.utc),
            raw_data={},
        )

    plugin.get_full_state = mock_get_full_state  # type: ignore[assignment]

    task = asyncio.create_task(
        plugin.wait_for_attribute_to_be(
            LightEntity("light.kitchen"), "brightness", 255, duration=Interval(milliseconds=100)
        )
    )
    await asyncio.sleep(0)

    assert registered_callbacks, "Attribute listener was not registered"
    cb = registered_callbacks[0]

    # Callback fires with target value
    await cb(LightEntity("light.kitchen"), "brightness", 100, 255)

    # Should complete after duration
    await asyncio.wait_for(task, timeout=2)


# Retry policies for service calls
# ---------------------------------------------------------------------------


class FakeHassCoreWithTransientFailure(FakeHassCore):
    """Fails the first attempt, then succeeds."""

    def __init__(self) -> None:
        super().__init__()
        self.attempt_count = 0

    async def call_service(
        self,
        *,
        domain,
        service,
        service_data=None,
        entity_id=None,
        area_id=None,
        floor_id=None,
        device_id=None,
        label_id=None,
        return_response=False,
    ) -> HassData | None:
        self.attempt_count += 1
        self.calls.append(
            {
                "domain": domain,
                "service": service,
                "service_data": service_data,
                "entity_id": entity_id,
                "return_response": return_response,
                "attempt": self.attempt_count,
            }
        )
        if self.attempt_count == 1:
            raise HassApiCommandError(
                command_id=1,
                code=-1,
                message="Service temporarily unavailable",
                full_response={},
                original_command={},
            )
        return {"response": "success"}


async def test_retry_succeeds_after_transient_failure(mock_app_wrapper):
    """Service retries after transient failure and eventually succeeds."""
    from domovoy.applications.types import Retry, Interval

    hass_core = FakeHassCoreWithTransientFailure()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]

    result = await plugin.call_service(
        "light.turn_on",
        return_response=True,
        retry=Retry(attempts=2),
    )

    assert result == {"response": "success"}
    assert hass_core.attempt_count == 2
    assert len(hass_core.calls) == 2


async def test_retry_exhaustion_raises_on_throw_on_error(mock_app_wrapper):
    """When retries exhausted and throw_on_error=True, exception is raised."""
    from domovoy.applications.types import Retry

    class AlwaysFails(FakeHassCore):
        async def call_service(self, **kwargs) -> HassData | None:
            raise HassApiCommandError(
                command_id=1,
                code=-1,
                message="Permanent failure",
                full_response={},
                original_command={},
            )

    hass_core = AlwaysFails()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]

    with pytest.raises(HassApiCommandError):
        await plugin.call_service(
            "light.turn_on",
            throw_on_error=True,
            retry=Retry(attempts=2),
        )


async def test_retry_exhaustion_returns_none_on_no_throw(mock_app_wrapper):
    """When retries exhausted and throw_on_error=False, None is returned."""
    from domovoy.applications.types import Retry

    class AlwaysFails(FakeHassCore):
        async def call_service(self, **kwargs) -> HassData | None:
            raise HassApiCommandError(
                command_id=1,
                code=-1,
                message="Permanent failure",
                full_response={},
                original_command={},
            )

    hass_core = AlwaysFails()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]

    result = await plugin.call_service(
        "light.turn_on",
        throw_on_error=False,
        retry=Retry(attempts=2),
    )

    assert result is None


async def test_no_retry_on_immediate_success(mock_app_wrapper):
    """Successful call does not retry."""
    from domovoy.applications.types import Retry

    hass_core = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]

    result = await plugin.call_service(
        "light.turn_on",
        return_response=False,
        retry=Retry(attempts=3),
    )

    assert result is None
    assert len(hass_core.calls) == 1


async def test_retry_with_backoff_delays(mock_app_wrapper):
    """Retry policy with backoff applies appropriate delays."""
    from domovoy.applications.types import Retry, Interval
    import time

    hass_core = FakeHassCoreWithTransientFailure()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]

    start = time.monotonic()
    result = await plugin.call_service(
        "light.turn_on",
        return_response=True,
        retry=Retry(attempts=2, backoff=Interval(milliseconds=50)),
    )
    elapsed = time.monotonic() - start

    assert result == {"response": "success"}
    # Should have waited at least 50ms between attempts
    assert elapsed >= 0.04


class FakeHassCoreMutableState(FakeHassCore):
    """FakeHassCore whose reported state is controlled by the test."""

    def __init__(self, initial_state: str = "off") -> None:
        super().__init__()
        self.state_value = initial_state

    def get_state(self, entity_id: EntityID):
        import datetime

        from domovoy.plugins.hass.core import EntityState

        return EntityState(
            entity_id=entity_id,
            state=self.state_value,
            attributes={},
            last_changed=datetime.datetime.now(datetime.timezone.utc),
            last_updated=datetime.datetime.now(datetime.timezone.utc),
            raw_data={},
        )


async def test_call_and_confirm_succeeds_when_state_reached(mock_app_wrapper):
    """call_and_confirm returns the service result when the entity reaches the state."""
    from domovoy.applications.types import Interval
    from domovoy.plugins.hass.domains import get_type_instance_for_entity_id

    hass_core = FakeHassCoreMutableState("off")
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    entity_id = get_type_instance_for_entity_id("switch.plug")

    async def fake_turn_on(**kwargs) -> HassData | None:
        hass_core.state_value = "on"
        return {"response": "ok"}

    result = await plugin.call_and_confirm(
        fake_turn_on,
        entity_id=entity_id,
        expect_state="on",
        within=Interval(seconds=1),
    )

    assert result == {"response": "ok"}


async def test_call_and_confirm_retries_then_succeeds(mock_app_wrapper):
    """call_and_confirm retries the service call when confirmation fails, then succeeds."""
    from domovoy.applications.types import Interval, Retry
    from domovoy.plugins.hass.domains import get_type_instance_for_entity_id

    hass_core = FakeHassCoreMutableState("off")
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    entity_id = get_type_instance_for_entity_id("switch.plug")

    call_count = 0

    async def flaky_turn_on(**kwargs) -> HassData | None:
        nonlocal call_count
        call_count += 1
        if call_count >= 2:
            hass_core.state_value = "on"  # device only reacts on the second command
        return {"response": f"call_{call_count}"}

    result = await plugin.call_and_confirm(
        flaky_turn_on,
        entity_id=entity_id,
        expect_state="on",
        within=Interval(milliseconds=100),
        retry=Retry(attempts=3),
    )

    assert result == {"response": "call_2"}
    assert call_count == 2


async def test_call_and_confirm_raises_when_state_never_reached(mock_app_wrapper):
    """call_and_confirm retries then raises HassConfirmationError carrying the last state."""
    from domovoy.applications.types import Interval, Retry
    from domovoy.plugins.hass.domains import get_type_instance_for_entity_id
    from domovoy.plugins.hass.exceptions import HassConfirmationError

    hass_core = FakeHassCoreMutableState("off")
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    entity_id = get_type_instance_for_entity_id("switch.plug")

    call_count = 0

    async def dead_device_turn_on(**kwargs) -> HassData | None:
        nonlocal call_count
        call_count += 1
        return None  # command accepted, device never reacts

    with pytest.raises(HassConfirmationError) as exc_info:
        await plugin.call_and_confirm(
            dead_device_turn_on,
            entity_id=entity_id,
            expect_state="on",
            within=Interval(milliseconds=30),
            retry=Retry(attempts=2),
        )

    assert call_count == 2
    assert exc_info.value.last_state == "off"
    assert exc_info.value.expected_states == ["on"]
    assert exc_info.value.attempts == 2


async def test_call_and_confirm_retries_service_call_error(mock_app_wrapper):
    """A failing service call counts as a failed attempt; the error is carried on the final raise."""
    from domovoy.applications.types import Interval, Retry
    from domovoy.plugins.hass.domains import get_type_instance_for_entity_id
    from domovoy.plugins.hass.exceptions import HassConfirmationError

    hass_core = FakeHassCoreMutableState("off")
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    entity_id = get_type_instance_for_entity_id("switch.plug")

    async def always_fails(**kwargs) -> HassData | None:
        raise HassApiCommandError(
            command_id=1,
            code=-1,
            message="integration reloading",
            full_response={},
            original_command={},
        )

    with pytest.raises(HassConfirmationError) as exc_info:
        await plugin.call_and_confirm(
            always_fails,
            entity_id=entity_id,
            expect_state="on",
            within=Interval(milliseconds=10),
            retry=Retry(attempts=2),
        )

    assert isinstance(exc_info.value.last_error, HassApiCommandError)
    assert exc_info.value.attempts == 2


async def test_call_and_confirm_forwards_service_kwargs(mock_app_wrapper):
    """Extra kwargs are forwarded to the service call on every attempt."""
    from domovoy.applications.types import Interval
    from domovoy.plugins.hass.domains import get_type_instance_for_entity_id

    hass_core = FakeHassCoreMutableState("off")
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    entity_id = get_type_instance_for_entity_id("light.lamp")

    seen_kwargs: dict[str, Any] = {}

    async def fake_turn_on(**kwargs) -> HassData | None:
        seen_kwargs.update(kwargs)
        hass_core.state_value = "on"
        return None

    await plugin.call_and_confirm(
        fake_turn_on,
        entity_id=entity_id,
        expect_state="on",
        within=Interval(seconds=1),
        brightness=255,
    )

    assert seen_kwargs["entity_id"] is entity_id
    assert seen_kwargs["brightness"] == 255
