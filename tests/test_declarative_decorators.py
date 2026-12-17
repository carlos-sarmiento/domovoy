"""Tests for Declarative decorator API.

Covers:
- Each decorator registers the correct callback kind with the right kwargs.
- Filters (to=, from_=, for_=) and rate controls (debounce=, throttle=,
  cooldown=) pass through verbatim.
- Decorated methods remain directly callable (no wrapper is applied).
- Mutual-exclusion of rate controls raises ValueError at decoration time.
- Lambda / callable entity IDs and times are resolved after initialize().
- Stacked decorators on a single method register multiple callbacks.
- Inheritance: child class decorators shadow parent (MRO respected).
- Imperative + declarative registrations coexist without duplication.
- Hot-reload safety: a fresh ``_collect_specs`` call produces the same set.
- ``_register_declarative_callbacks`` is a no-op on apps with no decorated methods.
"""

from __future__ import annotations

import datetime
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from domovoy.applications.decorators import (
    _collect_specs,
    _register_declarative_callbacks,
    _SPECS_ATTR,
    daily,
    every,
    hourly,
    minutely,
    on_attribute,
    on_event,
    on_state,
    on_webhook,
    run_at,
    run_in,
    run_once,
    secondly,
    on_sun_event,
)
from domovoy.applications.types import Interval
from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.services.callback_register import CallbackRegister
from domovoy.core.services.event_listener import EventListener
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.plugins.callbacks import CallbacksPlugin
from domovoy.plugins.hass.entity_id import EntityID

_UTC = "UTC"

# ---------------------------------------------------------------------------
# Test harness (mirrors test_listener_filters.py)
# ---------------------------------------------------------------------------


class _FakeConfig:
    timezone = _UTC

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


def _make_register() -> CallbackRegister:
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
        return CallbackRegister(resources, event_listener)


# Minimal fake EntityID so tests don't need HA wiring.
class _FakeEntityID(EntityID):
    def __init__(self, name: str = "test.entity") -> None:
        super().__init__(entity_id=name)


ENTITY_A = _FakeEntityID("sensor.a")
ENTITY_B = _FakeEntityID("sensor.b")


class _FakeApp:
    """Minimal stand-in for AppBase — carries only the ``callbacks`` attribute."""

    def __init__(self, plugin: CallbacksPlugin) -> None:
        self.callbacks = plugin
        self.config = MagicMock()


@pytest.fixture
def setup():
    """Yield a (wrapper, plugin, fake_app) triple with config patched."""
    patchers = _patch_config()
    for p in patchers:
        p.start()
    wrapper = _make_wrapper()
    register = _make_register()
    plugin = CallbacksPlugin("callbacks", wrapper, register)
    plugin._CallbacksPlugin__hass = None  # type: ignore[attr-defined]
    # Intercept scheduler calls so no real APScheduler job is needed.
    plugin._schedule_timer_fire = MagicMock(return_value="scheduler-fake-1")  # type: ignore[method-assign]
    app = _FakeApp(plugin)
    try:
        yield wrapper, plugin, app
    finally:
        for p in patchers:
            p.stop()


# ---------------------------------------------------------------------------
# 1. Decorator stamps — methods remain callable
# ---------------------------------------------------------------------------


def test_decorated_method_remains_callable():
    """The decorator must NOT wrap the function; just stamp metadata."""

    @on_state(ENTITY_A)
    def my_handler(self, new):
        return f"new={new}"

    # The original function is still directly callable.
    assert my_handler(None, "on") == "new=on"
    assert hasattr(my_handler, _SPECS_ATTR)
    specs = getattr(my_handler, _SPECS_ATTR)
    assert len(specs) == 1
    assert specs[0]["kind"] == "on_state"


def test_stacked_decorators_produce_multiple_specs():
    """Multiple decorators on the same method yield multiple spec entries."""

    @on_event("custom_event")
    @on_state(ENTITY_A, to="on")
    def multi_handler(self):
        pass

    specs = getattr(multi_handler, _SPECS_ATTR)
    assert len(specs) == 2
    kinds = {s["kind"] for s in specs}
    assert kinds == {"on_state", "on_event"}


# ---------------------------------------------------------------------------
# 2. on_state decorator and kwargs pass-through
# ---------------------------------------------------------------------------


def test_on_state_basic(setup):
    _, plugin, app = setup
    with patch.object(plugin, "listen_state", return_value=["cid-1"]) as mock_ls:

        @on_state(ENTITY_A, to="on", from_="off", for_="5m", immediate=True)
        def handler(self, new):
            pass

        app_ns: Any = MagicMock()
        app_ns.callbacks = plugin

        # Wire the handler as a bound method on our fake app.
        bound = lambda _new: None  # noqa: E731
        bound.__name__ = "handler"

        with patch.object(plugin, "listen_state", return_value=["cid-1"]) as mock_ls2:
            # Directly call the registration logic.
            from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

            spec = getattr(handler, _SPECS_ATTR)[0]
            _dispatch_registration(app, plugin, bound, spec, "on_state")

        call_kwargs = mock_ls2.call_args
        assert call_kwargs[0][0] == ENTITY_A  # entity positional
        assert call_kwargs[1]["to"] == "on"
        assert call_kwargs[1]["from_"] == "off"
        assert call_kwargs[1]["for_"] == "5m"
        assert call_kwargs[1]["immediate"] is True


def test_on_state_debounce_passes_through(setup):
    _, plugin, app = setup

    @on_state(ENTITY_A, debounce="2s")
    def handler(self, new):
        pass

    with patch.object(plugin, "listen_state", return_value=["cid-1"]) as mock_ls:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        bound.__name__ = "handler"
        _dispatch_registration(app, plugin, bound, spec, "on_state")

    assert mock_ls.call_args[1]["debounce"] == "2s"
    assert mock_ls.call_args[1]["throttle"] is None
    assert mock_ls.call_args[1]["cooldown"] is None


def test_on_state_throttle_passes_through(setup):
    _, plugin, app = setup

    @on_state(ENTITY_A, throttle=Interval(seconds=10))
    def handler(self, new):
        pass

    with patch.object(plugin, "listen_state", return_value=["cid-1"]) as mock_ls:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "on_state")

    assert mock_ls.call_args[1]["throttle"] == Interval(seconds=10)


def test_on_state_cooldown_passes_through(setup):
    _, plugin, app = setup

    @on_state(ENTITY_A, cooldown=datetime.timedelta(minutes=5))
    def handler(self, new):
        pass

    with patch.object(plugin, "listen_state", return_value=["cid-1"]) as mock_ls:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "on_state")

    assert mock_ls.call_args[1]["cooldown"] == datetime.timedelta(minutes=5)


# ---------------------------------------------------------------------------
# 3. Rate control mutual exclusion raises at decoration time
# ---------------------------------------------------------------------------


def test_mutual_exclusion_debounce_throttle():
    with pytest.raises(ValueError, match="mutually exclusive"):

        @on_state(ENTITY_A, debounce="2s", throttle="3s")
        def handler(self, new):
            pass


def test_mutual_exclusion_debounce_cooldown():
    with pytest.raises(ValueError, match="mutually exclusive"):

        @on_state(ENTITY_A, debounce="2s", cooldown="3s")
        def handler(self, new):
            pass


def test_mutual_exclusion_throttle_cooldown():
    with pytest.raises(ValueError, match="mutually exclusive"):

        @on_state(ENTITY_A, throttle="2s", cooldown="3s")
        def handler(self, new):
            pass


def test_mutual_exclusion_all_three():
    with pytest.raises(ValueError, match="mutually exclusive"):

        @on_state(ENTITY_A, debounce="1s", throttle="2s", cooldown="3s")
        def handler(self, new):
            pass


def test_mutual_exclusion_on_attribute():
    with pytest.raises(ValueError, match="mutually exclusive"):

        @on_attribute(ENTITY_A, "brightness", debounce="2s", throttle="3s")
        def handler(self, new):
            pass


# ---------------------------------------------------------------------------
# 4. Lambda / callable entity resolution
# ---------------------------------------------------------------------------


def test_on_state_lambda_entity_resolved_at_registration(setup):
    _, plugin, app = setup

    @on_state(lambda _self: ENTITY_B)
    def handler(self, new):
        pass

    with patch.object(plugin, "listen_state", return_value=["cid-1"]) as mock_ls:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "on_state")

    # Lambda should have been resolved to ENTITY_B, not the lambda itself.
    assert mock_ls.call_args[0][0] == ENTITY_B


def test_on_state_callable_entity_receives_app(setup):
    _, plugin, app = setup
    received: list[Any] = []

    def entity_factory(self):
        received.append(self)
        return ENTITY_B

    @on_state(entity_factory)
    def handler(self, new):
        pass

    with patch.object(plugin, "listen_state", return_value=["cid-1"]):
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "on_state")

    assert received == [app]


# ---------------------------------------------------------------------------
# 5. on_attribute decorator
# ---------------------------------------------------------------------------


def test_on_attribute_registers_correct_attribute(setup):
    _, plugin, app = setup

    @on_attribute(ENTITY_A, "brightness", to=255)
    def handler(self, new):
        pass

    with patch.object(plugin, "listen_attribute", return_value=["cid-1"]) as mock_la:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "on_attribute")

    assert mock_la.call_args[0][1] == "brightness"
    assert mock_la.call_args[1]["to"] == 255


# ---------------------------------------------------------------------------
# 6. on_event decorator
# ---------------------------------------------------------------------------


def test_on_event_single_string(setup):
    _, plugin, app = setup

    @on_event("zwave_js_value_notification")
    def handler(self, data):
        pass

    with patch.object(plugin, "listen_event", return_value="cid-1") as mock_le:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "on_event")

    assert mock_le.call_args[0][0] == "zwave_js_value_notification"


def test_on_event_list_of_events(setup):
    _, plugin, app = setup

    @on_event(["state_changed", "call_service"])
    def handler(self, event_name, data):
        pass

    with patch.object(plugin, "listen_event", return_value="cid-1") as mock_le:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "on_event")

    assert mock_le.call_args[0][0] == ["state_changed", "call_service"]


def test_on_event_oneshot_passes_through(setup):
    _, plugin, app = setup

    @on_event("custom", oneshot=True)
    def handler(self):
        pass

    with patch.object(plugin, "listen_event", return_value="cid-1") as mock_le:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "on_event")

    assert mock_le.call_args[1]["oneshot"] is True


# ---------------------------------------------------------------------------
# 7. on_webhook decorator
# ---------------------------------------------------------------------------


def test_on_webhook_registers_path(setup):
    _, plugin, app = setup

    @on_webhook("push")
    def handler(self, body):
        pass

    with patch.object(plugin, "listen_webhook", return_value="cid-1") as mock_wh:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "on_webhook")

    assert mock_wh.call_args[0][0] == "push"


def test_on_webhook_methods_passed_through(setup):
    _, plugin, app = setup

    @on_webhook("ping", methods=["GET", "POST"])
    def handler(self):
        pass

    with patch.object(plugin, "listen_webhook", return_value="cid-1") as mock_wh:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "on_webhook")

    assert mock_wh.call_args[1]["methods"] == ["GET", "POST"]


# ---------------------------------------------------------------------------
# 8. Scheduling decorators
# ---------------------------------------------------------------------------


def test_daily_default_time(setup):
    _, plugin, app = setup

    @daily()
    def handler(self):
        pass

    with patch.object(plugin, "run_daily", return_value="cid-1") as mock_rd:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "daily")

    assert mock_rd.call_args[0][1] == "now"


def test_daily_explicit_time(setup):
    _, plugin, app = setup

    @daily(time="22:30")
    def handler(self):
        pass

    with patch.object(plugin, "run_daily", return_value="cid-1") as mock_rd:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "daily")

    assert mock_rd.call_args[0][1] == "22:30"


def test_daily_lambda_time_resolved(setup):
    _, plugin, app = setup
    target_time = datetime.time(22, 30)

    @daily(time=lambda _self: target_time)
    def handler(self):
        pass

    with patch.object(plugin, "run_daily", return_value="cid-1") as mock_rd:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "daily")

    assert mock_rd.call_args[0][1] == target_time


def test_hourly_delegates_to_run_hourly(setup):
    _, plugin, app = setup

    @hourly()
    def handler(self):
        pass

    with patch.object(plugin, "run_hourly", return_value="cid-1") as mock_rh:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "hourly")

    assert mock_rh.called


def test_minutely_delegates_to_run_minutely(setup):
    _, plugin, app = setup

    @minutely()
    def handler(self):
        pass

    with patch.object(plugin, "run_minutely", return_value="cid-1") as mock_rm:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "minutely")

    assert mock_rm.called


def test_secondly_delegates_to_run_secondly(setup):
    _, plugin, app = setup

    @secondly()
    def handler(self):
        pass

    with patch.object(plugin, "run_secondly", return_value="cid-1") as mock_rs:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "secondly")

    assert mock_rs.called


def test_every_interval_and_start(setup):
    _, plugin, app = setup

    @every("5m", start="now")
    def handler(self):
        pass

    with patch.object(plugin, "run_every", return_value="cid-1") as mock_re:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "every")

    assert mock_re.call_args[0][0] == "5m"
    assert mock_re.call_args[0][2] == "now"


def test_every_callable_interval(setup):
    _, plugin, app = setup
    target_interval = Interval(minutes=10)

    @every(lambda _self: target_interval)
    def handler(self):
        pass

    with patch.object(plugin, "run_every", return_value="cid-1") as mock_re:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "every")

    assert mock_re.call_args[0][0] == target_interval


def test_run_in_delegates(setup):
    _, plugin, app = setup

    @run_in("30s")
    def handler(self):
        pass

    with patch.object(plugin, "run_in", return_value="cid-1") as mock_ri:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "run_in")

    assert mock_ri.call_args[0][0] == "30s"


def test_run_at_concrete_datetime(setup):
    _, plugin, app = setup
    target = datetime.datetime(2026, 12, 25, 9, 0, tzinfo=ZoneInfo("UTC"))

    @run_at(target)
    def handler(self):
        pass

    with patch.object(plugin, "run_at", return_value="cid-1") as mock_ra:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "run_at")

    assert mock_ra.call_args[0][1] == target


def test_run_at_callable(setup):
    _, plugin, app = setup
    target = datetime.datetime(2026, 12, 25, 9, 0, tzinfo=ZoneInfo("UTC"))

    @run_at(lambda _self: target)
    def handler(self):
        pass

    with patch.object(plugin, "run_at", return_value="cid-1") as mock_ra:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "run_at")

    assert mock_ra.call_args[0][1] == target


def test_run_once_string_time(setup):
    _, plugin, app = setup

    @run_once("06:00")
    def handler(self):
        pass

    with patch.object(plugin, "run_once", return_value="cid-1") as mock_ro:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "run_once")

    # String "06:00" should be parsed to datetime.time
    called_time = mock_ro.call_args[0][0]
    assert isinstance(called_time, datetime.time)
    assert called_time.hour == 6
    assert called_time.minute == 0


def test_run_once_time_object(setup):
    _, plugin, app = setup
    target_time = datetime.time(6, 0)

    @run_once(target_time)
    def handler(self):
        pass

    with patch.object(plugin, "run_once", return_value="cid-1") as mock_ro:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "run_once")

    assert mock_ro.call_args[0][0] == target_time


def test_on_sun_event_delegates(setup):
    _, plugin, app = setup

    @on_sun_event("sunset", delta=Interval(minutes=30))
    def handler(self):
        pass

    with patch.object(plugin, "run_daily_on_sun_event", return_value="cid-1") as mock_se:
        from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

        spec = getattr(handler, _SPECS_ATTR)[0]
        bound = MagicMock()
        _dispatch_registration(app, plugin, bound, spec, "on_sun_event")

    assert mock_se.call_args[0][1] == "sunset"
    assert mock_se.call_args[0][2] == Interval(minutes=30)


# ---------------------------------------------------------------------------
# 9. _collect_specs respects MRO and inheritance
# ---------------------------------------------------------------------------


def test_collect_specs_basic(setup):
    _, plugin, app = setup

    class MyApp:
        def __init__(self):
            self.callbacks = plugin

        @on_state(ENTITY_A)
        def on_door(self, new):
            pass

        @daily(time="22:30")
        def nightly(self):
            pass

    my_app = MyApp()
    specs = _collect_specs(my_app)
    assert len(specs) == 2
    kinds = [s["kind"] for _, s in specs]
    assert "on_state" in kinds
    assert "daily" in kinds


def test_collect_specs_inheritance_child_wins(setup):
    """Child's decoration overrides the parent's — method appears once."""
    _, plugin, app = setup

    class Parent:
        @on_state(ENTITY_A, to="on")
        def on_door(self, new):
            pass

    class Child(Parent):
        @on_state(ENTITY_B, to="off")
        def on_door(self, new):
            pass

    child = Child()
    specs = _collect_specs(child)
    # Should only appear once, using Child's version (ENTITY_B, to="off")
    assert len(specs) == 1
    _method, spec = specs[0]
    assert spec["entity"] == ENTITY_B
    assert spec["to"] == "off"


def test_collect_specs_inherited_non_overridden(setup):
    """Parent decorator present but not overridden in child is still collected."""
    _, plugin, app = setup

    class Parent:
        @on_event("my_event")
        def on_event_handler(self, data):
            pass

    class Child(Parent):
        @daily(time="09:00")
        def morning(self):
            pass

    child = Child()
    specs = _collect_specs(child)
    assert len(specs) == 2
    kinds = [s["kind"] for _, s in specs]
    assert "on_event" in kinds
    assert "daily" in kinds


def test_collect_specs_no_decorated_methods(setup):
    """App with no decorated methods returns empty list."""
    _, plugin, app = setup

    class Plain:
        def something(self):
            pass

    plain = Plain()
    assert _collect_specs(plain) == []


def test_collect_specs_stacked_decorators(setup):
    """Stacked decorators on one method produce multiple spec pairs."""
    _, plugin, app = setup

    class MyApp:
        @on_event("evt_a")
        @on_event("evt_b")
        def handler(self, data):
            pass

    my_app = MyApp()
    specs = _collect_specs(my_app)
    assert len(specs) == 2
    events = [s["events"] for _, s in specs]
    assert "evt_a" in events
    assert "evt_b" in events


# ---------------------------------------------------------------------------
# 10. _register_declarative_callbacks — integration path
# ---------------------------------------------------------------------------


def test_register_declarative_noop_on_plain_app(setup):
    _, plugin, app = setup

    class Plain:
        def __init__(self, callbacks):
            self.callbacks = callbacks

    with patch.object(plugin, "listen_state") as mock_ls, patch.object(plugin, "listen_event") as mock_le:
        plain = Plain(plugin)
        _register_declarative_callbacks(plain)
        mock_ls.assert_not_called()
        mock_le.assert_not_called()


def test_register_declarative_calls_listen_state(setup):
    _, plugin, app = setup

    class MyApp:
        def __init__(self, callbacks):
            self.callbacks = callbacks

        @on_state(ENTITY_A, to="on")
        def on_change(self, new):
            pass

    my_app = MyApp(plugin)

    with patch.object(plugin, "listen_state", return_value=["cid-1"]) as mock_ls:
        _register_declarative_callbacks(my_app)

    mock_ls.assert_called_once()
    assert mock_ls.call_args[0][0] == ENTITY_A
    assert mock_ls.call_args[1]["to"] == "on"


def test_register_declarative_calls_listen_event(setup):
    _, plugin, app = setup

    class MyApp:
        def __init__(self, callbacks):
            self.callbacks = callbacks

        @on_event("custom_event")
        def on_evt(self, data):
            pass

    my_app = MyApp(plugin)

    with patch.object(plugin, "listen_event", return_value="cid-1") as mock_le:
        _register_declarative_callbacks(my_app)

    mock_le.assert_called_once()
    assert mock_le.call_args[0][0] == "custom_event"


def test_register_declarative_calls_run_daily(setup):
    _, plugin, app = setup

    class MyApp:
        def __init__(self, callbacks):
            self.callbacks = callbacks

        @daily(time="22:30")
        def nightly(self):
            pass

    my_app = MyApp(plugin)

    with patch.object(plugin, "run_daily", return_value="cid-1") as mock_rd:
        _register_declarative_callbacks(my_app)

    mock_rd.assert_called_once()


def test_register_declarative_multiple_decorators(setup):
    _, plugin, app = setup

    class MyApp:
        def __init__(self, callbacks):
            self.callbacks = callbacks

        @on_state(ENTITY_A, to="on")
        def on_a(self, new):
            pass

        @daily(time="08:00")
        def morning(self):
            pass

        @on_event("zwave_event")
        def on_zwave(self, data):
            pass

    my_app = MyApp(plugin)

    with (
        patch.object(plugin, "listen_state", return_value=["cid-1"]) as mock_ls,
        patch.object(plugin, "run_daily", return_value="cid-2") as mock_rd,
        patch.object(plugin, "listen_event", return_value="cid-3") as mock_le,
    ):
        _register_declarative_callbacks(my_app)

    mock_ls.assert_called_once()
    mock_rd.assert_called_once()
    mock_le.assert_called_once()


# ---------------------------------------------------------------------------
# 11. Imperative + declarative coexistence
# ---------------------------------------------------------------------------


def test_imperative_and_declarative_coexist(setup):
    """Calling listen_state imperatively in an initialize-style call
    and having a @on_state decorator should produce two registrations."""
    _, plugin, app = setup

    class MyApp:
        def __init__(self, callbacks):
            self.callbacks = callbacks

        def imperative_setup(self):
            # Simulate what would be in initialize()
            self.callbacks.listen_state(ENTITY_B, self.on_b, to="off")

        @on_state(ENTITY_A, to="on")
        def on_a(self, new):
            pass

        def on_b(self, new):
            pass

    my_app = MyApp(plugin)

    with (
        patch.object(plugin, "listen_state", return_value=["cid-1"]) as mock_ls,
    ):
        my_app.imperative_setup()
        _register_declarative_callbacks(my_app)

    # Should have been called twice: once imperatively, once declaratively.
    assert mock_ls.call_count == 2


# ---------------------------------------------------------------------------
# 12. Hot-reload safety: repeated _collect_specs calls are idempotent
# ---------------------------------------------------------------------------


def test_collect_specs_idempotent():
    """_collect_specs is a pure read — calling it twice gives the same result."""

    class MyApp:
        def __init__(self):
            pass

        @on_event("evt")
        def handler(self, data):
            pass

    my_app = MyApp()
    first = _collect_specs(my_app)
    second = _collect_specs(my_app)
    assert len(first) == len(second) == 1
    assert first[0][1] == second[0][1]


# ---------------------------------------------------------------------------
# 13. Unknown kind raises ValueError
# ---------------------------------------------------------------------------


def test_dispatch_unknown_kind_raises(setup):
    _, plugin, app = setup
    from domovoy.applications.decorators import _dispatch_registration  # noqa: PLC0415

    with pytest.raises(ValueError, match="Unknown declarative callback kind"):
        _dispatch_registration(app, plugin, MagicMock(), {"kind": "totally_unknown"}, "totally_unknown")
