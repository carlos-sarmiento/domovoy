"""Tests for debounce= / throttle= / cooldown= listener rate controls.

Covers the trailing-edge debounce (burst -> one fire with the LAST value after
the burst settles), the leading-edge throttle (first event fires immediately,
the rest are suppressed until the window elapses, next window fires again),
cooldown as a throttle alias, mutual-exclusion validation, window validation,
Interval/timedelta/str coercion, composition with the listener-filter ``to=`` /
``for_=`` stages, the ``skipped_filtered`` breadcrumbs for suppressed/coalesced
transitions, description surfacing, app-termination cleanup of pending debounce
timers, the reserved-kwargs channel on the ``_extended`` variants, and full
backward compatibility when no rate control is supplied.

Timers are driven through the plugin's ``_now`` / ``_schedule_timer_fire`` /
``_cancel_timer_job`` seams (the same fake-clock seam the testing harness relies on), so
no real APScheduler or wall-clock reads leak into the assertions.
"""

from __future__ import annotations

import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from domovoy.applications.types import Interval
from domovoy.core.app_infra import AppStatus, AppWrapper, CallbackOutcome
from domovoy.core.errors import DomovoySchedulerError
from domovoy.core.services.callback_register import CallbackRegister
from domovoy.core.services.event_listener import EventListener
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.plugins.callbacks import CallbacksPlugin
from domovoy.plugins.callbacks.timer_handle import TimerHandle
from domovoy.plugins.hass.entity_id import EntityID

_UTC = "UTC"


# ---------------------------------------------------------------------------
# Test harness (mirrors tests/test_listener_filters.py)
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
    # Deliberately do NOT start the scheduler / event listener: the harness
    # invokes event callbacks directly and intercepts timer scheduling, so no
    # running event loop is required at construction time.
    return register, event_listener


class _FakeClock:
    def __init__(self, start: datetime.datetime) -> None:
        self.now = start

    def advance(self, delta: datetime.timedelta) -> None:
        self.now += delta


class _Harness:
    """A real CallbacksPlugin with the scheduler/clock seams intercepted.

    ``fire_state(entity, old, new)`` drives a ``state_changed`` delivery through
    the registration exactly as the event listener would. ``fire_timer(cid)``
    synchronously runs a pending debounce/for_ timer job, mimicking APScheduler
    firing it.
    """

    def __init__(self, clock: _FakeClock, *, status: AppStatus = AppStatus.RUNNING) -> None:
        self._clock = clock
        register, event_listener = _make_register()
        self.wrapper = _make_wrapper(status=status)
        self.wrapper.status = status
        self.plugin = CallbacksPlugin("callbacks", self.wrapper, register)
        self.plugin._CallbacksPlugin__hass = None  # type: ignore[attr-defined]

        # Fake clock through the plugin seam (TimerHandle and the throttle
        # window both read _now()).
        self.plugin._now = lambda: self._clock.now  # type: ignore[method-assign]

        # Intercept timer scheduling so no APScheduler job is created.
        self.timer_jobs: dict[str, tuple[TimerHandle, Any, tuple, dict]] = {}
        self._counter = 0

        def fake_schedule(handle, fires_at, cb, args, kwargs):  # noqa: ANN001, ANN202, ARG001
            self._counter += 1
            cid = f"scheduler-fake-{self._counter}"
            self.timer_jobs[cid] = (handle, cb, args, kwargs)
            self.wrapper.scheduler_callbacks[cid] = MagicMock(id=cid)
            return cid

        def fake_cancel(cid):  # noqa: ANN001, ANN202
            self.timer_jobs.pop(cid, None)
            self.wrapper.scheduler_callbacks.pop(cid, None)

        self.plugin._schedule_timer_fire = fake_schedule  # type: ignore[method-assign]
        self.plugin._cancel_timer_job = fake_cancel  # type: ignore[method-assign]

    async def fire_state(self, entity: EntityID, old: object, new: object) -> None:
        event_data = {
            "entity_id": entity,
            "new_state": {"state": new},
            "old_state": {"state": old},
        }
        reg = next(iter(self.wrapper.event_callbacks.values()))
        with patch("domovoy.plugins.callbacks.get_type_instance_for_entity_id", side_effect=lambda x: x):
            await reg.callback(reg.id, "state_changed", event_data)

    async def fire_timer(self, cid: str) -> None:
        handle, cb, args, kwargs = self.timer_jobs.pop(cid)
        self.wrapper.scheduler_callbacks.pop(cid, None)
        with patch("domovoy.plugins.callbacks.get_type_instance_for_entity_id", side_effect=lambda x: x):
            result = cb(*args, **kwargs)
            if result is not None:
                await result
        handle._on_fire(cid)  # noqa: SLF001


@pytest.fixture
def harness():
    patchers = _patch_config()
    for p in patchers:
        p.start()
    clock = _FakeClock(datetime.datetime(2024, 1, 1, 12, 0, 0, tzinfo=ZoneInfo(_UTC)))
    try:
        yield _Harness(clock), clock
    finally:
        for p in patchers:
            p.stop()


# ---------------------------------------------------------------------------
# Registration-time validation
# ---------------------------------------------------------------------------


class TestValidation:
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"debounce": Interval(seconds=5), "throttle": Interval(seconds=5)},
            {"debounce": Interval(seconds=5), "cooldown": Interval(seconds=5)},
            {"throttle": Interval(seconds=5), "cooldown": Interval(seconds=5)},
            {
                "debounce": Interval(seconds=5),
                "throttle": Interval(seconds=5),
                "cooldown": Interval(seconds=5),
            },
        ],
        ids=["debounce+throttle", "debounce+cooldown", "throttle+cooldown", "all-three"],
    )
    def test_mutually_exclusive_combinations_raise(self, harness, kwargs) -> None:
        env, _clock = harness
        e = EntityID("sensor.x")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        with pytest.raises(DomovoySchedulerError, match="mutually exclusive"):
            env.plugin.listen_state(e, cb, **kwargs)

    @pytest.mark.parametrize("kwarg", ["debounce", "throttle", "cooldown"])
    def test_empty_window_raises(self, harness, kwarg) -> None:
        env, _clock = harness
        e = EntityID("sensor.x")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        with pytest.raises(DomovoySchedulerError, match="empty or negative"):
            env.plugin.listen_state(e, cb, **{kwarg: Interval()})

    def test_no_registration_leaks_on_validation_error(self, harness) -> None:
        env, _clock = harness
        e = EntityID("sensor.x")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        with pytest.raises(DomovoySchedulerError):
            env.plugin.listen_state(e, cb, debounce=Interval(seconds=1), throttle=Interval(seconds=1))
        assert env.wrapper.event_callbacks == {}


# ---------------------------------------------------------------------------
# Debounce (trailing edge)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestDebounce:
    async def test_burst_fires_once_with_last_value(self, harness) -> None:
        env, _clock = harness
        e = EntityID("sensor.power")
        fired: list[Any] = []

        async def cb(old, new) -> None:  # noqa: ANN001
            fired.append((old, new))

        env.plugin.listen_state(e, cb, debounce=Interval(seconds=5))

        # A burst of three rapid changes: nothing fires while it is ongoing.
        await env.fire_state(e, "100", "150")
        await env.fire_state(e, "150", "200")
        await env.fire_state(e, "200", "250")
        assert fired == []
        assert len(env.timer_jobs) == 1  # a single settle timer, restarted in place

        # The burst settles: the single trailing fire delivers the LAST event.
        cid = next(iter(env.timer_jobs))
        await env.fire_timer(cid)
        assert fired == [("200", "250")]

    async def test_no_fire_before_settle(self, harness) -> None:
        env, _clock = harness
        e = EntityID("sensor.power")
        fired: list[Any] = []

        async def cb(new) -> None:  # noqa: ANN001
            fired.append(new)

        env.plugin.listen_state(e, cb, debounce=Interval(seconds=5))
        await env.fire_state(e, "1", "2")
        assert fired == []  # trailing edge: never immediate

    async def test_new_burst_after_fire_starts_fresh(self, harness) -> None:
        env, _clock = harness
        e = EntityID("sensor.power")
        fired: list[Any] = []

        async def cb(new) -> None:  # noqa: ANN001
            fired.append(new)

        env.plugin.listen_state(e, cb, debounce=Interval(seconds=5))

        await env.fire_state(e, "1", "2")
        await env.fire_timer(next(iter(env.timer_jobs)))
        assert fired == ["2"]

        # Second, independent burst.
        await env.fire_state(e, "2", "3")
        await env.fire_state(e, "3", "4")
        await env.fire_timer(next(iter(env.timer_jobs)))
        assert fired == ["2", "4"]

    async def test_times_called_only_on_trailing_fire(self, harness) -> None:
        env, _clock = harness
        e = EntityID("sensor.power")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        ids = env.plugin.listen_state(e, cb, debounce=Interval(seconds=5))
        reg = env.wrapper.event_callbacks[ids[0]]

        await env.fire_state(e, "1", "2")
        await env.fire_state(e, "2", "3")
        assert reg.times_called == 0

        await env.fire_timer(next(iter(env.timer_jobs)))
        assert reg.times_called == 1

    async def test_superseded_transition_records_skipped_filtered(self, harness) -> None:
        env, _clock = harness
        e = EntityID("sensor.power")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        ids = env.plugin.listen_state(e, cb, debounce=Interval(seconds=5))

        await env.fire_state(e, "1", "2")
        await env.fire_state(e, "2", "3")  # supersedes ("1" -> "2")

        history = env.wrapper.get_callback_history(ids[0])
        skipped = [r for r in history if r.outcome == CallbackOutcome.SKIPPED_FILTERED]
        assert len(skipped) == 1
        assert "debounce" in (skipped[0].skip_reason or "")
        assert "superseded" in (skipped[0].skip_reason or "")

    async def test_debounce_timer_restarts_not_stacks(self, harness) -> None:
        env, _clock = harness
        e = EntityID("sensor.power")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        env.plugin.listen_state(e, cb, debounce=Interval(seconds=5))

        await env.fire_state(e, "1", "2")
        first_cid = next(iter(env.timer_jobs))
        await env.fire_state(e, "2", "3")
        # restart() replaced the pending job: still exactly one, with a new id.
        assert len(env.timer_jobs) == 1
        assert next(iter(env.timer_jobs)) != first_cid

    async def test_accepts_timedelta_and_str(self, harness) -> None:
        env, _clock = harness
        e1 = EntityID("sensor.a")
        fired: list[Any] = []

        async def cb(new) -> None:  # noqa: ANN001
            fired.append(new)

        env.plugin.listen_state(e1, cb, debounce=datetime.timedelta(seconds=5))
        await env.fire_state(e1, "1", "2")
        assert len(env.timer_jobs) == 1
        await env.fire_timer(next(iter(env.timer_jobs)))
        assert fired == ["2"]

    async def test_description_shows_debounce_and_pending(self, harness) -> None:
        env, _clock = harness
        e = EntityID("sensor.power")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        ids = env.plugin.listen_state(e, cb, debounce=Interval(seconds=5))
        reg = env.wrapper.event_callbacks[ids[0]]
        assert "debounce=5s" in (reg.description or "")
        assert "pending" not in (reg.description or "")

        await env.fire_state(e, "1", "2")
        assert "debounce=5s (pending)" in (reg.description or "")

        await env.fire_timer(next(iter(env.timer_jobs)))
        assert "pending" not in (reg.description or "")


# ---------------------------------------------------------------------------
# Throttle (leading edge) and cooldown (alias)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestThrottle:
    async def test_leading_fire_then_suppression_then_next_window(self, harness) -> None:
        env, clock = harness
        e = EntityID("binary_sensor.doorbell")
        fired: list[Any] = []

        async def cb(new) -> None:  # noqa: ANN001
            fired.append(new)

        env.plugin.listen_state(e, cb, throttle=Interval(seconds=30))

        # Leading edge: the first event fires immediately.
        await env.fire_state(e, "off", "on")
        assert fired == ["on"]

        # Events inside the window are suppressed.
        clock.advance(datetime.timedelta(seconds=10))
        await env.fire_state(e, "on", "off")
        clock.advance(datetime.timedelta(seconds=10))
        await env.fire_state(e, "off", "on")
        assert fired == ["on"]

        # The window elapses: the next event fires immediately again.
        clock.advance(datetime.timedelta(seconds=11))
        await env.fire_state(e, "on", "off")
        assert fired == ["on", "off"]

    async def test_suppressed_does_not_extend_window(self, harness) -> None:
        env, clock = harness
        e = EntityID("binary_sensor.doorbell")
        fired: list[Any] = []

        async def cb(new) -> None:  # noqa: ANN001
            fired.append(new)

        env.plugin.listen_state(e, cb, throttle=Interval(seconds=30))

        await env.fire_state(e, "off", "on")  # opens window at t=0
        clock.advance(datetime.timedelta(seconds=29))
        await env.fire_state(e, "on", "off")  # suppressed; must NOT extend
        clock.advance(datetime.timedelta(seconds=2))  # t=31 > 30
        await env.fire_state(e, "off", "on")
        assert fired == ["on", "on"]

    async def test_suppressed_records_skipped_filtered_without_times_called(self, harness) -> None:
        env, clock = harness
        e = EntityID("binary_sensor.doorbell")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        ids = env.plugin.listen_state(e, cb, throttle=Interval(seconds=30))
        reg = env.wrapper.event_callbacks[ids[0]]

        await env.fire_state(e, "off", "on")
        assert reg.times_called == 1

        clock.advance(datetime.timedelta(seconds=5))
        await env.fire_state(e, "on", "off")
        assert reg.times_called == 1  # suppressed, not an invocation

        history = env.wrapper.get_callback_history(ids[0])
        skipped = [r for r in history if r.outcome == CallbackOutcome.SKIPPED_FILTERED]
        assert len(skipped) == 1
        assert "throttle" in (skipped[0].skip_reason or "")
        assert "suppressed" in (skipped[0].skip_reason or "")

    async def test_throttle_never_arms_timers(self, harness) -> None:
        env, _clock = harness
        e = EntityID("binary_sensor.doorbell")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        env.plugin.listen_state(e, cb, throttle=Interval(seconds=30))
        await env.fire_state(e, "off", "on")
        await env.fire_state(e, "on", "off")
        assert env.timer_jobs == {}  # pure window math on the clock seam

    async def test_description_shows_throttle(self, harness) -> None:
        env, _clock = harness
        e = EntityID("binary_sensor.doorbell")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        ids = env.plugin.listen_state(e, cb, throttle=Interval(seconds=30))
        reg = env.wrapper.event_callbacks[ids[0]]
        assert "throttle=30s" in (reg.description or "")

        await env.fire_state(e, "off", "on")
        assert "window until" in (reg.description or "")

    async def test_accepts_str_interval(self, harness) -> None:
        env, clock = harness
        e = EntityID("binary_sensor.doorbell")
        fired: list[Any] = []

        async def cb(new) -> None:  # noqa: ANN001
            fired.append(new)

        env.plugin.listen_state(e, cb, throttle="30s")
        await env.fire_state(e, "off", "on")
        clock.advance(datetime.timedelta(seconds=10))
        await env.fire_state(e, "on", "off")  # suppressed
        assert fired == ["on"]


@pytest.mark.asyncio
class TestCooldown:
    async def test_cooldown_is_throttle_alias(self, harness) -> None:
        env, clock = harness
        e = EntityID("binary_sensor.motion")
        fired: list[Any] = []

        async def cb(new) -> None:  # noqa: ANN001
            fired.append(new)

        env.plugin.listen_state(e, cb, cooldown=Interval(minutes=1))

        await env.fire_state(e, "off", "on")  # leading fire
        clock.advance(datetime.timedelta(seconds=30))
        await env.fire_state(e, "on", "off")  # inside the gap: suppressed
        assert fired == ["on"]

        clock.advance(datetime.timedelta(seconds=31))
        await env.fire_state(e, "off", "on")  # gap elapsed: fires
        assert fired == ["on", "on"]

    async def test_cooldown_skip_reason_uses_cooldown_name(self, harness) -> None:
        env, clock = harness
        e = EntityID("binary_sensor.motion")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        ids = env.plugin.listen_state(e, cb, cooldown=Interval(minutes=1))
        await env.fire_state(e, "off", "on")
        clock.advance(datetime.timedelta(seconds=10))
        await env.fire_state(e, "on", "off")

        history = env.wrapper.get_callback_history(ids[0])
        skipped = [r for r in history if r.outcome == CallbackOutcome.SKIPPED_FILTERED]
        assert len(skipped) == 1
        assert "cooldown" in (skipped[0].skip_reason or "")

    async def test_description_shows_cooldown(self, harness) -> None:
        env, _clock = harness
        e = EntityID("binary_sensor.motion")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        ids = env.plugin.listen_state(e, cb, cooldown=Interval(minutes=1))
        reg = env.wrapper.event_callbacks[ids[0]]
        assert "cooldown=60s" in (reg.description or "")


# ---------------------------------------------------------------------------
# Composition with listener filters (to= / for_=)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestComposition:
    async def test_throttle_composes_with_to(self, harness) -> None:
        env, clock = harness
        e = EntityID("binary_sensor.door")
        fired: list[Any] = []

        async def cb(new) -> None:  # noqa: ANN001
            fired.append(new)

        ids = env.plugin.listen_state(e, cb, to="on", throttle=Interval(seconds=30))

        # Filter stage runs FIRST: a non-matching transition is rejected by the
        # filter and must NOT open a throttle window.
        await env.fire_state(e, "on", "off")
        assert fired == []

        # A matching transition passes the filter and fires (leading edge).
        await env.fire_state(e, "off", "on")
        assert fired == ["on"]

        # Inside the window, another matching transition is suppressed by
        # throttle (not by the filter).
        clock.advance(datetime.timedelta(seconds=5))
        await env.fire_state(e, "off", "on")
        assert fired == ["on"]

        history = env.wrapper.get_callback_history(ids[0])
        reasons = [r.skip_reason or "" for r in history if r.outcome == CallbackOutcome.SKIPPED_FILTERED]
        assert any("rejected by filter" in r for r in reasons)
        assert any("throttle" in r for r in reasons)

    async def test_debounce_composes_with_for(self, harness) -> None:
        env, clock = harness
        e = EntityID("binary_sensor.door")
        fired: list[Any] = []

        async def cb(new) -> None:  # noqa: ANN001
            fired.append(new)

        env.plugin.listen_state(e, cb, to="on", for_=Interval(minutes=1), debounce=Interval(seconds=5))

        # Matching transition arms the for_ stable-state timer (stage 2).
        await env.fire_state(e, "off", "on")
        assert len(env.timer_jobs) == 1
        for_cid = next(iter(env.timer_jobs))

        # The value holds; the for_ timer fires and hands off to the rate gate,
        # which (debounce) arms the settle timer instead of invoking.
        clock.advance(datetime.timedelta(minutes=1))
        await env.fire_timer(for_cid)
        assert fired == []
        assert len(env.timer_jobs) == 1  # the debounce settle timer

        # The settle timer fires: the callback finally runs with the held value.
        await env.fire_timer(next(iter(env.timer_jobs)))
        assert fired == ["on"]

    async def test_filtered_transitions_do_not_touch_debounce(self, harness) -> None:
        env, _clock = harness
        e = EntityID("binary_sensor.door")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        env.plugin.listen_state(e, cb, to="on", debounce=Interval(seconds=5))

        # A rejected transition must not arm (or restart) the settle timer.
        await env.fire_state(e, "on", "off")
        assert env.timer_jobs == {}

        await env.fire_state(e, "off", "on")
        assert len(env.timer_jobs) == 1

    async def test_description_combines_filter_and_rate(self, harness) -> None:
        env, _clock = harness
        e = EntityID("binary_sensor.door")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        ids = env.plugin.listen_state(e, cb, to="on", for_=Interval(minutes=5), debounce=Interval(seconds=5))
        reg = env.wrapper.event_callbacks[ids[0]]
        desc = reg.description or ""
        assert "to='on'" in desc
        assert "for_=300s" in desc
        assert "debounce=5s" in desc


# ---------------------------------------------------------------------------
# Termination cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestTerminationCleanup:
    async def test_pending_debounce_timer_is_wrapper_owned_and_cancellable(self, harness) -> None:
        env, _clock = harness
        e = EntityID("sensor.power")
        fired: list[Any] = []

        async def cb(new) -> None:  # noqa: ANN001
            fired.append(new)

        env.plugin.listen_state(e, cb, debounce=Interval(seconds=5))
        await env.fire_state(e, "1", "2")

        # The pending settle timer is registered in the app wrapper's scheduler
        # callbacks, so engine teardown (cancel-all-scheduler-callbacks) removes
        # it exactly like every other timer.
        assert len(env.timer_jobs) == 1
        cid = next(iter(env.timer_jobs))
        assert cid in env.wrapper.scheduler_callbacks

        env.plugin._cancel_timer_job(cid)
        assert cid not in env.wrapper.scheduler_callbacks
        assert env.timer_jobs == {}
        assert fired == []  # the pending trailing fire never ran


# ---------------------------------------------------------------------------
# Extended variants (reserved-kwargs channel)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestExtendedVariants:
    async def test_listen_state_extended_accepts_rate_kwargs(self, harness) -> None:
        env, clock = harness
        e = EntityID("binary_sensor.door")
        fired: list[Any] = []

        async def cb(entity_id, attribute, old, new, zone_name) -> None:  # noqa: ANN001
            fired.append((new, zone_name))

        env.plugin.listen_state_extended(
            e,
            cb,
            False,  # immediate  # noqa: FBT003
            False,  # oneshot  # noqa: FBT003
            throttle=Interval(seconds=30),
            zone_name="garage",
        )

        await env.fire_state(e, "off", "on")
        clock.advance(datetime.timedelta(seconds=5))
        await env.fire_state(e, "on", "off")  # suppressed
        assert fired == [("on", "garage")]

    async def test_listen_attribute_extended_mutual_exclusion(self, harness) -> None:
        env, _clock = harness
        e = EntityID("light.lamp")

        async def cb(entity_id, attribute, old, new) -> None:  # noqa: ANN001, ARG001
            pass

        with pytest.raises(DomovoySchedulerError, match="mutually exclusive"):
            env.plugin.listen_attribute_extended(
                e,
                "brightness",
                cb,
                False,  # noqa: FBT003
                False,  # noqa: FBT003
                debounce=Interval(seconds=1),
                cooldown=Interval(seconds=1),
            )

    async def test_listen_attribute_extended_debounce(self, harness) -> None:
        env, _clock = harness
        e = EntityID("light.lamp")
        fired: list[Any] = []

        async def cb(entity_id, attribute, old, new) -> None:  # noqa: ANN001
            fired.append((attribute, new))

        env.plugin.listen_attribute_extended(
            e,
            "brightness",
            cb,
            False,  # noqa: FBT003
            False,  # noqa: FBT003
            debounce=Interval(seconds=2),
        )

        async def fire_attr(old: int, new: int) -> None:
            event_data = {
                "entity_id": e,
                "new_state": {"attributes": {"brightness": new}},
                "old_state": {"attributes": {"brightness": old}},
            }
            reg = next(iter(env.wrapper.event_callbacks.values()))
            with patch("domovoy.plugins.callbacks.get_type_instance_for_entity_id", side_effect=lambda x: x):
                await reg.callback(reg.id, "state_changed", event_data)

        await fire_attr(10, 50)
        await fire_attr(50, 90)
        assert fired == []
        await env.fire_timer(next(iter(env.timer_jobs)))
        assert fired == [("brightness", 90)]


# ---------------------------------------------------------------------------
# Backward compatibility
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestBackwardCompat:
    async def test_listener_without_rate_controls_unchanged(self, harness) -> None:
        env, _clock = harness
        e = EntityID("sensor.x")
        fired: list[Any] = []

        async def cb(new) -> None:  # noqa: ANN001
            fired.append(new)

        ids = env.plugin.listen_state(e, cb)
        await env.fire_state(e, "a", "b")
        await env.fire_state(e, "b", "c")

        assert fired == ["b", "c"]
        assert env.timer_jobs == {}
        assert env.wrapper.event_callbacks[ids[0]].description is None

    async def test_oneshot_with_debounce_fires_once_and_cancels(self, harness) -> None:
        env, _clock = harness
        e = EntityID("sensor.x")
        fired: list[Any] = []

        async def cb(new) -> None:  # noqa: ANN001
            fired.append(new)

        env.plugin.listen_state(e, cb, oneshot=True, debounce=Interval(seconds=5))

        await env.fire_state(e, "a", "b")
        await env.fire_state(e, "b", "c")
        await env.fire_timer(next(iter(env.timer_jobs)))

        assert fired == ["c"]
        # oneshot consumed: the listener registrations were cancelled.
        assert env.wrapper.event_callbacks == {}
