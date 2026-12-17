"""Tests for Domovoy App Library.

Covers the four library apps at the unit level:
- MotionActivatedLight
- DoorOpenAlert
- LeakAlert
- BatteryMonitor

Each test instantiates the config + app with all plugins replaced by
``MagicMock``s, calls ``initialize()`` directly, then exercises the registered
callbacks by calling them as plain coroutines.  The ``_make`` helpers return
the app alongside typed ``MagicMock`` handles for the ``callbacks`` and
``hass`` plugins so mock configuration and assertions are visible to pyright.
"""

from __future__ import annotations

import datetime
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.applications.types import Interval
from domovoy.library import (
    BatteryMonitor,
    BatteryMonitorConfig,
    DoorOpenAlert,
    DoorOpenAlertConfig,
    LeakAlert,
    LeakAlertConfig,
    MotionActivatedLight,
    MotionActivatedLightConfig,
)
from domovoy.plugins.callbacks.timer_handle import TimerHandle, TimerState
from domovoy.plugins.hass.types import EntityID


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _EntityIDStr:
    """Minimal EntityID-like object that satisfies str(x) calls."""

    def __init__(self, value: str) -> None:
        self._value = value

    def __str__(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return f"EntityID({self._value!r})"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _EntityIDStr):
            return self._value == other._value
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._value)


def _eid(value: str) -> EntityID:
    return _EntityIDStr(value)  # type: ignore[return-value]


def _make_fake_timer() -> MagicMock:
    """Return a MagicMock that behaves like a TimerHandle."""
    timer = MagicMock(spec=TimerHandle)
    timer.is_active = True
    timer.state = TimerState.PENDING
    return timer


def _make_app[T](app_class: type[T], config: Any) -> tuple[T, MagicMock, MagicMock]:
    """Instantiate an app with all plugins replaced by MagicMocks.

    Returns ``(app, callbacks_mock, hass_mock)`` — the mock handles are the
    same objects assigned to ``app.callbacks`` / ``app.hass``, typed as
    ``MagicMock`` so mock configuration and assertions typecheck.
    """
    app = object.__new__(app_class)
    a = cast("Any", app)
    a.config = config

    callbacks = MagicMock()
    hass = MagicMock()
    hass.is_enabled.return_value = True  # HA enabled by default in tests

    a.callbacks = callbacks
    a.hass = hass
    a.log = MagicMock()
    a.meta = MagicMock()
    a.utils = MagicMock()
    a.time = MagicMock()
    a.servents = MagicMock()
    a.notify = MagicMock()
    a.storage = MagicMock()
    a.http = MagicMock()
    a.llm = MagicMock()
    a.mqtt = MagicMock()
    a.tasks = MagicMock()
    a.conditions = MagicMock()
    a.apps = MagicMock()

    return app, callbacks, hass


# ---------------------------------------------------------------------------
# MotionActivatedLight
# ---------------------------------------------------------------------------


class TestMotionActivatedLight:
    """Tests for MotionActivatedLight."""

    def _make(
        self,
        *,
        lux: float | None = None,
        lux_sensor: EntityID | None = None,
    ) -> tuple[MotionActivatedLight, MagicMock, MagicMock]:
        config = MotionActivatedLightConfig(
            motion_sensor=_eid("binary_sensor.hall_motion"),
            light=_eid("light.hall"),
            off_after=Interval(minutes=5),
            only_below_lux=lux,
            lux_sensor=lux_sensor if lux is not None else None,
        )
        return _make_app(MotionActivatedLight, config)

    @pytest.mark.asyncio
    async def test_motion_on_turns_light_on(self) -> None:
        """When motion detected, call_service to turn_on should be issued."""
        app, callbacks, hass = self._make()
        callbacks.timer.return_value = _make_fake_timer()
        hass.call_service = AsyncMock()

        await app.initialize()

        # Extract the "to=on" callback (first listen_state call)
        on_calls = callbacks.listen_state.call_args_list
        motion_on_cb = on_calls[0][0][1]  # second positional arg

        await motion_on_cb()

        hass.call_service.assert_called_once_with("light.turn_on", entity_id=_eid("light.hall"))

    @pytest.mark.asyncio
    async def test_motion_on_listener_is_immediate(self) -> None:
        """The motion-detected listener registers with immediate=True
        so motion already active at startup/reload turns the light on."""
        app, callbacks, _ = self._make()
        await app.initialize()
        assert callbacks.listen_state.call_args_list[0].kwargs.get("immediate") is True

    @pytest.mark.asyncio
    async def test_motion_on_with_lux_gate_suppresses_when_bright(self) -> None:
        """When lux is above threshold, turn_on should NOT be called."""
        app, callbacks, hass = self._make(lux=500.0, lux_sensor=_eid("sensor.lux"))
        callbacks.timer.return_value = _make_fake_timer()
        hass.call_service = AsyncMock()
        # Lux sensor reports 600 (above 500 threshold)
        hass.get_state_raw.return_value = 600.0

        await app.initialize()

        on_calls = callbacks.listen_state.call_args_list
        motion_on_cb = on_calls[0][0][1]

        await motion_on_cb()

        hass.call_service.assert_not_called()

    @pytest.mark.asyncio
    async def test_motion_on_with_lux_gate_allows_when_dark(self) -> None:
        """When lux is below threshold, turn_on SHOULD be called."""
        app, callbacks, hass = self._make(lux=500.0, lux_sensor=_eid("sensor.lux"))
        callbacks.timer.return_value = _make_fake_timer()
        hass.call_service = AsyncMock()
        # Lux sensor reports 200 (below 500 threshold)
        hass.get_state_raw.return_value = 200.0

        await app.initialize()

        on_calls = callbacks.listen_state.call_args_list
        motion_on_cb = on_calls[0][0][1]

        await motion_on_cb()

        hass.call_service.assert_called_once_with("light.turn_on", entity_id=_eid("light.hall"))

    @pytest.mark.asyncio
    async def test_timer_fires_turns_light_off(self) -> None:
        """When the off timer fires, turn_off should be called."""
        app, callbacks, hass = self._make()
        callbacks.timer.return_value = _make_fake_timer()
        hass.call_service = AsyncMock()

        await app.initialize()

        # Simulate motion-on to arm the timer
        motion_on_cb = callbacks.listen_state.call_args_list[0][0][1]
        await motion_on_cb()

        # Get the timer callback (second arg to callbacks.timer)
        timer_cb = callbacks.timer.call_args[0][1]
        hass.call_service.reset_mock()  # Reset after turn_on call
        await timer_cb()

        hass.call_service.assert_called_once_with("light.turn_off", entity_id=_eid("light.hall"))

    @pytest.mark.asyncio
    async def test_motion_off_restarts_timer(self) -> None:
        """When motion clears, the off timer should be (re)started."""
        app, callbacks, hass = self._make()
        fake_timer = _make_fake_timer()
        callbacks.timer.return_value = fake_timer
        hass.call_service = AsyncMock()

        await app.initialize()

        # First, simulate motion-on to create the timer
        on_calls = callbacks.listen_state.call_args_list
        motion_on_cb = on_calls[0][0][1]
        await motion_on_cb()

        # Now simulate motion-off
        motion_off_cb = on_calls[1][0][1]
        await motion_off_cb()

        # Timer should have been restarted
        fake_timer.restart.assert_called()


# ---------------------------------------------------------------------------
# DoorOpenAlert
# ---------------------------------------------------------------------------


class TestDoorOpenAlert:
    """Tests for DoorOpenAlert."""

    def _make(self) -> tuple[DoorOpenAlert, MagicMock, MagicMock]:
        config = DoorOpenAlertConfig(
            door_sensor=_eid("binary_sensor.front_door"),
            open_for=Interval(minutes=5),
            notify_service="notify.mobile_app_phone",
            message="Door is open.",
            title="Door Alert",
        )
        return _make_app(DoorOpenAlert, config)

    @pytest.mark.asyncio
    async def test_door_opens_starts_timer(self) -> None:
        """When door opens, the alert timer should be created."""
        app, callbacks, _hass = self._make()
        callbacks.timer.return_value = _make_fake_timer()

        await app.initialize()

        on_calls = callbacks.listen_state.call_args_list
        door_open_cb = on_calls[0][0][1]  # "to=on" callback

        await door_open_cb()

        # timer() was called with the open_for interval and the fire callback
        callbacks.timer.assert_called_once()
        assert callbacks.timer.call_args[0][0] == Interval(minutes=5)

    @pytest.mark.asyncio
    async def test_door_open_listener_is_immediate(self) -> None:
        """The door-open listener registers with immediate=True so a
        door already open at startup/reload starts the alert timer."""
        app, callbacks, _ = self._make()
        await app.initialize()
        assert callbacks.listen_state.call_args_list[0].kwargs.get("immediate") is True

    @pytest.mark.asyncio
    async def test_door_closes_cancels_timer(self) -> None:
        """When door closes before the timer fires, the timer should be cancelled."""
        app, callbacks, _hass = self._make()
        fake_timer = _make_fake_timer()
        fake_timer.is_active = True
        callbacks.timer.return_value = fake_timer

        await app.initialize()

        on_calls = callbacks.listen_state.call_args_list
        door_open_cb = on_calls[0][0][1]
        door_close_cb = on_calls[1][0][1]

        # Open the door first to arm the timer
        await door_open_cb()

        # Now close the door
        await door_close_cb()

        fake_timer.cancel.assert_called_once()

    @pytest.mark.asyncio
    async def test_timer_fires_sends_ask_notification(self) -> None:
        """When the timer fires (door still open), ask() should be called."""
        app, callbacks, hass = self._make()
        callbacks.timer.return_value = _make_fake_timer()

        fake_notifier = AsyncMock()
        fake_notifier.ask = AsyncMock(return_value="Ignore")
        hass.notify.return_value = fake_notifier

        await app.initialize()

        # Open the door to arm the timer
        door_open_cb = callbacks.listen_state.call_args_list[0][0][1]
        await door_open_cb()

        # Get the timer callback (now set after door opened)
        timer_cb = callbacks.timer.call_args[0][1]
        await timer_cb()

        hass.notify.assert_called_once_with("notify.mobile_app_phone")
        fake_notifier.ask.assert_called_once()
        # Verify the message was passed
        ask_kwargs = fake_notifier.ask.call_args
        assert ask_kwargs[0][0] == "Door is open."


# ---------------------------------------------------------------------------
# LeakAlert
# ---------------------------------------------------------------------------


class TestLeakAlert:
    """Tests for LeakAlert."""

    def _make(self) -> tuple[LeakAlert, MagicMock, MagicMock]:
        config = LeakAlertConfig(
            moisture_sensor=_eid("binary_sensor.kitchen_leak"),
            notify_service="notify.mobile_app_phone",
            message="Water leak detected!",
            title="Leak Alert",
            critical=True,
            cooldown=Interval(hours=1),
        )
        return _make_app(LeakAlert, config)

    @pytest.mark.asyncio
    async def test_leak_on_sends_notification(self) -> None:
        """When moisture sensor goes 'on', a notification should be sent."""
        app, callbacks, hass = self._make()
        fake_notifier = AsyncMock()
        fake_notifier.send = AsyncMock()
        hass.notify.return_value = fake_notifier

        await app.initialize()

        # Get the "to=on" callback (first listen_state call)
        on_calls = callbacks.listen_state.call_args_list
        leak_on_cb = on_calls[0][0][1]

        await leak_on_cb()

        hass.notify.assert_called_once_with("notify.mobile_app_phone")
        fake_notifier.send.assert_called_once()
        send_kwargs = fake_notifier.send.call_args
        assert send_kwargs[0][0] == "Water leak detected!"
        assert send_kwargs[1].get("critical") is True

    @pytest.mark.asyncio
    async def test_leak_wet_sends_notification(self) -> None:
        """When moisture sensor goes 'wet', a notification should be sent."""
        app, callbacks, hass = self._make()
        fake_notifier = AsyncMock()
        fake_notifier.send = AsyncMock()
        hass.notify.return_value = fake_notifier

        await app.initialize()

        # Get the "to=wet" callback (second listen_state call)
        on_calls = callbacks.listen_state.call_args_list
        leak_wet_cb = on_calls[1][0][1]

        await leak_wet_cb()

        fake_notifier.send.assert_called_once()

    @pytest.mark.asyncio
    async def test_leak_listeners_are_immediate(self) -> None:
        """Leak listeners register with immediate=True so a leak
        already present at startup/reload is alerted."""
        app, callbacks, _ = self._make()
        await app.initialize()
        for call in callbacks.listen_state.call_args_list:
            assert call.kwargs.get("immediate") is True

    @pytest.mark.asyncio
    async def test_ha_down_does_not_consume_cooldown(self) -> None:
        """When HA is down the alert can't be sent, so the cooldown
        slot must NOT be consumed (otherwise the retry is suppressed)."""
        app, callbacks, hass = self._make()
        hass.is_enabled.return_value = False

        await app.initialize()
        leak_on_cb = callbacks.listen_state.call_args_list[0][0][1]
        await leak_on_cb()

        assert app._last_alerted is None

    @pytest.mark.asyncio
    async def test_cooldown_suppresses_repeat(self) -> None:
        """Second alert within the cooldown window should not be sent."""
        app, callbacks, hass = self._make()
        fake_notifier = AsyncMock()
        fake_notifier.send = AsyncMock()
        hass.notify.return_value = fake_notifier

        await app.initialize()

        on_calls = callbacks.listen_state.call_args_list
        leak_on_cb = on_calls[0][0][1]

        # First alert: should go through
        await leak_on_cb()
        assert fake_notifier.send.call_count == 1

        # Second alert within cooldown: should be suppressed
        await leak_on_cb()
        assert fake_notifier.send.call_count == 1  # still only 1

    @pytest.mark.asyncio
    async def test_cooldown_allows_after_expiry(self) -> None:
        """Alert should be sent again after cooldown expires."""
        app, callbacks, hass = self._make()
        fake_notifier = AsyncMock()
        fake_notifier.send = AsyncMock()
        hass.notify.return_value = fake_notifier

        await app.initialize()

        on_calls = callbacks.listen_state.call_args_list
        leak_on_cb = on_calls[0][0][1]

        # First alert
        await leak_on_cb()
        assert fake_notifier.send.call_count == 1

        # Manually back-date last_alerted to simulate cooldown expiry
        app._last_alerted = datetime.datetime.now(tz=datetime.UTC) - datetime.timedelta(hours=2)

        # Second alert after cooldown: should go through
        await leak_on_cb()
        assert fake_notifier.send.call_count == 2


# ---------------------------------------------------------------------------
# BatteryMonitor
# ---------------------------------------------------------------------------


class TestBatteryMonitor:
    """Tests for BatteryMonitor."""

    def _make(self) -> tuple[BatteryMonitor, MagicMock, MagicMock]:
        config = BatteryMonitorConfig(
            sensors=[
                _eid("sensor.front_door_battery"),
                _eid("sensor.motion_hall_battery"),
            ],
            threshold=20.0,
            notify_service="notify.mobile_app_phone",
            check_interval=Interval(hours=6),
            cooldown_per_entity=Interval(hours=24),
        )
        return _make_app(BatteryMonitor, config)

    @pytest.mark.asyncio
    async def test_below_threshold_sends_alert(self) -> None:
        """A sensor at 10% (below threshold) should trigger a notification."""
        app, callbacks, hass = self._make()
        fake_notifier = AsyncMock()
        fake_notifier.send = AsyncMock()
        hass.notify.return_value = fake_notifier

        # First sensor at 10%, second at 80%
        hass.get_state_raw.side_effect = [10.0, 80.0]

        await app.initialize()

        # Invoke the periodic check
        check_cb = callbacks.run_every.call_args[0][1]
        await check_cb()

        assert fake_notifier.send.call_count == 1
        msg = fake_notifier.send.call_args[0][0]
        assert "sensor.front_door_battery" in msg
        assert "10" in msg

    @pytest.mark.asyncio
    async def test_above_threshold_no_alert(self) -> None:
        """A sensor above the threshold should not trigger any notification."""
        app, callbacks, hass = self._make()
        fake_notifier = AsyncMock()
        fake_notifier.send = AsyncMock()
        hass.notify.return_value = fake_notifier

        # Both sensors above 20%
        hass.get_state_raw.side_effect = [80.0, 95.0]

        await app.initialize()

        check_cb = callbacks.run_every.call_args[0][1]
        await check_cb()

        fake_notifier.send.assert_not_called()

    @pytest.mark.asyncio
    async def test_cooldown_suppresses_repeat_alert(self) -> None:
        """Second check within cooldown for the same entity should not resend."""
        app, callbacks, hass = self._make()
        fake_notifier = AsyncMock()
        fake_notifier.send = AsyncMock()
        hass.notify.return_value = fake_notifier

        # Both sensors always at 10%
        hass.get_state_raw.return_value = 10.0

        await app.initialize()

        check_cb = callbacks.run_every.call_args[0][1]

        # First check: sends 2 alerts (one per sensor)
        await check_cb()
        first_count = fake_notifier.send.call_count
        assert first_count == 2

        # Second check immediately: cooldown should suppress both
        await check_cb()
        assert fake_notifier.send.call_count == 2  # no change

    @pytest.mark.asyncio
    async def test_cooldown_allows_after_expiry(self) -> None:
        """Alerts should resend after the per-entity cooldown expires."""
        app, callbacks, hass = self._make()
        fake_notifier = AsyncMock()
        fake_notifier.send = AsyncMock()
        hass.notify.return_value = fake_notifier

        hass.get_state_raw.return_value = 10.0

        await app.initialize()

        check_cb = callbacks.run_every.call_args[0][1]

        # First check
        await check_cb()
        assert fake_notifier.send.call_count == 2

        # Manually expire the cooldowns
        past = datetime.datetime.now(tz=datetime.UTC) - datetime.timedelta(hours=25)
        for key in list(app._last_alerted.keys()):
            app._last_alerted[key] = past

        # Second check: cooldown expired, alerts should fire again
        await check_cb()
        assert fake_notifier.send.call_count == 4

    @pytest.mark.asyncio
    async def test_unreadable_state_skipped(self) -> None:
        """If a sensor state can't be parsed, it should be skipped gracefully."""
        app, callbacks, hass = self._make()
        fake_notifier = AsyncMock()
        fake_notifier.send = AsyncMock()
        hass.notify.return_value = fake_notifier

        # First sensor unavailable, second at 10%
        hass.get_state_raw.side_effect = ["unavailable", 10.0]

        await app.initialize()

        check_cb = callbacks.run_every.call_args[0][1]
        await check_cb()

        # Only one alert for the readable sensor
        assert fake_notifier.send.call_count == 1

    @pytest.mark.asyncio
    async def test_ha_disabled_skips_check(self) -> None:
        """If HA is disabled, the battery check should be a no-op."""
        app, callbacks, hass = self._make()
        hass.is_enabled.return_value = False
        hass.notify.return_value = AsyncMock()

        await app.initialize()

        check_cb = callbacks.run_every.call_args[0][1]
        await check_cb()

        hass.notify.assert_not_called()
